"""V39 回归：采集/落库与分析解耦。
背景：worker 被长分析占用（曾 58 分钟）时，消息只在内存队列里等待、不落库，
消息中枢「失明」。修复：enqueue 采集即落库（matched_rule/run_id 留空 → 待分析），
process 消费后经 _mark_msg 回写路由/分析结果；直调 process 的合成消息由
_mark_msg 兜底补插，保持 process 独立可用。
覆盖：worker 忙时中枢实时可见、分析回写 run_id、received_at 保留真实到达时刻、
跳过规则回写、兜底插入、自回复回声不落库、私聊会话字段、flush 标记透传、
derive_state 新契约（NULL 规则=待分析、新早退规则=已忽略）。
运行：./.venv/bin/python tests/test_v37_collect_persist.py
"""
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from localagent.db import DB
from localagent.inbox import SKIP_REASONS, SKIP_RULES, collect, derive_state, skip_reason
from localagent.notify import Notifier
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


def alert_text(ts, order):
    return (f"{ts.strftime('%Y/%m/%d %H:%M')}\n华扬\nchange-flight-tp\n"
            "改签底座-改签预定指标\n【国内旗舰店】-成功率\n"
            "共有1条数据触发[warning]报警，摘要：\n"
            f"* [国内,3487,国内旗舰店,b2c] 成功率 [当前值为: 0]\n订单{order}预订变价校验失败，金额不一致\n")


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
    groups = [{"name": "g1", "mode": "alert", "id": "cid-1"}]
    solutions = []
    mock = True


p = Pipeline(Cfg(), db, Notifier(Cfg(), db), FakeDing())

# ---------- 1. worker 被长分析占用时，消息中枢仍实时可见（本次事故场景） ----------


async def blocked_worker_case():
    started = asyncio.Event()
    release = asyncio.Event()
    real_process = p.process

    async def slow_process(msg, defer=False):
        started.set()
        await release.wait()
        return await real_process(msg, defer=defer)

    p.process = slow_process
    worker = asyncio.ensure_future(p.worker_loop())
    msg = {"msg_id": "blk-1", "group": "g1", "sender": "sunfire",
           "text": alert_text(datetime.now(TZ8) - timedelta(minutes=1), "70000000000001"),
           "at_me": False}
    await p.enqueue(msg)
    await started.wait()  # worker 已拿到消息并阻塞在「长分析」里
    row = db.one("SELECT matched_rule, run_id, received_at, conversation_type, "
                 "conversation_id, reply_target FROM messages WHERE msg_id='blk-1'")
    visible = (row is not None and row["matched_rule"] is None
               and row["run_id"] is None and row["received_at"] is not None)
    p.process = real_process
    release.set()
    for _ in range(100):
        if db.one("SELECT COUNT(*) c FROM runs")["c"] >= 1:
            break
        await asyncio.sleep(0.05)
    worker.cancel()
    return visible, row


visible, row0 = asyncio.run(blocked_worker_case())
check("worker 忙时消息已落库可见（run/rule 空 → 待分析）", visible, str(dict(row0) if row0 else None))
check("群消息会话字段与回复目标落库",
      row0 and row0["conversation_type"] == "group" and row0["conversation_id"] == "cid-1"
      and row0["reply_target"] == "g1", str(dict(row0) if row0 else None))

# 分析完成后回写：run_id/规则/条目齐备，received_at 仍是采集时刻
db.exec("UPDATE messages SET received_at='2099-01-01T00:00:00+08:00' WHERE msg_id='blk-1'")
row1 = db.one("SELECT matched_rule, run_id, received_at, matched_entry_id, parsed_json "
              "FROM messages WHERE msg_id='blk-1'")
check("分析完成回写 run_id/规则/条目",
      row1["run_id"] and row1["matched_rule"] and row1["matched_entry_id"] == "read-g1",
      str(dict(row1)))
check("received_at 不被分析回写覆盖（保留采集时刻）",
      row1["received_at"] == "2099-01-01T00:00:00+08:00", str(row1["received_at"]))

# ---------- 2. 跳过规则回写：老报警只注记不开 run ----------
old_msg = {"msg_id": "stale-1", "group": "g1", "sender": "sunfire",
           "text": alert_text(datetime.now(TZ8) - timedelta(hours=5), "70000000000002"),
           "at_me": False}
p._persist_arrival(old_msg)
r2 = asyncio.run(p.process(old_msg))
row2 = db.one("SELECT matched_rule, run_id FROM messages WHERE msg_id='stale-1'")
check("老报警回写 stale_backfill 注记且不开 run",
      r2["reason"] == "stale_backfill" and row2["matched_rule"] == "stale_backfill"
      and row2["run_id"] is None, str(dict(row2)))

# ---------- 3. 直调 process（模拟注入）兜底补插完整行 ----------
sim = {"msg_id": "sim-xyz", "group": "g1", "sender": "tester",
       "text": alert_text(datetime.now(TZ8) - timedelta(minutes=1), "70000000000003"),
       "at_me": False, "no_aggregate": True}
r3 = asyncio.run(p.process(sim))
row3 = db.one("SELECT run_id, received_at, source_text, conversation_type FROM messages "
              "WHERE msg_id='sim-xyz'")
check("未经 enqueue 的消息兜底插入完整行",
      r3.get("run_id") and row3 and row3["run_id"] == r3["run_id"]
      and row3["received_at"] and row3["source_text"] == sim["text"]
      and row3["conversation_type"] == "group", str(dict(row3) if row3 else None))

# ---------- 4. 自回复回声不落库（降噪契约保持） ----------


async def echo_case():
    await p.enqueue({"msg_id": "echo-1", "group": "g1", "sender": "LocalAgent",
                     "text": "LocalAgent 分析结论（仅供参考）\n> 已确认：无异常", "at_me": False})
    return await p.process({"msg_id": "echo-1", "group": "g1", "sender": "LocalAgent",
                            "text": "LocalAgent 分析结论（仅供参考）\n> 已确认：无异常",
                            "at_me": False})


r4 = asyncio.run(echo_case())
check("自回复回声不落库（enqueue 与 process 双侧都不写）",
      r4["reason"] == "self_reply"
      and db.one("SELECT 1 FROM messages WHERE msg_id='echo-1'") is None, str(r4))

# ---------- 5. flush 标记经 enqueue 透传，不产生消息行 ----------


async def flush_case():
    while not p.queue.empty():  # 清掉已取消 worker 留下的残留消息
        p.queue.get_nowait()
    await p.enqueue({"__flush__": "g1::oid:none"})
    item = p.queue.get_nowait()
    return item


check("flush 标记透传队列且不落库",
      asyncio.run(flush_case()) == {"__flush__": "g1::oid:none"}
      and db.one("SELECT 1 FROM messages WHERE msg_id='__flush__'") is None)

# ---------- 6. 私聊消息采集即带会话字段 ----------


async def private_case():
    await p.enqueue({"msg_id": "pv-1", "group": "私聊:张三", "sender": "张三",
                     "text": "这个订单改签失败帮我看看", "at_me": True,
                     "conv_type": "private", "conv_id": "pcid-9",
                     "reply_target": "ou-zhangsan"})


asyncio.run(private_case())
row6 = db.one("SELECT conversation_type, conversation_id, reply_target, matched_rule "
              "FROM messages WHERE msg_id='pv-1'")
check("私聊采集带私聊会话字段",
      row6 and row6["conversation_type"] == "private" and row6["conversation_id"] == "pcid-9"
      and row6["reply_target"] == "ou-zhangsan", str(dict(row6) if row6 else None))

# ---------- 7. derive_state 新契约：NULL 规则=待分析，早退注记=已忽略 ----------
check("NULL 规则消息推导为待分析",
      derive_state({"matched_rule": None}, None, [], [], []) == "pending_analysis")
check("non_at_me_silent 注记推导为已忽略",
      derive_state({"matched_rule": "non_at_me_silent"}, None, [], [], []) == "ignored")
check("tasks_paused 注记推导为已忽略",
      derive_state({"matched_rule": "tasks_paused"}, None, [], [], []) == "ignored")
check("no_match 注记推导为已忽略",
      derive_state({"matched_rule": "no_match"}, None, [], [], []) == "ignored")

# ---------- 8. 早退分支回写（直调 process 前先落库，模拟 enqueue 路径） ----------
silent_msg = {"msg_id": "silent-1", "group": "g1", "sender": "user",
              "text": "中午吃什么", "at_me": False}
p._persist_arrival(silent_msg)


class SilentCfg(Cfg):
    dingtalk = {"reply_enabled": True, "listen_all": False}


p_silent = Pipeline(SilentCfg(), db, Notifier(SilentCfg(), db), FakeDing())
r8 = asyncio.run(p_silent.process(silent_msg))
row8 = db.one("SELECT matched_rule FROM messages WHERE msg_id='silent-1'")
check("listen_all 关闭时非@我回写 non_at_me_silent 注记",
      r8["reason"] == "non_at_me_silent" and row8["matched_rule"] == "non_at_me_silent",
      str(dict(row8) if row8 else None))

# ---------- 9. 家族级去重按 run 状态判「已有分析」：失败 run 不挡重析 ----------
# 事故场景：run 中断被标 failed 后，rerun/重试按原始报警重跑，
# 旧消息（仍挂着失败 run 的 run_id）不得把重跑判成 duplicate_alert 吞掉


def no_oid_alert_text(ts):
    return (f"{ts.strftime('%Y/%m/%d %H:%M')}\n华扬\nchange-flight-tp\n"
            "改签底座-offer生单指标\n国内-offer生单成功率\n"
            "共有1条数据触发[critical]报警，摘要：\n"
            "* [国内,C-1-1009,选择乘机人已值机不可改,b2c] 成功率\n")


_now = datetime.now(TZ8)
db.insert("runs", run_id="run-failed-seed", task_id="read-g1",
          trigger_type="dingtalk_alert", source="g1", status="failed",
          engine=None, engine_version=None,
          started_at=_now.isoformat(timespec="seconds"), finished_at=None,
          report_path=None, error_msg="进程重启，执行中断", source_text=None)
db.insert("messages", msg_id="seed-failed-1", group_name="g1", sender="sunfire",
          received_at=_now.isoformat(timespec="seconds"),
          matched_entry_id="read-g1", matched_rule="kw", run_id="run-failed-seed",
          source_text=no_oid_alert_text(_now - timedelta(minutes=1)))
r9 = asyncio.run(p.process({"msg_id": "retry-1", "group": "g1", "sender": "sunfire",
                            "text": no_oid_alert_text(_now - timedelta(minutes=1)),
                            "at_me": True}))
check("失败 run 的旧消息不把重跑判成重复报警（照常重新分析）",
      r9.get("run_id") and r9.get("run_id") != "run-failed-seed"
      and db.one("SELECT matched_rule FROM messages WHERE msg_id='retry-1'"
                 )["matched_rule"] != "duplicate_alert", str(r9))
# 对照：同一报警在成功 run 存在后仍正常去重
db.exec("UPDATE runs SET status='success' WHERE run_id=?", r9["run_id"])
r10 = asyncio.run(p.process({"msg_id": "retry-2", "group": "g1", "sender": "sunfire",
                             "text": no_oid_alert_text(_now - timedelta(minutes=1)),
                             "at_me": True}))
check("成功 run 存在后同家族同时刻报警仍去重",
      r10.get("reason") == "duplicate_alert", str(r10))

# ---------- 10. rerun 显式重跑：跳过时效守卫/冷却/聚合，立即重新分析 ----------
# 事故场景续：中断 run 标 failed 后重跑，报警时间已超迟到阈值（60min），
# 采集侧守卫（stale_backfill/stale_delivery/cooldown/聚合窗口）不得拦用户显式动作
db.insert("runs", run_id="run-rerun-seed", task_id="read-g1",
          trigger_type="dingtalk_alert", source="g1", status="failed",
          engine=None, engine_version=None,
          started_at=_now.isoformat(timespec="seconds"), finished_at=None,
          report_path=None, error_msg="进程重启，执行中断", source_text=None)
db.insert("messages", msg_id="seed-rerun-1", group_name="g1", sender="sunfire",
          received_at=_now.isoformat(timespec="seconds"),
          matched_entry_id="read-g1", matched_rule="kw", run_id="run-rerun-seed",
          source_text=no_oid_alert_text(_now - timedelta(minutes=90)))
r11 = asyncio.run(p.rerun("run-rerun-seed"))
_m11 = db.one("SELECT matched_rule, run_id FROM messages WHERE msg_id LIKE 'rerun-run-rerun-seed-%'")
check("rerun 跳过迟到/回填守卫与冷却，产出新 run",
      r11 and r11.get("run_id") and r11["run_id"] not in ("run-rerun-seed", "run-failed-seed")
      and _m11 and _m11["run_id"] == r11["run_id"]
      and _m11["matched_rule"] not in ("stale_delivery", "stale_backfill",
                                       "duplicate_alert", "cooldown"),
      f"{r11} | {_m11 and dict(_m11)}")

# ---------- 11. 已忽略必有理由：注记规则全集 ↔ 理由文案全集 ----------
check("SKIP_RULES 与 SKIP_REASONS 一一对应（新跳过规则必须补理由）",
      set(SKIP_RULES) == set(SKIP_REASONS),
      f"缺理由: {set(SKIP_RULES) - set(SKIP_REASONS)} | 多余: {set(SKIP_REASONS) - set(SKIP_RULES)}")
check("skip_reason 未知规则回退原始 code",
      skip_reason("future_rule") == "future_rule" and skip_reason("") == ""
      and skip_reason("cooldown") == SKIP_REASONS["cooldown"])

# collect 的 why：带 run 的已忽略给理由（手动忽略/草稿废弃），无 run 的由括号注记层展示
_now2 = datetime.now(TZ8).isoformat(timespec="seconds")
db.insert("runs", run_id="run-ign-seed", task_id="read-g1", trigger_type="dingtalk_alert",
          source="g1", status="success", engine=None, engine_version=None,
          started_at=_now2, finished_at=None, report_path=None, error_msg=None,
          source_text=None)
db.insert("messages", msg_id="seed-ign-1", group_name="g1", sender="sunfire",
          received_at=_now2, matched_entry_id="read-g1", matched_rule="kw",
          run_id="run-ign-seed", source_text=no_oid_alert_text(_now),
          conversation_type="group")
db.insert("alerts", alert_id="al-ign-1", run_id="run-ign-seed", source_group="g1",
          severity="P2", summary="x", detail="", status="ignored",
          created_at=_now2, acked_at=None, ignore_until=None, reopen_at=None)
items, _total = collect(db, Cfg(), state="ignored")
_ign = next(it for it in items if it["msg"]["msg_id"] == "seed-ign-1")
check("手动忽略的 why=报警已手动忽略",
      _ign["why"] == "报警已手动忽略" and _ign["state"] == "ignored", str(_ign["why"]))
db.insert("runs", run_id="run-rej-seed", task_id="read-g1", trigger_type="dingtalk_alert",
          source="g1", status="success", engine=None, engine_version=None,
          started_at=_now2, finished_at=None, report_path=None, error_msg=None,
          source_text=None)
db.insert("messages", msg_id="seed-rej-1", group_name="g1", sender="sunfire",
          received_at=_now2, matched_entry_id="read-g1", matched_rule="kw",
          run_id="run-rej-seed", source_text=no_oid_alert_text(_now),
          conversation_type="group")
db.insert("auth_exec", entry_id="dt-reply", run_id="run-rej-seed",
          action_type="message_write", matched=1, reject_reason="用户废弃",
          exec_result="rejected", ts=_now2)
items, _total = collect(db, Cfg(), state="ignored")
_rej = next(it for it in items if it["msg"]["msg_id"] == "seed-rej-1")
check("草稿废弃的 why=回复草稿已废弃",
      _rej["why"] == "回复草稿已废弃（用户丢弃）" and _rej["state"] == "ignored",
      str(_rej["why"]))
items, _total = collect(db, Cfg(), state="ignored")
_sys = next((it for it in items if it["msg"]["msg_id"] in ("stale-1", "silent-1")), None)
if _sys is not None:
    check("系统跳过行 why 留空（理由由括号注记层展示）", _sys["why"] == "", str(_sys["why"]))

print(f"\n{sum(1 for _, ok in PASS if ok)}/{len(PASS)} passed")
