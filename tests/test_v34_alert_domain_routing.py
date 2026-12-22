"""V34 回归（报警中心三项体验修复）：
① 批聚合按「群+报警家族」分组：同群窗口内不同故障类型（出票失败 vs 验价no fare）
   各开各批、各产独立 run/报告/回复，不再混进同一份报告；同家族仍合并；
   开批冷却带家族维度，跨家族不误伤、同家族 flush 后仍被抑制；
② 引擎域路由：改签域报警 prompt 注入 change-flight-business-analysis skill 强制指令，
   退票域注入 refund-business-analysis，中性/平局文本不注入；
③ 报警中心引擎失败 P3 的重试不再强制输入意见：failed/engine_unavailable run 渲染
   重试分析(rerun) 直跑按钮，仅「结论不准」的重新分析才要求补充输入。
运行：./.venv/bin/python tests/test_v34_alert_domain_routing.py
"""
import asyncio
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from localagent import engine
from localagent.db import DB
from localagent.notify import Notifier
from localagent.pipeline import Pipeline

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

read_entry = {"id": "read-g1", "app": "dingtalk", "scope": "read", "enabled": True,
              "feature": "读取群消息", "constraints": {"groups": ["g1"]},
              "alertRules": [{"type": "keyword", "keywords": ["报警"]}]}
reply_entry = {"id": "dt-reply", "app": "dingtalk", "scope": "write",
               "feature": "回复分析结论到值班群",
               "constraints": {"groups": ["g1"]}, "enabled": True}


class FakeDing:
    # reply 恒失败：正常结论自动回复转 pending_reply，payload 带身份头可供断言
    def reply(self, g, t):
        return False


# ---------- 1. 域判定 detect_domain ----------
check("改签域文本判定 change", engine.detect_domain(
    "change-flight-tp 改签 验价 报警") == "change")
check("退票域文本判定 refund", engine.detect_domain(
    "flyrp 退票费 退款 订单不一致") == "refund")
check("出票失败归改签域", engine.detect_domain("出票失败 订单91234567890") == "change")
check("改/退关键词平局不路由", engine.detect_domain("改签后退票") is None)
check("中性文本不路由", engine.detect_domain("酒店业务 报警") is None)

# ---------- 2. prompt 域路由注入 ----------
ws = tempfile.mkdtemp()


class PCfg:
    workspace = ws
    engines = {}


p1 = engine._build_prompt(PCfg, "change-flight-tp 改签出票失败 报警")
check("改签报警注入改签业务分析 skill 指令",
      "change-flight-business-analysis" in p1 and "域路由" in p1, p1[-200:])
p2 = engine._build_prompt(PCfg, "flyrp 退票费 退款失败 报警")
check("退票报警注入退票业务分析 skill 指令",
      "refund-business-analysis" in p2 and "域路由" in p2, p2[-200:])
p3 = engine._build_prompt(PCfg, "酒店业务 报警 异常")
check("中性报警不注入域路由",
      "change-flight-business-analysis" not in p3
      and "refund-business-analysis" not in p3)
check("基础模板仍在", "退改系统值班分析助手" in p3)

# ---------- 3. 批聚合按家族分离（不同故障类型不混报告） ----------
ws2 = tempfile.mkdtemp()
db = DB(os.path.join(ws2, "t.sqlite"))


class AggCfg:
    workspace = ws2
    agent = {}
    notify = {"aggregate_minutes": 5, "cooldown_seconds": 300}
    dingtalk = {"reply_enabled": True, "listen_all": True}
    auth_entries = [read_entry, reply_entry]
    groups = []
    solutions = []
    mock = True


cfg = AggCfg()
p = Pipeline(cfg, db, Notifier(cfg, db), FakeDing())

from datetime import datetime, timedelta, timezone
TZ8 = timezone(timedelta(hours=8))
_base = datetime.now(TZ8) - timedelta(minutes=2)
_t0 = _base.strftime("%Y/%m/%d %H:%M")
_t1 = (_base + timedelta(minutes=1)).strftime("%Y/%m/%d %H:%M")
_t2 = (_base + timedelta(minutes=2)).strftime("%Y/%m/%d %H:%M")
TICKET = (f"{_t0}\nsunfire\nchange-flight-tp\n改签底座-出票指标\n出票失败量\n"
          "共有1条数据触发[warning]报警，摘要：\n* [国内,C-1] 订单91234567890 出票失败")
NOFARE = (f"{_t1}\nsunfire\nchange-flight-tp\n改签底座-验价指标\n验价失败量\n"
          "共有1条数据触发[warning]报警，摘要：\n* [国际,3487] 订单91234567891 验价no fare")
NOFARE2 = (f"{_t2}\nsunfire\nchange-flight-tp\n改签底座-验价指标\n验价失败量\n"
           "共有1条数据触发[warning]报警，摘要：\n* [国际,3488] 订单91234567891 验价no fare")

r1 = asyncio.run(p.process({"msg_id": "t1", "group": "g1", "sender": "sunfire",
                            "text": TICKET, "at_me": False}))
r2 = asyncio.run(p.process({"msg_id": "t2", "group": "g1", "sender": "sunfire",
                            "text": NOFARE, "at_me": False}))
check("同群不同家族各自开批不混批", r1.get("batched") and r2.get("batched")
      and r1["batch_size"] == 1 and r2["batch_size"] == 1, str((r1, r2)))
check("跨家族新批不被同群 cooldown 误伤",
      db.one("SELECT 1 FROM messages WHERE matched_rule='cooldown'") is None)
r3 = asyncio.run(p.process({"msg_id": "t3", "group": "g1", "sender": "sunfire",
                            "text": NOFARE2, "at_me": False}))
check("同订单第二条并入同批（同一报警数据）", r3.get("batched") and r3["batch_size"] == 2, str(r3))

asyncio.run(p._flush(p._batch_key("g1", TICKET)))
asyncio.run(p._flush(p._batch_key("g1", NOFARE)))
check("两个家族产出两个独立 run",
      db.one("SELECT COUNT(*) c FROM runs")["c"] == 2,
      str(db.one("SELECT COUNT(*) c FROM runs")["c"]))
check("两个家族产出两份独立报告",
      db.one("SELECT COUNT(DISTINCT run_id) c FROM reports_meta")["c"] == 2)
mrows = db.q("SELECT msg_id, run_id FROM messages WHERE msg_id IN ('t1','t2','t3')")
rids = {m["run_id"] for m in mrows}
check("出票与验价消息分属不同 run", len(rids) == 2 and
      next(m["run_id"] for m in mrows if m["msg_id"] == "t1")
      != next(m["run_id"] for m in mrows if m["msg_id"] == "t2"))
check("两条验价消息共享同一 run",
      next(m["run_id"] for m in mrows if m["msg_id"] == "t2")
      == next(m["run_id"] for m in mrows if m["msg_id"] == "t3"))
check("两个家族各一条待回复（不混）",
      db.one("SELECT COUNT(*) c FROM auth_exec WHERE entry_id='dt-reply'")["c"] == 2)
rep_texts = []
for row in db.q("SELECT payload FROM auth_exec WHERE entry_id='dt-reply'"):
    try:
        rep_texts.append(json.loads(row["payload"])["markdown"])
    except Exception:
        pass
check("出票回复只含出票指标、验价回复只含验价指标（不混）",
      len(rep_texts) == 2 and any("出票指标" in x and "验价指标" not in x for x in rep_texts)
      and any("验价指标" in x and "出票指标" not in x for x in rep_texts),
      str([x[:80] for x in rep_texts]))

_t3 = (_base + timedelta(minutes=3)).strftime("%Y/%m/%d %H:%M")
# V36：flush 后同订单重复报警按报警数据归并（不重析）；不同订单开新批不被误伤
NOFARE3 = (f"{_t3}\nsunfire\nchange-flight-tp\n改签底座-验价指标\n验价失败量\n"
           "共有1条数据触发[warning]报警，摘要：\n* [国际,3489] 订单91234567891 验价no fare")
r_dup = asyncio.run(p.process({"msg_id": "t4", "group": "g1", "sender": "sunfire",
                               "text": NOFARE3, "at_me": False}))
check("flush 后同订单重复报警归并不重析", r_dup.get("reason") == "duplicate_alert"
      and r_dup.get("merged"), str(r_dup))
check("归并未新增 run", db.one("SELECT COUNT(*) c FROM runs")["c"] == 2)
NOFARE4 = (f"{_t3}\nsunfire\nchange-flight-tp\n改签底座-验价指标\n验价失败量\n"
           "共有1条数据触发[warning]报警，摘要：\n* [国际,3490] 订单91234567895 验价no fare")
r_new = asyncio.run(p.process({"msg_id": "t5", "group": "g1", "sender": "sunfire",
                               "text": NOFARE4, "at_me": False}))
check("不同订单开新批不被归并/冷却误伤", r_new.get("batched"), str(r_new))

# ---------- 4. 报警中心失败重试不强制输入意见（源码接线） ----------
src_web = open(os.path.join(REPO, "localagent", "webapp.py"), encoding="utf-8").read()
check("报警行查询带 run 状态", "r.status AS run_status" in src_web)
check("failed/engine_unavailable 行渲染 rerun 直跑按钮",
      'a["run_status"] in ("failed", "engine_unavailable")' in src_web
      and "重试分析" in src_web)
check("报警页提供无意见直跑的 rerun 函数",
      "按原始报警重新执行分析" in src_web and "/api/rerun/" in src_web)
check("重跑端点已存在（rerun 语义：按原始消息重分析）",
      '"/api/rerun/{run_id}"' in src_web)
check("结论不准的重新分析仍要求补充输入",
      "分析哪里不准" in src_web and "请输入补充信息" in src_web)

print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
sys.exit(0)
