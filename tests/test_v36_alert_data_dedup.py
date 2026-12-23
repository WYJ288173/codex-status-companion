"""V36 回归（一报警数据一报告 · 报告内容重构）：
用户契约：① 报警数据按订单/业务id 去重——同一条订单触发的 N 条报警算一条报警数据，
   只对应一次分析、一份报告、一行报警；不同订单（即使同规则）绝不混进同一份报告；
② 报告内容重构：结论/建议精简，新增「问题分析」正文承载实质内容（现象/关键事实/
   根因链/责任域/排除项）供开发者审核；原「排查过程与证据」降级为压缩的执行记录。
运行：./.venv/bin/python tests/test_v36_alert_data_dedup.py
"""
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from localagent import engine
from localagent.db import DB
from localagent.matcher import alert_oid_of
from localagent.notify import Notifier
from localagent.pipeline import Pipeline

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


TZ8 = timezone(timedelta(hours=8))
_base = datetime.now(TZ8) - timedelta(minutes=2)
_t = lambda i: (_base + timedelta(minutes=i)).strftime("%Y/%m/%d %H:%M")

# ---------- 1. 业务id 提取（报警数据身份） ----------
SUNFIRE = ("2026/12/22 09:43\nsunfire\nchange-flight-tp\n买家确认商品信息明细\n买家确认规则\n"
           "共有1条数据触发[warning]报警，摘要：\n"
           "* [830614785185,C-1-6007,买家确认航班异常,false] [value]"
           "(https://x.alibaba-inc.com/custom/59?%E4%B8%9A%E5%8A%A1id=830614785185&diagnosisPanel=true) "
           "[当前值为: 1]")
check("Sunfire 摘要行提取业务id", alert_oid_of(SUNFIRE) == "830614785185",
      str(alert_oid_of(SUNFIRE)))
check("泛化订单号提取", alert_oid_of("订单91234567890 出票失败") == "91234567890")
check("订单号冒号形态提取", alert_oid_of("订单号: 9985903661123 金额不一致") == "9985903661123")
check("聚合型报警无业务id返回 None", alert_oid_of("改签预定成功率下跌 12-22 09:43") is None)
check("维度标签不误判为业务id", alert_oid_of("共有1条数据触发[warning]报警，摘要：* [国际,3487] 失败数") is None)

# ---------- 2. 批聚合键：报警数据身份优先 ----------
ws = tempfile.mkdtemp()


class KeyCfg:
    workspace = ws
    engines = {}
    notify = {}
    dingtalk = {}
    auth_entries = []
    groups = []


p = Pipeline(KeyCfg(), DB(os.path.join(ws, "k.sqlite")), None, None)
check("同订单不同文本同一批键",
      p._batch_key("g1", "订单91234567890 出票失败") == p._batch_key("g1", "订单91234567890 验价no fare"))
check("不同订单不同批键（同规则也不混）",
      p._batch_key("g1", "订单91234567890 验价no fare") != p._batch_key("g1", "订单91234567891 验价no fare"))
check("无业务id退回家族维度",
      p._batch_key("g1", "改签底座-验价指标 验价失败量") == "g1::验价"
      or "验价" in p._batch_key("g1", "改签底座-验价指标 验价失败量"))

# ---------- 3. 运行时：同一订单多条报警 → 一个 run/一份报告/一行报警 ----------
read_entry = {"id": "read-g1", "app": "dingtalk", "scope": "read", "enabled": True,
              "feature": "读取群消息", "constraints": {"groups": ["g1"]},
              "alertRules": [{"type": "keyword", "keywords": ["报警"]}]}
reply_entry = {"id": "dt-reply", "app": "dingtalk", "scope": "write",
               "feature": "回复分析结论到值班群",
               "constraints": {"groups": ["g1"]}, "enabled": True}


class FakeDing:
    def reply(self, g, t):
        return True


def alert_text(ts, order):
    return (f"{ts}\nsunfire\nflyrp\n退票底座-金额指标\n金额不一致量\n"
            f"共有1条数据触发[warning]报警，摘要：\n* [国内,C-1] 订单{order} 金额不一致，差异45元")


ws2 = tempfile.mkdtemp()
db = DB(os.path.join(ws2, "t.sqlite"))


class RTCfg:
    workspace = ws2
    agent = {}
    notify = {"aggregate_minutes": 5, "cooldown_seconds": 0}
    dingtalk = {"reply_enabled": True, "listen_all": True}
    auth_entries = [read_entry, reply_entry]
    groups = []
    solutions = []
    mock = True


cfg = RTCfg()
pp = Pipeline(cfg, db, Notifier(cfg, db), FakeDing())

O1, O2 = "91234567890", "91234567891"
rs = [asyncio.run(pp.process({"msg_id": f"m{i}", "group": "g1", "sender": "sunfire",
                              "text": alert_text(_t(i), O1), "at_me": False}))
      for i in range(3)]
check("同订单 3 条报警并入同批", all(r.get("batched") for r in rs)
      and rs[-1]["batch_size"] == 3, str(rs[-1]))
r_o2 = asyncio.run(pp.process({"msg_id": "m9", "group": "g1", "sender": "sunfire",
                               "text": alert_text(_t(3), O2), "at_me": False}))
check("不同订单开独立批（同规则不混）", r_o2.get("batched") and r_o2["batch_size"] == 1,
      str(r_o2))

asyncio.run(pp._flush(pp._batch_key("g1", alert_text(_t(0), O1))))
asyncio.run(pp._flush(pp._batch_key("g1", alert_text(_t(3), O2))))
check("两个订单产出两个独立 run",
      db.one("SELECT COUNT(*) c FROM runs")["c"] == 2)
check("run 落库业务id身份",
      all(db.one("SELECT alert_oid FROM runs WHERE run_id=?", r)["alert_oid"] in (O1, O2)
          for r in [x["run_id"] for x in db.q("SELECT run_id FROM runs")]))
check("两份独立报告（一报警数据一报告）",
      db.one("SELECT COUNT(DISTINCT run_id) c FROM reports_meta")["c"] == 2)
rid1 = next(x["run_id"] for x in db.q("SELECT run_id FROM runs WHERE alert_oid=?", O1))
al_rows = db.q("SELECT * FROM alerts WHERE run_id=?", rid1)
check("一报警数据一报警行（3 条报警只产 1 行）", len(al_rows) == 1, str(len(al_rows)))
rep1 = db.one("SELECT report_path FROM runs WHERE run_id=?", rid1)
content = open(os.path.join(ws2, rep1["report_path"]), encoding="utf-8").read()
check("报警行摘要可在其报告异常明细中找到",
      all(part in content for part in al_rows[0]["summary"].split("；")),
      str(al_rows[0]["summary"]))
mrows = db.q("SELECT msg_id, run_id FROM messages WHERE msg_id LIKE 'm%'")
check("同订单 3 条消息同属一个 run",
      len({m["run_id"] for m in mrows if m["msg_id"] in ("m0", "m1", "m2")}) == 1)
check("他订单消息属另一 run",
      next(m["run_id"] for m in mrows if m["msg_id"] == "m9") != rid1)

# ---------- 4. 报告内容重构：问题分析正文 + 压缩执行记录 ----------
check("报告含问题分析正文节", "## 问题分析" in content and "①问题现象" in content)
check("问题分析承载关键事实与根因链", "②关键事实" in content and "③根因链" in content
      and "差异 45 元" in content)
check("证据降级为排查执行记录", "## 排查执行记录" in content
      and "## 排查过程与证据" not in content)
check("结论仍在前且精简", content.index("## 结论") < content.index("## 问题分析"))

# ---------- 5. 跨窗重复报警归并：同订单再报警不重析 ----------
r_dup = asyncio.run(pp.process({"msg_id": "m10", "group": "g1", "sender": "sunfire",
                                "text": alert_text(_t(10), O1), "at_me": False}))
check("同订单重复报警归并不重析", r_dup.get("reason") == "duplicate_alert"
      and r_dup.get("merged") and r_dup.get("run_id") == rid1, str(r_dup))
check("归并未新增 run", db.one("SELECT COUNT(*) c FROM runs")["c"] == 2)
check("归并消息挂到既有报警数据 run",
      next(m["run_id"] for m in db.q("SELECT run_id FROM messages WHERE msg_id='m10'")) == rid1)
check("归并留审计（alert_merged）",
      db.one("SELECT 1 FROM audit_logs WHERE action='alert_merged'") is not None)

# ---------- 6. 上次分析失败的同订单报警照常重新分析 ----------
db.exec("UPDATE runs SET status='failed' WHERE run_id=?", rid1)
r_retry = asyncio.run(pp.process({"msg_id": "m11", "group": "g1", "sender": "sunfire",
                                  "text": alert_text(_t(12), O1), "at_me": False}))
asyncio.run(pp._flush(pp._batch_key("g1", alert_text(_t(12), O1))))
check("失败 run 的同订单报警重新分析",
      db.one("SELECT COUNT(*) c FROM runs WHERE alert_oid=?", O1)["c"] == 2,
      str(db.one("SELECT COUNT(*) c FROM runs WHERE alert_oid=?", O1)))

# ---------- 7. 多异常一报警数据一行：raise_alerts 汇总 ----------
ws3 = tempfile.mkdtemp()
db3 = DB(os.path.join(ws3, "t.sqlite"))


class NCfg:
    workspace = ws3
    agent = {}
    notify = {"reopen_minutes": 30}
    dingtalk = {}
    auth_entries = []
    groups = []
    solutions = []
    mock = True


n = Notifier(NCfg(), db3)
out = n.raise_alerts("run-x", "g1", [
    {"severity": "P3", "summary": "重复createpay未做幂等拦截", "detail": "d1"},
    {"severity": "P2", "summary": "TRP真实错误码未透传", "detail": "d2"},
    {"severity": "P2", "summary": "TRP真实错误码未透传"},
])
rows = db3.q("SELECT * FROM alerts")
check("多异常只产一行（严重级取最高）",
      len(rows) == 1 and rows[0]["severity"] == "P2", str([(r["severity"], r["summary"]) for r in rows]))
check("行摘要串联去重全部异常",
      rows[0]["summary"] == "重复createpay未做幂等拦截；TRP真实错误码未透传",
      rows[0]["summary"])
check("行明细合并保留", rows[0]["detail"] == "d1\nd2", repr(rows[0]["detail"]))

# ---------- 8. prompt 契约：问题分析正文 + 一报一题报警数据口径 ----------
check("输出契约含 analysis 问题分析字段",
      '"analysis"' in engine.PROMPT_TEMPLATE and "问题分析正文" in engine.PROMPT_TEMPLATE
      and "①问题现象" in engine.PROMPT_TEMPLATE and "⑤排除项" in engine.PROMPT_TEMPLATE)
check("一报一题明确到报警数据口径（同规则不同订单不进 anomalies）",
      "其他报警数据（不同订单" in engine.PROMPT_TEMPLATE
      and "属其他报警数据" in engine.PROMPT_TEMPLATE)
check("evidence 降级为执行记录口径",
      "执行记录" in engine.PROMPT_TEMPLATE and "≤60字" in engine.PROMPT_TEMPLATE)
check("旧排查过程标题已移除", "排查过程与证据" not in engine.PROMPT_TEMPLATE)

# ---------- 9. 引擎边界字段归一（V37：level/description/title/字符串异常/结构化 analysis） ----------
r_norm = engine._normalize_result({"anomalies": [
    {"level": "P3", "description": "改签单830614785185回填失败C-1-6007卡单"},
    "订单91234567890 金额不一致",
    {"severity": "P2", "summary": "既有规范字段保持原样"},
    {"title": "TRP支付成功路径以ERROR级别输出空对象日志", "level": "P3", "detail": "d"},
], "analysis": {"①问题现象": "报警数据[826382259919]", "②关键事实": "C-1-6007回填失败"}})
check("level/description 归一为 severity/summary",
      r_norm["anomalies"][0]["severity"] == "P3"
      and r_norm["anomalies"][0]["summary"].startswith("改签单830614785185"),
      str(r_norm["anomalies"][0]))
check("字符串异常转 dict（报警行可读摘要）",
      r_norm["anomalies"][1] == {"summary": "订单91234567890 金额不一致"},
      str(r_norm["anomalies"][1]))
check("规范字段不被动覆盖",
      r_norm["anomalies"][2] == {"severity": "P2", "summary": "既有规范字段保持原样"},
      str(r_norm["anomalies"][2]))
check("title 同样归一为 summary",
      r_norm["anomalies"][3]["summary"] == "TRP支付成功路径以ERROR级别输出空对象日志"
      and r_norm["anomalies"][3]["severity"] == "P3",
      str(r_norm["anomalies"][3]))
check("结构化 analysis（①-⑤ dict）拍平为正文",
      r_norm["analysis"] == "①问题现象\n报警数据[826382259919]\n②关键事实\nC-1-6007回填失败",
      repr(r_norm["analysis"]))
check("非 dict 输入原样返回", engine._normalize_result(None) is None
      and engine._normalize_result({"anomalies": None})["anomalies"] is None)

# ---------- 10. reanalyze 新 run 继承报警数据身份（V37：一报一题同样适用于重分析） ----------
rid2 = asyncio.run(pp.reanalyze(rid1, "报告契约升级后重新生成"))
check("reanalyze 新 run 落业务id身份",
      db.one("SELECT alert_oid FROM runs WHERE run_id=?", rid2)["alert_oid"] == O1,
      str(db.one("SELECT alert_oid FROM runs WHERE run_id=?", rid2)))
check("reanalyze 完成后旧报警行退出待处理",
      db.one("SELECT status FROM alerts WHERE run_id=?", rid1)["status"] == "reanalyzed")

print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
sys.exit(0)
