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

# ---------- 11. V39 审计群归属过滤：卡片owner / 状态变更人 / 播报item级owner ----------
audit_entry = {"id": "read-ga", "app": "dingtalk", "scope": "read", "enabled": True,
               "feature": "读取审计群消息", "constraints": {"groups": ["ga"]},
               "alertRules": [{"type": "keyword", "keywords": ["【BCP】"]}]}
ws3 = tempfile.mkdtemp()
db3 = DB(os.path.join(ws3, "v39.sqlite"))


class V39Cfg:
    workspace = ws3
    agent = {}
    notify = {"aggregate_minutes": 0, "cooldown_seconds": 0}
    dingtalk = {"reply_enabled": True, "listen_all": True}
    auth_entries = [audit_entry]
    groups = []
    solutions = []
    mock = True


p39 = Pipeline(V39Cfg(), db3, Notifier(V39Cfg(), db3), FakeDing())
_now = lambda i: (_base + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")

CARD = ("###  【BCP】【交通】TRP和ATR改签单状态&金额不一致审计(TRP_ATR_MODIFY_STATUS_ADUIT)\n\n"
        "{ts} [BCP业务监控]业务规则:TRP和ATR改签单状态&金额不一致审计, "
        "最近 **5** 分钟内共发生了 **2** 次数据校验失败;"
        "[查看错误数据详情](http://bcp.alibaba-inc.com/rules/errorlist?processStatus=0&ruleCode={rc})\n\n"
        "**来源系统:** BCP\n\n**告警等级:** 中\n\n**错误数量:** 2[查看告警详情]"
        "(https://checkfree.alibaba-inc.com/unitecheck/warningdetail?type=2&id=97111531)\n\n"
        "**规则owner:** @{owner} \n\n**责任人:** @逍潞")
r_card_other = asyncio.run(p39.process({"msg_id": "card-other", "group": "ga", "sender": "bcp",
                                        "text": CARD.format(ts=_now(0), owner="陌华", rc="R39_A"),
                                        "at_me": False}))
check("他人owner卡片只记录不分析", r_card_other.get("reason") == "alarm_owner_not_me",
      str(r_card_other))
_row = db3.one("SELECT matched_rule, run_id FROM messages WHERE msg_id='card-other'")
check("他人owner卡片落库归属注记且无run",
      _row["matched_rule"] == "alarm_not_my_owner" and _row["run_id"] is None, str(_row))
r_card_mine = asyncio.run(p39.process({"msg_id": "card-mine", "group": "ga", "sender": "bcp",
                                        "text": CARD.format(ts=_now(1), owner="华扬", rc="R39_A"),
                                        "at_me": False}))
check("本人owner卡片正常分析", r_card_mine.get("run_id") is not None, str(r_card_mine))
r_card_at = asyncio.run(p39.process({"msg_id": "card-at", "group": "ga", "sender": "bcp",
                                      "text": CARD.format(ts=_now(2), owner="陌华", rc="R39_A")
                                      + " @华扬看下",
                                      "at_me": True}))
check("@我消息不受归属过滤", r_card_at.get("run_id") is not None, str(r_card_at))

STATE = ("### 核对告警状态变更通知 \n\n告警核对: \n【BCP】\n"
         "[【交通】国内改签费用数据有效性审计](http://bcp.alibaba-inc.com/rules/errorlist?"
         "ruleCode={rc})\n\n"
         "变更内容: {actor}于{ts}已接手[查看详情]"
         "(https://checkfree.alibaba-inc.com/unitecheck/warningdetail?type=2&id=97048687)\n\n"
         "告警状态: 已接手")
r_state_other = asyncio.run(p39.process({"msg_id": "state-other", "group": "ga", "sender": "checkfree",
                                         "text": STATE.format(actor="逍潞(374358)", ts=_now(3),
                                                              rc="FLIGGY_ATFLIGHT_CHANGE_FEE_ADUIT"),
                                         "at_me": False}))
check("他人接手的状态变更通知只记录不分析",
      r_state_other.get("reason") == "alarm_owner_not_me", str(r_state_other))
r_state_mine = asyncio.run(p39.process({"msg_id": "state-mine", "group": "ga", "sender": "checkfree",
                                        "text": STATE.format(actor="华扬(123456)", ts=_now(4),
                                                             rc="FLIGGY_ATFLIGHT_CHANGE_FEE_ADUIT"),
                                        "at_me": False}))
check("本人接手的状态变更通知正常分析", r_state_mine.get("run_id") is not None, str(r_state_mine))

RESP = ("### 改签履约-审计汇总-告警定时播报{d}\n\n今日未完结:2个\n\n"
        "**1.【BCP】【交通】[国内改签费用审计(FLIGGY_X)]"
        "(http://bcp.alibaba-inc.com/rules/errorlist?processStatus=0&ruleCode=FLIGGY_X)**\n\n"
        "**告警时间:** {t1}\n\n**规则owner:** @筱剑\n\n**责任人:** @华扬\n\n"
        "**2.【BCP】【交通】[生单同退改规则审计(FLIGGY_Y)]"
        "(http://bcp.alibaba-inc.com/rules/errorlist?processStatus=0&ruleCode=FLIGGY_Y)**\n\n"
        "**告警时间:** {t2}\n\n**规则owner:** @{o2}")
r_resp_foreign = asyncio.run(p39.process({"msg_id": "resp-foreign", "group": "ga", "sender": "bcp",
                                          "text": RESP.format(d=_now(5), t1=_now(5), t2=_now(5),
                                                              o2="陌华"), "at_me": False}))
check("责任人含本人但无本人owner规则的播报不分析（item级收紧）",
      r_resp_foreign.get("reason") == "broadcast_owner_not_me", str(r_resp_foreign))
r_resp_mine = asyncio.run(p39.process({"msg_id": "resp-mine", "group": "ga", "sender": "bcp",
                                        "text": RESP.format(d=_now(6), t1=_now(6), t2=_now(6),
                                                            o2="华扬"), "at_me": False}))
check("含本人owner规则的播报正常分析", r_resp_mine.get("run_id") is not None, str(r_resp_mine))

# ---------- 12. V39 他人接手清理：既往同规则采集随接手一并移除 ----------
r_card_b = asyncio.run(p39.process({"msg_id": "card-mine-b", "group": "ga", "sender": "bcp",
                                    "text": CARD.format(ts=_now(7), owner="华扬", rc="R39_B"),
                                    "at_me": False}))
check("R39_B 本人卡片正常分析（清理前基线）", r_card_b.get("run_id") is not None, str(r_card_b))
run_b = r_card_b["run_id"]
rep_b = db3.one("SELECT report_path FROM runs WHERE run_id=?", run_b)["report_path"]

r_take_b = asyncio.run(p39.process({"msg_id": "state-take-b", "group": "ga", "sender": "checkfree",
                                    "text": STATE.format(actor="陌华(300762)", ts=_now(8),
                                                         rc="R39_B"), "at_me": False}))
check("他人接手通知本身只记录不分析", r_take_b.get("reason") == "alarm_owner_not_me",
      str(r_take_b))
check("他人接手清理同规则既往 run 与消息",
      db3.one("SELECT 1 FROM runs WHERE run_id=?", run_b) is None
      and db3.one("SELECT 1 FROM messages WHERE msg_id='card-mine-b'") is None)
check("接手清理删除报告文件",
      not os.path.exists(os.path.join(ws3, rep_b)))
check("接手清理留审计（taken_over_cleanup）",
      db3.one("SELECT 1 FROM audit_logs WHERE action='taken_over_cleanup'") is not None)
check("接手通知本身保留归属注记",
      db3.one("SELECT matched_rule FROM messages WHERE msg_id='state-take-b'")["matched_rule"]
      == "alarm_not_my_owner")

r_take_a = asyncio.run(p39.process({"msg_id": "state-take-a", "group": "ga", "sender": "checkfree",
                                    "text": STATE.format(actor="逍潞(374358)", ts=_now(9),
                                                         rc="R39_A"), "at_me": False}))
check("接手清理同步移除该规则既往注记记录",
      db3.one("SELECT 1 FROM messages WHERE msg_id='card-other'") is None
      and db3.one("SELECT 1 FROM messages WHERE msg_id='card-mine'") is None
      and db3.one("SELECT 1 FROM messages WHERE msg_id='card-at'") is None)

r_take_x = asyncio.run(p39.process({"msg_id": "state-take-x", "group": "ga", "sender": "checkfree",
                                    "text": STATE.format(actor="陌华(300762)", ts=_now(10),
                                                         rc="FLIGGY_X"), "at_me": False}))
check("播报含本人 item 分析不被他人接手整体清理",
      db3.one("SELECT 1 FROM runs WHERE run_id=?", r_resp_mine["run_id"]) is not None,
      str(r_resp_mine))

r_card_c = asyncio.run(p39.process({"msg_id": "card-mine-c", "group": "ga", "sender": "bcp",
                                    "text": CARD.format(ts=_now(11), owner="华扬", rc="R39_C"),
                                    "at_me": False}))
check("R39_C 本人卡片正常分析（混批守卫基线）", r_card_c.get("run_id") is not None,
      str(r_card_c))
db3.insert("messages", ignore=True, msg_id="card-c-extra", group_name="ga", sender="bcp",
           received_at="2026-12-24T12:00:00+08:00", matched_entry_id="read-ga",
           matched_rule="kw:x", run_id=r_card_c["run_id"],
           source_text="同 run 的其他规则消息，不带 ruleCode")
r_take_c = asyncio.run(p39.process({"msg_id": "state-take-c", "group": "ga", "sender": "checkfree",
                                    "text": STATE.format(actor="陌华(300762)", ts=_now(12),
                                                         rc="R39_C"), "at_me": False}))
check("run 内混入他规则消息时跳过清理（防误删）",
      db3.one("SELECT 1 FROM runs WHERE run_id=?", r_card_c["run_id"]) is not None
      and db3.one("SELECT 1 FROM messages WHERE msg_id='card-c-extra'") is not None,
      str(r_take_c))

print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
sys.exit(0)
