"""V24 回归（统一消息中枢 Phase 1 批次三）：D6 收件箱读视图。
覆盖：derive_state 统一状态推导全矩阵（读时投影，设计 §3.3）、derive_source
来源判定、severity/entities/action_href 辅助、/inbox 页渲染（状态徽标、意图
标签、来源徽标、筛选、需人工介入置顶、钻入旧页链接、报告链接、原文详情）、
主导航「消息中枢」入口、旧三页零回归（/alerts /replies /private 照常渲染）。
运行：./.venv/bin/python tests/test_v24_inbox.py
"""
import asyncio
import inspect
import json
import os
import shutil
import sys

os.environ["LOCALAGENT_MOCK"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def M(**kw):
    base = {"matched_rule": "private_direct", "conversation_type": "private",
            "group_name": "私聊:张三", "run_id": None}
    base.update(kw)
    return base


def R(**kw):
    base = {"status": "success", "trigger_type": "dingtalk_private"}
    base.update(kw)
    return base


def AE(**kw):
    base = {"action_type": "ateye_write", "exec_result": "pending_confirm",
            "ts": "2026-12-20T12:00:00+08:00"}
    base.update(kw)
    return base


async def main():
    from localagent import configsync
    from localagent import inbox as ib
    ws = os.path.join(REPO, "tmp", "v24_ws")
    if os.path.exists(ws):
        shutil.rmtree(ws)
    os.makedirs(os.path.join(ws, "config"), exist_ok=True)
    os.makedirs(os.path.join(ws, "reports"), exist_ok=True)
    for f in ("agent.yaml", "auth_list.yaml", "solutions.yaml", "reply_policy.yaml",
              "skill_policy.yaml"):
        shutil.copy(os.path.join(REPO, "workspace", "config", f),
                    os.path.join(ws, "config", f))
    import yaml as _y
    ap = os.path.join(ws, "config", "agent.yaml")
    ad = _y.safe_load(open(ap)) or {}
    ad.setdefault("dingtalk", {})["listen_all"] = True
    ad.setdefault("notify", {})["aggregate_minutes"] = 0
    _y.safe_dump(ad, open(ap, "w"), allow_unicode=True, sort_keys=False)
    configsync.save_groups(ws, [
        {"name": "答疑群", "mode": "at_me", "id": "", "enabled": True},
        {"name": "底座测试群", "mode": "alert", "id": "cidAlert1", "enabled": True},
    ])
    os.environ["LOCALAGENT_WORKSPACE"] = ws
    from localagent.main import bootstrap
    app = bootstrap()
    db = app.db
    from localagent.db import now

    # ---------- 0. derive_state 全矩阵（设计 §3.3 表逐行） ----------
    check("无 run 跳过类 → 已忽略",
          ib.derive_state(M(matched_rule="cooldown"), None, [], [], []) == "ignored")
    check("无 run 非跳过 → 待分析",
          ib.derive_state(M(matched_rule="at_me_direct"), None, [], [], [])
          == "pending_analysis")
    check("run running → 分析中",
          ib.derive_state(M(run_id="r1"), R(status="running"), [], [], []) == "analyzing")
    check("写执行失败 → 需人工介入",
          ib.derive_state(M(run_id="r1"), R(), [], [], [AE(exec_result="failed")])
          == "needs_human")
    check("授权拒绝 → 需人工介入",
          ib.derive_state(M(run_id="r1"), R(), [], [], [AE(exec_result="rejected")])
          == "needs_human")
    check("无发送通道 → 需人工介入",
          ib.derive_state(M(run_id="r1"), R(), [],
                          [AE(action_type="message_write", exec_result="skipped")], [])
          == "needs_human")
    check("写执行 executing → 执行中",
          ib.derive_state(M(run_id="r1"), R(), [], [], [AE(exec_result="executing")])
          == "executing")
    check("pending_confirm → 执行待授权",
          ib.derive_state(M(run_id="r1"), R(), [], [], [AE()])
          == "pending_confirm")
    check("待回复新鲜 → 回复待确认",
          ib.derive_state(M(run_id="r1"), R(), [],
                          [AE(action_type="message_write", exec_result="pending_reply",
                              ts="2026-12-20T12:00:00+08:00")], [],
                          reply_cutoff="2026-12-15") == "pending_reply")
    check("待回复超期 → 已过期",
          ib.derive_state(M(run_id="r1"), R(), [],
                          [AE(action_type="message_write", exec_result="pending_reply",
                              ts="2026-12-01T12:00:00+08:00")], [],
                          reply_cutoff="2026-12-15") == "expired")
    check("replied → 已回复闭环",
          ib.derive_state(M(run_id="r1"), R(), [],
                          [AE(action_type="message_write", exec_result="replied")], [])
          == "replied")
    check("丢弃回复 → 已忽略",
          ib.derive_state(M(run_id="r1"), R(), [],
                          [AE(action_type="message_write", exec_result="rejected")], [])
          == "ignored")
    check("run failed → 失败可重试",
          ib.derive_state(M(run_id="r1"), R(status="failed"), [], [], [])
          == "failed_retry")
    check("引擎不可用 → 失败可重试",
          ib.derive_state(M(run_id="r1"), R(status="engine_unavailable"), [], [], [])
          == "failed_retry")
    check("alerts pending → 异常待处理",
          ib.derive_state(M(run_id="r1"), R(), [{"status": "pending"}], [], [])
          == "alert_pending")
    check("写执行完成且报警已结 → 已执行闭环",
          ib.derive_state(M(run_id="r1"), R(), [{"status": "acked"}], [],
                          [AE(exec_result="executed")]) == "executed")
    check("报警 pending 优先于已执行（仍有待确认项）",
          ib.derive_state(M(run_id="r1"), R(), [{"status": "pending"}], [],
                          [AE(exec_result="executed")]) == "alert_pending")
    check("alerts acked → 已确认闭环",
          ib.derive_state(M(run_id="r1"), R(), [{"status": "acked"}], [], [])
          == "acked")
    check("alerts ignored → 已忽略",
          ib.derive_state(M(run_id="r1"), R(), [{"status": "ignored"}], [], [])
          == "ignored")
    check("no_problem → 已分析无问题",
          ib.derive_state(M(run_id="r1"), R(), [{"status": "no_problem"}], [], [])
          == "no_problem")
    check("success 无 alerts 行 → 已分析无问题",
          ib.derive_state(M(run_id="r1"), R(), [], [], []) == "no_problem")

    # ---------- 1. 辅助推导 ----------
    check("来源：私聊 trigger", ib.derive_source(M(), R(trigger_type="dingtalk_private")) == "private")
    check("来源：@我 trigger", ib.derive_source(
        M(matched_rule="at_me_direct", conversation_type=None),
        R(trigger_type="dingtalk_at_me")) == "at_me")
    check("来源：报警 trigger", ib.derive_source(
        M(matched_rule="kw:验价失败", conversation_type=None),
        R(trigger_type="dingtalk_alert")) == "alert")
    check("来源：无 run 私聊列", ib.derive_source(M(), None) == "private")
    check("来源：无 run at_me_direct", ib.derive_source(
        M(matched_rule="at_me_direct", conversation_type=None), None) == "at_me")
    check("severity 取最重", ib.severity_of(
        [{"status": "pending", "severity": "P2"},
         {"status": "pending", "severity": "P1"}]) == "P1")
    check("severity 过滤 no_problem", ib.severity_of(
        [{"status": "no_problem", "severity": "OK"}]) == "")
    check("entities 提取", ib.entities_of(
        {"entities": {"order_ids": ["1234567890"], "trace_ids": ["abc"]}})
        == [("订单", "1234567890"), ("traceId", "abc")])
    it = {"state": "pending_reply", "source": "private", "run": None,
          "msg": M(group_name="私聊:张三")}
    check("action_href 待回复 → /replies", ib.action_href(it) == ("/replies", "去待回复工作台"))
    it["state"] = "pending_confirm"
    check("action_href 待授权 → /authlist", ib.action_href(it)[0] == "/authlist")
    it["state"] = "needs_human"
    check("action_href 需人工 → /authlist", ib.action_href(it)[0] == "/authlist")
    it["state"] = "alert_pending"
    check("action_href 异常待处理 → /alerts", ib.action_href(it)[0] == "/alerts")
    it["state"] = "no_problem"
    check("action_href 私聊闭环 → 会话详情", ib.action_href(it)[0].startswith("/private/conv"))

    # ---------- 2. E2E 数据：pipeline 真实链路 + 定向 fixture ----------
    r1 = await app.pipeline.process({"msg_id": "v24-m1", "group": "私聊:张三",
                                     "sender": "张三", "text": "帮我看看订单 9985903660001 退票费金额不一致",
                                     "at_me": False, "conv_type": "private",
                                     "conv_id": "cid-priv1", "reply_target": "张三"})
    check("私聊分析 run 产出", r1.get("handled") is True and r1.get("run_id"), str(r1))
    run1 = r1["run_id"]

    def seed_msg(mid, group, text, rule, run_id=None, conv=None, intent=None):
        db.insert("messages", ignore=True, msg_id=mid, group_name=group, sender="同事A",
                  received_at=now(), matched_entry_id="e", matched_rule=rule,
                  run_id=run_id, source_text=text, conversation_type=conv,
                  intent_type=(intent or {}).get("type"),
                  intent_json=json.dumps(intent, ensure_ascii=False) if intent else None)

    def seed_run(rid, status, trig, report=None):
        db.insert("runs", run_id=rid, task_id="t", trigger_type=trig, source="底座测试群",
                  status=status, engine="mock-qoder", engine_version="1.0",
                  started_at=now(), finished_at=now(), report_path=report, error_msg=None,
                  source_text="报警文本")

    # m2 报警群已确认闭环；m3 执行待授权；m4 失败可重试；m5 需人工介入；m6 跳过忽略
    seed_run("run-v24-2", "success", "dingtalk_alert", "reports/2026-12-20/run-v24-2.md")
    seed_msg("v24-m2", "底座测试群", f"[{now()[:16].replace('T', ' ')}]app-验价_报警 内容",
             "kw:验价失败",
             run_id="run-v24-2", intent={"type": "execute", "confidence": 0.9,
                                         "ask": "判定该报警", "entities": {}})
    db.insert("alerts", alert_id="al-v24-2", run_id="run-v24-2", source_group="底座测试群",
              severity="P2", summary="验价异常", detail="", status="acked",
              created_at=now(), acked_at=now(), ignore_until=None, reopen_at=None)
    seed_run("run-v24-3", "success", "dingtalk_alert")
    seed_msg("v24-m3", "底座测试群", "审计播报 TRP_INTER_MODIFY_STATUS_ADUIT 订单123",
             "audit:TRP", run_id="run-v24-3")
    db.insert("auth_exec", entry_id="ateye-write-modify-substatus", run_id="run-v24-3",
              action_type="ateye_write", matched=1, reject_reason="",
              exec_result="pending_confirm", ts=now())
    seed_run("run-v24-4", "failed", "dingtalk_alert")
    seed_msg("v24-m4", "底座测试群", "订单 9985903660002 验价失败报警", "kw:验价失败",
             run_id="run-v24-4")
    seed_run("run-v24-5", "success", "dingtalk_alert")
    seed_msg("v24-m5", "底座测试群", "订单 9985903660003 退款失败需订正", "kw:退款失败",
             run_id="run-v24-5")
    db.insert("auth_exec", entry_id="ateye-write-modify-substatus", run_id="run-v24-5",
              action_type="ateye_write", matched=1, reject_reason="Aone 鉴权失败",
              exec_result="failed", ts=now())
    seed_msg("v24-m6", "底座测试群", "重复报警文本", "duplicate_alert", run_id=None)
    seed_msg("v24-m7", "答疑群", "为什么验价会失败？是配置问题吗", "at_me_direct", run_id=None,
             intent={"type": "consult", "confidence": 0.85,
                     "ask": "解释验价失败原因", "entities": {}})

    # ---------- 3. /inbox 页渲染 ----------
    from localagent import webapp
    w = webapp.build_app(app)
    routes = {}
    for rt in w.routes:
        routes[getattr(rt, "path", "")] = rt

    def html_of(path, **kw):
        j = routes[path].endpoint(**kw)
        if inspect.isawaitable(j):
            j = asyncio.get_event_loop().run_until_complete(j)
        return j.body.decode()
    h = html_of("/inbox")
    check("主导航含消息中枢入口", "消息中枢" in h and 'href="/inbox"' in h)
    check("统一状态徽标渲染", "回复待确认" in h and "已确认·闭环" in h
          and "执行待授权" in h and "失败可重试" in h and "已忽略" in h)
    check("需人工介入置顶标红", "需人工介入" in h and "Aone 鉴权失败" in h
          and h.find("9985903660003") < h.find("9985903660001"),
          "needs_human card should sort first")
    check("意图标签渲染", "[执行]" in h and "[咨询]" in h and "判定该报警" in h)
    check("来源徽标渲染", ">私聊<" in h and ">@我<" in h and ">报警<" in h)
    check("异常等级渲染", ">P2<" in h)
    check("筛选区渲染", "待确认回复" in h and "钉群（@我+报警）" in h and "关键词" in h)
    check("钻入旧页链接", "/replies" in h and "/authlist" in h)
    check("跳过消息带规则注记", "duplicate_alert" in h)
    check("失败卡提供重试与补充线索按钮（V38）",
          "inboxRerun('run-v24-4')" in h and "inboxReanalyze('run-v24-4')" in h
          and "补充线索重新分析" in h, h[h.find("failed"):h.find("failed") + 200]
          if "failed" in h else "")
    _src = open(os.path.join(os.path.dirname(__file__), "..", "localagent", "webapp.py"),
                encoding="utf-8").read()
    check("reanalyze 消息重定向跟随报警数据链（V38）",
          "SELECT run_id FROM runs WHERE alert_oid=?" in _src
          and "alert_oid_of(_run0[\"source_text\"]" in _src)

    # ---------- 4. 筛选 ----------
    items, total = ib.collect(db, app.cfg, state="reply")
    check("state=reply 仅待回复", total >= 1 and
          all(i["state"] in ("pending_reply", "expired") for i in items), str(total))
    items, _ = ib.collect(db, app.cfg, state="pending")
    check("state=pending 含需人工/失败/待处理", any(i["state"] == "needs_human" for i in items)
          and any(i["state"] == "failed_retry" for i in items))
    items, _ = ib.collect(db, app.cfg, source="private")
    check("source=private 仅私聊", items and all(i["source"] == "private" for i in items))
    items, _ = ib.collect(db, app.cfg, itype="execute")
    check("itype=execute 仅执行意图", items and
          all(i["intent_type"] == "execute" for i in items))
    items, _ = ib.collect(db, app.cfg, kw="9985903660002")
    check("关键词过滤", len(items) == 1 and items[0]["msg"]["msg_id"] == "v24-m4",
          str(len(items)))
    items, _ = ib.collect(db, app.cfg, days=1)
    check("时间窗过滤（全部当日 fixture 命中）", len(items) >= 6)
    items, _ = ib.collect(db, app.cfg, state="done")
    check("state=done 已闭环组", any(i["state"] == "acked" for i in items))

    # ---------- 5. 私聊链路状态（pipeline 产物） ----------
    row = db.one("SELECT intent_type FROM messages WHERE msg_id='v24-m1'")
    items, _ = ib.collect(db, app.cfg, kw="9985903660001")
    check("私聊真实链路推导为待回复", len(items) == 1
          and items[0]["state"] == "pending_reply"
          and items[0]["intent_type"] == "execute", str([i["state"] for i in items]))
    check("私聊消息意图列落库", row["intent_type"] == "execute")

    # ---------- 6. 旧三页零回归 ----------
    h = html_of("/alerts")
    check("报警中心照常渲染", "报警中心" in h)
    h = html_of("/replies")
    check("待回复工作台照常渲染", "待回复工作台" in h)
    red = routes["/private"].endpoint()
    check("私聊旧链接 307 重定向（V28 并入消息中枢）",
          getattr(red, "status_code", None) == 307
          and "/inbox?source=private" in (red.headers.get("location") or ""))
    h = html_of("/inbox", source="private")
    check("私聊分类照常渲染", "消息中枢 · 私聊消息" in h)
    h = html_of("/inbox", state="reply")
    check("筛选参数透传分页", "state=reply" in h)

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
