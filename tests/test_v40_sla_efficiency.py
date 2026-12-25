"""V40 回归：报警采集→报告 10 分钟 SLA 提效包（用户确认：并发 2 路、聚合窗口 2 分钟）。
① 聚合窗口从消息真实到达时刻起算：worker 被占用导致的排队时间不再叠加进聚合等待，
   排队超窗的消息开批即冲刷（剩余窗口按到达时刻折算，过期为 0）；
② worker 路由串行（守卫/去重判定有序）、引擎分析有界并发：worker 不再被长分析占住，
   排队消息即时路由落库开 run；并发上限 notify.max_concurrent_analyses（默认 2）；
③ 分析方案沉淀与复用：成功且结论确定的问题类分析自动沉淀（normal/归因待定/含不确定
   表述不沉淀），同类报警（同规则+同错误码签名）命中注入引擎上下文优先按已验证路径
   快速核验，hits 复用计数、审计（playbook_saved/playbook_reused）与报告标注齐全。
运行：./.venv/bin/python tests/test_v40_sla_efficiency.py
"""
import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import localagent.engine as eng_mod
from localagent import matcher
from localagent.db import DB
from localagent.notify import Notifier
from localagent.pipeline import UNCERTAIN_MARKERS
from localagent.pipeline import Pipeline

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


TZ8 = timezone(timedelta(hours=8))
read_entry = {"id": "read-g1", "app": "dingtalk", "scope": "read", "enabled": True,
              "feature": "读取群消息", "constraints": {"groups": ["g1"]},
              "alertRules": [{"type": "keyword", "keywords": ["报警"]}]}
reply_entry = {"id": "dt-reply", "app": "dingtalk", "scope": "write",
               "feature": "回复分析结论到值班群",
               "constraints": {"groups": ["g1"]}, "enabled": True}


def alert_text(ts, rule_group, metric, order, summary="预订变价校验失败，金额不一致"):
    return (f"{ts.strftime('%Y/%m/%d %H:%M')}\n华扬\nchange-flight-tp\n{rule_group}\n{metric}\n"
            "共有1条数据触发[warning]报警，摘要：\n"
            f"* [国内,3487,国内旗舰店,b2c] 成功率 [当前值为: 0]\n订单{order}{summary}\n")


def err_alert_text(ts, order):
    return (f"{ts.strftime('%Y/%m/%d %H:%M')}\n华扬\nchange-flight-tp\n"
            "改签底座-offer生单指标\n国内-offer生单成功率\n"
            "共有1条数据触发[critical]报警，摘要：\n"
            f"* [国内,{order},C-1-6007,占座被拒,b2c] 成功率\n")


class FakeDing:
    def __init__(self):
        self.calls = []

    def reply(self, g, t):
        self.calls.append((g, t))
        return True


ws = tempfile.mkdtemp()
db = DB(os.path.join(ws, "t.sqlite"))


class Cfg:
    workspace = ws
    agent = {}
    notify = {}  # mock 默认 agg=0 即时分析、无冷却
    dingtalk = {"reply_enabled": True, "listen_all": True}
    auth_entries = [read_entry, reply_entry]
    groups = []
    solutions = []
    mock = True


now_dt = datetime.now(TZ8)

# ---------- 1. 报警签名（沉淀归并键）：规则名 + 错误码细分 ----------
sig_plain = matcher.alert_signature(alert_text(now_dt - timedelta(minutes=1),
                                               "改签底座-改签预定指标",
                                               "【国内旗舰店】-成功率", "70000000000001"))
check("签名取规则名（无错误码）",
      sig_plain == "rule:改签底座-改签预定指标 · 【国内旗舰店】-成功率", str(sig_plain))
sig_err = matcher.alert_signature(err_alert_text(now_dt - timedelta(minutes=1), "830614785185"))
check("签名带错误码细分（同规则不同码=不同问题）",
      sig_err == "rule:改签底座-offer生单指标 · 国内-offer生单成功率|err:C-1-6007",
      str(sig_err))
check("非报警文本不参与沉淀/复用",
      matcher.alert_signature("中午吃什么") is None
      and matcher.alert_signature("") is None)

# ---------- 2. 沉淀门禁：质量不达标的结论不沉淀 ----------
p = Pipeline(Cfg(), db, Notifier(Cfg(), db), FakeDing())
text_seed = alert_text(now_dt - timedelta(minutes=1), "改签底座-改签预定指标",
                       "【国内旗舰店】-成功率", "70000000000001")
good_result = {"normal": False,
               "conclusion": "【外部域问题】行业平台占座被拒，域外返回失败",
               "summary": "订单70000000000001占座被拒",
               "evidence": [{"action": "flyeye-log-query 查询订单", "finding": "行业返回占座被拒",
                             "source_type": "log", "source_ref": "xx", "strength": "A"},
                            {"action": "memory 检索历史经验", "finding": "同类报警为外部域问题"}],
               "anomalies": [{"severity": "P3", "summary": "单订单占座被拒"}],
               "skills_used": ["flyeye-log-query"]}

check("normal 结论不沉淀",
      p._sediment_playbook("run-seed-ok", text_seed,
                           dict(good_result, normal=True), "eng", "v") is None
      and db.one("SELECT 1 FROM analysis_playbooks") is None)
check("含不确定表述的结论不沉淀",
      p._sediment_playbook("run-seed-unc", text_seed,
                           dict(good_result, conclusion="疑似行业平台返回失败"), "eng", "v") is None)
check("归因待定结论不沉淀",
      p._sediment_playbook("run-seed-tbd", text_seed,
                           dict(good_result, conclusion="【归因待定】证据不足"), "eng", "v") is None)
check("无规则名（非 Sunfire）不沉淀",
      p._sediment_playbook("run-seed-plain", "帮我看下订单 123 失败原因",
                           good_result, "eng", "v") is None)

saved = p._sediment_playbook("run-seed-1", text_seed, good_result, "qodercli", "1.20")
row = db.one("SELECT * FROM analysis_playbooks WHERE signature=?", sig_plain)
check("合格结论沉淀：根因/路径/skill 落库",
      saved == sig_plain and row is not None
      and row["conclusion"].startswith("【外部域问题】")
      and json.loads(row["evidence"])[0]["action"] == "flyeye-log-query 查询订单"
      and json.loads(row["skills_used"]) == ["flyeye-log-query"]
      and row["hits"] == 0 and row["source_run_id"] == "run-seed-1", str(dict(row) if row else None))
check("沉淀打审计 playbook_saved",
      db.one("SELECT 1 FROM audit_logs WHERE action='playbook_saved' AND run_id='run-seed-1'"))

# 再沉淀：内容以最新 run 覆盖，hits（复用计数）不被覆盖
saved2 = p._sediment_playbook("run-seed-2", text_seed,
                              dict(good_result, conclusion="【外部域问题】行业平台返回失败(更新)"),
                              "qodercli", "1.21")
row2 = db.one("SELECT conclusion, source_run_id, hits, updated_at FROM analysis_playbooks "
              "WHERE signature=?", sig_plain)
check("同签名再沉淀以最新 run 覆盖且保留 hits",
      saved2 == sig_plain and row2["source_run_id"] == "run-seed-2"
      and row2["conclusion"].endswith("(更新)") and row2["hits"] == 0, str(dict(row2)))

# ---------- 3. 复用路径：同类报警命中注入引擎上下文 + hits 计数 + 报告标注 ----------
captured = {}


async def fake_analyze(cfg, db_, context, run_id):
    captured["text"] = context.get("text", "")
    await asyncio.sleep(0.02)
    return (dict(good_result), "fake-engine", "v40")


eng_mod.analyze, real_analyze = fake_analyze, eng_mod.analyze
try:
    r3 = asyncio.run(p.process({
        "msg_id": "pb-1", "group": "g1", "sender": "sunfire",
        "text": alert_text(now_dt - timedelta(minutes=2), "改签底座-改签预定指标",
                           "【国内旗舰店】-成功率", "70000000000099"), "at_me": False}))
finally:
    eng_mod.analyze = real_analyze
row_hits = db.one("SELECT hits, last_used_at FROM analysis_playbooks WHERE signature=?", sig_plain)
check("同类报警命中注入沉淀方案（引擎上下文含复用要求）",
      "沉淀分析方案" in captured.get("text", "")
      and "历史根因结论：【外部域问题】行业平台返回失败(更新)" in captured.get("text", "")
      and "按序快速核验" in captured.get("text", "")
      and "订单70000000000099" in captured.get("text", ""),
      captured.get("text", "")[:300])
check("复用后 hits 递增并写审计 playbook_reused",
      row_hits["hits"] == 1 and row_hits["last_used_at"] is not None
      and db.one("SELECT 1 FROM audit_logs WHERE action='playbook_reused' AND detail LIKE '%1次复用%'"))
check("复用产出的 run 正常完成", r3.get("handled") and r3.get("run_id")
      and db.one("SELECT status FROM runs WHERE run_id=?", r3["run_id"])["status"] == "success")
rp = db.one("SELECT report_path FROM runs WHERE run_id=?", r3["run_id"])["report_path"]
rj = json.load(open(os.path.join(ws, rp[:-3] + ".json"), encoding="utf-8"))
md = open(os.path.join(ws, rp), encoding="utf-8").read()
check("报告标注沉淀复用（侧车 + 正文头部）",
      rj.get("playbook", {}).get("hits") == 1 and "沉淀复用：命中同类报警沉淀方案" in md,
      str(rj.get("playbook")))

# ---------- 4. 聚合窗口从到达时刻起算 ----------
ws4 = tempfile.mkdtemp()
db4 = DB(os.path.join(ws4, "t.sqlite"))


class AggCfg(Cfg):
    workspace = ws4
    notify = {"aggregate_minutes": 5, "cooldown_seconds": 0}


p4 = Pipeline(AggCfg(), db4, Notifier(AggCfg(), db4), FakeDing())
sched = []


async def rec_flush(bkey, delay_s):
    sched.append((bkey, delay_s))


p4._schedule_flush = rec_flush
r_fresh = asyncio.run(p4.process({
    "msg_id": "w-1", "group": "g1", "sender": "sunfire",
    "text": alert_text(now_dt - timedelta(minutes=1), "改签底座-改签预定指标",
                       "【国内旗舰店】-成功率", "71000000000001"), "at_me": False}))
check("新鲜消息剩余完整窗口（≈5 分钟）",
      r_fresh.get("batched") and 290 < sched[0][1] <= 300, str(sched))
# 排队 6 分钟才被路由的消息：窗口早已从到达时刻耗尽 → 开批即冲刷（0 秒）
r_stale = asyncio.run(p4.process({
    "msg_id": "w-2", "group": "g1", "sender": "sunfire",
    "arrived_at": (datetime.now(TZ8) - timedelta(minutes=6)).isoformat(timespec="seconds"),
    "text": alert_text(now_dt - timedelta(minutes=7), "改签底座-offer生单指标",
                       "国内-offer生单成功率", "72000000000001"), "at_me": False}))
check("排队超窗消息开批即冲刷（剩余窗口按到达折算为 0）",
      r_stale.get("batched") and sched[1][1] <= 0.5, str(sched))
check("中途到达折算剩余窗口",
      115 < p4._flush_delay_s(
          (datetime.now(TZ8) - timedelta(minutes=3)).isoformat(timespec="seconds"), 5) <= 120)

# ---------- 5. worker 不被长分析占住：路由串行 + 引擎有界并发 ----------
ws5 = tempfile.mkdtemp()
db5 = DB(os.path.join(ws5, "t.sqlite"))


class ConcCfg(Cfg):
    workspace = ws5
    notify = {"max_concurrent_analyses": 2}


p5 = Pipeline(ConcCfg(), db5, Notifier(ConcCfg(), db5), FakeDing())
state = {"cur": 0, "max": 0, "calls": 0}


async def counting_analyze(cfg, db_, context, run_id):
    state["calls"] += 1
    state["cur"] += 1
    state["max"] = max(state["max"], state["cur"])
    await asyncio.sleep(0.15)
    state["cur"] -= 1
    return (dict(good_result), "fake-engine", "v40")


eng_mod.analyze = counting_analyze
try:
    async def concurrency_case():
        worker = asyncio.ensure_future(p5.worker_loop())
        for i, order in enumerate(("73000000000001", "73000000000002", "73000000000003")):
            await p5.enqueue({"msg_id": f"c-{i}", "group": "g1", "sender": "sunfire",
                              "text": alert_text(datetime.now(TZ8) - timedelta(minutes=1),
                                                 "改签底座-改签预定指标",
                                                 f"【旗舰店{i}】-成功率", order),
                              "at_me": False})
        # worker 不等引擎：3 条消息全部路由落库开 run（串行路由毫秒级）
        routed_in_flight = False
        for _ in range(100):
            n = db5.one("SELECT COUNT(*) c FROM runs")["c"]
            if n >= 3 and state["cur"] >= 1:
                routed_in_flight = True
                break
            await asyncio.sleep(0.02)
        # 全部完成（3 个分析 × 0.15s，2 并发 → ~0.3s）
        for _ in range(200):
            done = db5.one("SELECT COUNT(*) c FROM runs WHERE status='success'")["c"]
            if done >= 3:
                break
            await asyncio.sleep(0.05)
        worker.cancel()
        return routed_in_flight, done


    routed, done = asyncio.run(concurrency_case())
finally:
    eng_mod.analyze = real_analyze
check("worker 不被引擎占住：3 条消息已路由开 run 时引擎仍在跑",
      routed, f"cur={state['cur']}")
check("并发上限生效：3 个分析峰值并发=2，全部成功",
      state["max"] == 2 and state["calls"] == 3 and done == 3,
      f"max={state['max']} calls={state['calls']} done={done}")

# 并发上限可配：降为 1 → 串行执行
ws6 = tempfile.mkdtemp()
db6 = DB(os.path.join(ws6, "t.sqlite"))


class OneCfg(ConcCfg):
    workspace = ws6
    notify = {"max_concurrent_analyses": 1}


p6 = Pipeline(OneCfg(), db6, Notifier(OneCfg(), db6), FakeDing())
state["cur"] = state["max"] = state["calls"] = 0
eng_mod.analyze = counting_analyze
try:
    async def serial_case():
        worker = asyncio.ensure_future(p6.worker_loop())
        for i, order in enumerate(("74000000000001", "74000000000002")):
            await p6.enqueue({"msg_id": f"s-{i}", "group": "g1", "sender": "sunfire",
                              "text": alert_text(datetime.now(TZ8) - timedelta(minutes=1),
                                                 "改签底座-改签预定指标",
                                                 f"【单并发{i}】-成功率", order),
                              "at_me": False})
        for _ in range(200):
            done = db6.one("SELECT COUNT(*) c FROM runs WHERE status='success'")["c"]
            if done >= 2:
                break
            await asyncio.sleep(0.05)
        worker.cancel()
        return done


    done6 = asyncio.run(serial_case())
finally:
    eng_mod.analyze = real_analyze
check("并发上限可配（max=1 时峰值并发=1）",
      state["max"] == 1 and done6 == 2, f"max={state['max']}")

# ---------- 6. 直调 process 同步语义保持（测试/模拟注入/rerun 路径） ----------
r6 = asyncio.run(p.process({
    "msg_id": "dir-1", "group": "g1", "sender": "sunfire",
    "text": alert_text(now_dt - timedelta(minutes=1), "改签底座-改签预定指标",
                       "【直调】-成功率", "75000000000001"), "at_me": False}))
check("直调 process 同步等待分析完成（不带 deferred）",
      r6.get("run_id") and "deferred" not in r6
      and db.one("SELECT status FROM runs WHERE run_id=?", r6["run_id"])["status"] == "success",
      str(r6))

# ---------- 7. 源码契约：配置与主链路接线 ----------
src_pipe = open(os.path.join(os.path.dirname(__file__), "..", "localagent", "pipeline.py"),
                encoding="utf-8").read()
main_src = open(os.path.join(os.path.dirname(__file__), "..", "workspace", "config", "agent.yaml"),
                encoding="utf-8").read()
check("worker 路由 defer 提交并发池",
      "await self.process(msg, defer=True)" in src_pipe
      and "asyncio.ensure_future(self._execute_analysis(actx))" in src_pipe)
check("agent.yaml 聚合窗口 2 分钟 + 并发 2 路（用户已确认）",
      "aggregate_minutes: 2" in main_src and "max_concurrent_analyses: 2" in main_src)
check("沉淀注入要求引擎重新取证（质量不降级）",
      "确认历史根因是否复现" in src_pipe and "立即放弃沉淀路径" in src_pipe)

print(f"\n{sum(1 for _, ok in PASS if ok)}/{len(PASS)} passed")
