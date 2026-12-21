"""V31 回归（消息中枢批量删除，用户指令：钉群消息和私聊消息支持多选批量删除）：
① 钉群消息视图逐卡 checkbox + 全选/删除选中工具条；私聊视图逐会话 checkbox；
② API /api/inbox/bulk_delete：msg_ids 删消息、sessions 删整会话（仅 私聊: 前缀）；
③ 级联规则：仅删已无消息引用且已完成的 run（auth_exec/alerts/evidence/
   reports_meta/runs）；仍在运行的 run 跳过；聚合批未删完时 run 保留；
④ URL-quote 编解码回环（页面 value 与 API 参数口径一致）。
运行：./.venv/bin/python tests/test_v31_inbox_bulk_delete.py
"""
import asyncio
import os
import shutil
import sys
import urllib.parse as _u

os.environ["LOCALAGENT_MOCK"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeReq:
    def __init__(self, payload):
        self._p = payload

    async def json(self):
        return self._p


async def main():
    from localagent import configsync
    ws = os.path.join(REPO, "tmp", "v31_ws")
    if os.path.exists(ws):
        shutil.rmtree(ws)
    os.makedirs(os.path.join(ws, "config"), exist_ok=True)
    os.makedirs(os.path.join(ws, "reports"), exist_ok=True)
    for f in ("agent.yaml", "auth_list.yaml", "solutions.yaml",
              "skill_policy.yaml", "reply_policy.yaml"):
        shutil.copy(os.path.join(REPO, "workspace", "config", f),
                    os.path.join(ws, "config", f))
    configsync.save_groups(ws, [
        {"name": "底座测试群", "mode": "alert", "id": "cidA1", "enabled": True},
        {"name": "审计群", "mode": "both", "id": "cidB2", "enabled": True},
    ])
    os.environ["LOCALAGENT_WORKSPACE"] = ws
    from localagent.main import bootstrap
    app = bootstrap()
    db = app.db

    # ---------- 造数据：共享 run 的聚合批 / 独立 run / 运行中 run / 私聊会话 ----------
    from localagent.db import now

    def run(rid, finished=True, trig="dingtalk_alert"):
        db.insert("runs", run_id=rid, trigger_type=trig, status="done",
                  started_at=now(), finished_at=now() if finished else None)

    def seed(mid, group, text, run_id=None, conv=None, sender="同事A"):
        db.insert("messages", ignore=True, msg_id=mid, group_name=group,
                  sender=sender, received_at=now(), matched_entry_id="e",
                  matched_rule="kw:验价失败", run_id=run_id, source_text=text,
                  conversation_type=conv, msg_time="2026-12-21 10:00:00")

    run("v31-r-shared")          # 聚合批：m1+m2 共享
    run("v31-r-solo")            # m3 独立
    run("v31-r-live", finished=False)   # 运行中：m4
    run("v31-r-pv", trig="dingtalk_private")  # 私聊分析 run
    seed("v31-m1", "底座测试群", "报警A", "v31-r-shared")
    seed("v31-m2", "底座测试群", "报警B", "v31-r-shared")
    seed("v31-m3", "审计群", "报警C", "v31-r-solo")
    seed("v31-m4", "底座测试群", "报警D", "v31-r-live")
    seed("v31-p1", "私聊:张三", "查改签失败", "v31-r-pv", conv="private", sender="张三")
    seed("v31-p2", "私聊:张三", "闲聊一条", None, conv="private", sender="张三")
    for rid in ("v31-r-shared", "v31-r-solo", "v31-r-pv"):
        db.insert("alerts", alert_id=f"al-{rid}", run_id=rid, source_group="g",
                  severity="WARN", summary="s", status="pending", created_at=now())
        db.insert("auth_exec", entry_id="e1", run_id=rid, action_type="message_write",
                  matched=1, exec_result="pending_reply", ts=now())
    db.conn.commit()

    # ---------- 1. 页面渲染：checkbox 与工具条 ----------
    from localagent import webapp
    w = webapp.build_app(app)
    import inspect
    routes = {getattr(rt, "path", ""): rt for rt in w.routes}

    def html_of(path, **kw):
        j = routes[path].endpoint(**kw)
        if inspect.isawaitable(j):
            j = asyncio.get_event_loop().run_until_complete(j)
        return j.body.decode()

    h = html_of("/inbox", source="group")
    check("钉群消息卡片渲染批量删除 checkbox（class=sel）",
          "class='sel'" in h and f"value='{_u.quote('v31-m1')}'" in h, h[:0])
    check("钉群消息视图含全选/删除选中工具条与 JS",
          "全选本页" in h and "inboxBulkDelete()" in h and "/api/inbox/bulk_delete" in h)
    h = html_of("/inbox", source="private")
    check("私聊会话卡片渲染 checkbox（会话名 URL-quote 编码）",
          "class='sel'" in h and f"value='{_u.quote('私聊:张三')}'" in h)
    check("私聊视图含删除选中会话按钮与 JS",
          "删除选中会话" in h and "pvtBulkDelete()" in h and "/api/inbox/bulk_delete" in h)

    # ---------- 2. API：删聚合批一条 → run 保留 ----------
    api = routes["/api/inbox/bulk_delete"].endpoint
    j = await api(FakeReq({"msg_ids": [_u.quote("v31-m1")]}))
    check("URL-quote 回环：删除 1 条消息", j.get("messages") == 1, str(j))
    check("聚合批共享 run 保留（另一消息仍引用）",
          db.one("SELECT 1 FROM runs WHERE run_id='v31-r-shared'") is not None
          and db.one("SELECT 1 FROM messages WHERE msg_id='v31-m2'") is not None)
    check("共享 run 的 alerts/auth_exec 未级联",
          db.one("SELECT 1 FROM alerts WHERE run_id='v31-r-shared'") is not None
          and db.one("SELECT 1 FROM auth_exec WHERE run_id='v31-r-shared'") is not None)

    # ---------- 3. 删完聚合批 → 孤儿 run 级联 ----------
    j = await api(FakeReq({"msg_ids": ["v31-m2"]}))
    check("删第二条消息", j.get("messages") == 1, str(j))
    check("孤儿 run 级联删除（runs/alerts/auth_exec）",
          j.get("runs") == 1 and j.get("alerts") == 1 and j.get("auth_exec") == 1
          and db.one("SELECT 1 FROM runs WHERE run_id='v31-r-shared'") is None
          and db.one("SELECT 1 FROM alerts WHERE run_id='v31-r-shared'") is None)
    check("未选中的独立 run 不受影响",
          db.one("SELECT 1 FROM runs WHERE run_id='v31-r-solo'") is not None)

    # ---------- 4. 运行中 run：消息可删、run 跳过 ----------
    j = await api(FakeReq({"msg_ids": ["v31-m4"]}))
    check("运行中 run 的消息删除成功", j.get("messages") == 1, str(j))
    check("运行中 run 本体保留（finished_at 为空）",
          db.one("SELECT 1 FROM runs WHERE run_id='v31-r-live'") is not None)

    # ---------- 5. 私聊整会话删除 ----------
    j = await api(FakeReq({"sessions": [_u.quote("私聊:张三")]}))
    check("整会话删除 2 条消息（含无 run 闲聊）", j.get("messages") == 2, str(j))
    check("私聊 run 级联删除",
          j.get("runs") == 1
          and db.one("SELECT 1 FROM runs WHERE run_id='v31-r-pv'") is None
          and db.one("SELECT 1 FROM messages WHERE group_name='私聊:张三'") is None)

    # ---------- 6. 安全校验：非私聊前缀会话拒绝 / 空参报错 ----------
    before = db.one("SELECT COUNT(*) c FROM messages")["c"]
    j = await api(FakeReq({"sessions": ["底座测试群"]}))
    check("非 私聊: 前缀会话被拒绝（防止越权删群消息）",
          j.get("error") and db.one("SELECT COUNT(*) c FROM messages")["c"] == before)
    j = await api(FakeReq({}))
    check("空参数报错", bool(j.get("error")), str(j))

    # ---------- 7. 审计落库 ----------
    n = db.q("SELECT COUNT(*) c FROM audit_logs WHERE action='inbox_bulk_delete'")
    check("批量删除动作全部落审计（4 次成功删除）", n[0]["c"] == 4, str(dict(n[0])))

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
