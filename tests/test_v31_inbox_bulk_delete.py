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
                  severity="WARN", summary="改签验价失败", status="pending",
                  created_at=now())
        db.insert("auth_exec", entry_id="e1", run_id=rid, action_type="message_write",
                  matched=1, exec_result="pending_reply", ts=now())
    db.conn.commit()

    # ---------- 1. 页面渲染：checkbox 与工具条 ----------
    from localagent import inbox as ib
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
          "class='sel'" in h and f"value='{_u.quote('v31-m1')}'" in h)
    check("钉群消息视图含全选/删除选中工具条与 JS",
          "全选本页" in h and "inboxBulkDelete()" in h and "/api/inbox/bulk_delete" in h)
    check("勾选跨页持久化（localStorage + 逐项 onchange 跟踪）",
          "inboxBulkMsgIds" in h and "localStorage" in h
          and "onchange='inboxTrack(this)'" in h and "清空选择" in h)
    check("钉群下拉筛选渲染群选项", "name='group'" in h and "底座测试群" in h
          and "审计群" in h)
    h_f = html_of("/inbox", source="group", group="审计群")
    check("群筛选精确过滤（仅该群消息）", "报警C" in h_f and "报警A" not in h_f)
    h = html_of("/inbox", source="private")
    check("私聊会话卡片渲染 checkbox（会话名 URL-quote 编码）",
          "class='sel'" in h and f"value='{_u.quote('私聊:张三')}'" in h)
    check("私聊视图含删除选中会话按钮与 JS",
          "删除选中会话" in h and "pvtBulkDelete()" in h and "/api/inbox/bulk_delete" in h)
    check("私聊勾选跨页持久化（会话 key + 清空选择）",
          "inboxBulkSessions" in h and "pvtSelClear()" in h)
    check("私聊视图渲染模糊筛选表单",
          "按人名/消息内容模糊筛选" in h and "name='kw'" in h)

    # ---------- 1b. kw 模糊筛选：正文/群名/发送人/报警 summary ----------
    its, _t = ib.collect(db, app.cfg, source="group", kw="验价")
    check("kw 模糊匹配报警 summary（消息正文不含关键词）",
          {it["msg"]["msg_id"] for it in its} == {"v31-m1", "v31-m2", "v31-m3"},
          str([it["msg"]["msg_id"] for it in its]))
    its, _t = ib.collect(db, app.cfg, source="group", kw="审计群")
    check("kw 模糊匹配群名", [it["msg"]["msg_id"] for it in its] == ["v31-m3"])
    its, _t = ib.collect(db, app.cfg, kw="张三")
    check("kw 模糊匹配发送人（私聊消息）",
          {it["msg"]["msg_id"] for it in its} == {"v31-p1", "v31-p2"})
    rows, total_s, *_rest = ib.private_sessions(db, app.cfg, kw="闲聊")
    check("私聊 kw 匹配人名或消息内容（会话级）",
          [r["sess"] for r in rows] == ["私聊:张三"])

    # ---------- 1c. 跳页容错：空串/非数字参数不再 422 ----------
    h = html_of("/inbox", source="group", page_n="", days="", per="")
    check("消息中枢跳页空参/非数字容错（回退默认值）",
          "消息中枢" in h and "当前筛选条件下没有消息" not in h)
    h = html_of("/history", days="abc", page_n="", per="")
    check("历史记录跳页空参/非数字容错", "历史工作记录" in h)

    # ---------- 1d. 全部勾选 ids 端点（跨页全选数据源） ----------
    j = routes["/api/inbox/ids"].endpoint(source="group", group="审计群")
    check("inbox ids 按群筛选返回 URL-quote 后 msg_id",
          j["msg_ids"] == [_u.quote("v31-m3")] and j["total"] == 1, str(j))
    j = routes["/api/inbox/ids"].endpoint(source="private")
    check("inbox ids 私聊维度返回会话", j["sessions"] == [_u.quote("私聊:张三")], str(j))
    j = routes["/api/history/ids"].endpoint(days="7")
    check("history ids 返回当前窗口全部 run",
          set(j["run_ids"]) == {"v31-r-shared", "v31-r-solo", "v31-r-live", "v31-r-pv"}
          and j["total"] == 4, str(j))
    j = routes["/api/history/ids"].endpoint(days="7", trigger="dingtalk_private")
    check("history ids 支持触发类型筛选", j["run_ids"] == ["v31-r-pv"], str(j))

    # ---------- 1e. 历史记录页面：勾选 + 跨页 + 全部勾选 ----------
    h = html_of("/history", days="7")
    check("历史记录渲染 run 勾选框与删除工具条",
          "class='sel'" in h and "histBulkDelete()" in h
          and "全部勾选（跨页，按当前筛选）" in h)
    check("历史记录勾选跨页持久化与全选数据源",
          "historyBulkRunIds" in h and "histSelAllIds()" in h
          and "/api/history/ids" in h)
    check("消息中枢全部勾选按钮", "inboxSelAllIds()" in html_of("/inbox", source="group"))
    check("私聊全部勾选按钮", "pvtSelAllIds()" in html_of("/inbox", source="private"))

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

    # ---------- 6b. 历史记录批量删除（run_ids 整删） ----------
    j = await api(FakeReq({"run_ids": ["v31-r-solo"]}))
    check("run_ids 整删 run 及其消息/报警",
          j.get("runs") == 1 and j.get("messages") == 1 and j.get("alerts") == 1
          and j.get("skipped_running") == 0
          and db.one("SELECT 1 FROM runs WHERE run_id='v31-r-solo'") is None
          and db.one("SELECT 1 FROM messages WHERE msg_id='v31-m3'") is None)
    j = await api(FakeReq({"run_ids": ["v31-r-live"]}))
    check("运行中 run 跳过并计数 skipped_running",
          j.get("skipped_running") == 1 and j.get("runs") == 0
          and db.one("SELECT 1 FROM runs WHERE run_id='v31-r-live'") is not None)

    # ---------- 7. 审计落库 ----------
    n = db.q("SELECT COUNT(*) c FROM audit_logs WHERE action='inbox_bulk_delete'")
    check("批量删除动作全部落审计（6 次成功调用）", n[0]["c"] == 6, str(dict(n[0])))

    # ---------- 8. 审计日志页：分页/筛选/勾选/单删/批删/全部删除 ----------
    for i in range(3):
        db.audit("testcat", "test_audit_del", f"t{i}", f"detail-{i}")
    db.audit("testcat2", "test_audit_keep", "keep", "detail-keep")
    db.conn.commit()

    h = html_of("/audit", days="0", cat="testcat")
    check("审计页渲染分页/勾选/删除工具条",
          "class='sel'" in h and "audBulkDelete()" in h
          and "全部勾选（跨页，按当前筛选）" in h and "共 3 条" in h
          and "audDelOne(" in h and "audDelAll()" in h)
    check("审计页跨页持久化与全选数据源",
          "auditBulkLogIds" in h and "/api/audit/ids" in h)
    h = html_of("/audit", days="0", cat="testcat", kw="detail-1")
    check("审计页 kw 模糊筛选（action/对象/详情）",
          "共 1 条" in h and "detail-1" in h and "detail-0" not in h)
    h = html_of("/audit", days="", page_n="", per="")
    check("审计页跳页空参容错", "审计日志" in h)

    j = routes["/api/audit/ids"].endpoint(days="0", cat="testcat")
    ids = j["log_ids"]
    check("audit ids 按分类筛选返回字符串 id",
          j["total"] == 3 and len(ids) == 3
          and all(isinstance(x, str) for x in ids), str(j))

    audit_api = routes["/api/audit/bulk_delete"].endpoint
    j = await audit_api(FakeReq({"log_ids": [int(ids[0])]}))
    check("审计单条删除", j.get("deleted") == 1 and db.one(
        "SELECT COUNT(*) c FROM audit_logs WHERE category='testcat'")["c"] == 2, str(j))
    j = await audit_api(FakeReq({"log_ids": ids[1:]}))
    check("审计批量删除（字符串 id 兼容）", j.get("deleted") == 2 and db.one(
        "SELECT COUNT(*) c FROM audit_logs WHERE category='testcat'")["c"] == 0, str(j))
    j = await audit_api(FakeReq({"all": True, "days": "0", "cat": "testcat2", "kw": ""}))
    check("全部删除按当前筛选整删", j.get("deleted") == 1 and db.one(
        "SELECT COUNT(*) c FROM audit_logs WHERE category='testcat2'")["c"] == 0, str(j))
    n = db.q("SELECT COUNT(*) c FROM audit_logs WHERE action='audit_bulk_delete'")
    check("审计删除动作留痕（删后写入新记录）", n[0]["c"] == 3, str(dict(n[0])))
    j = await audit_api(FakeReq({}))
    check("审计删除空参报错", bool(j.get("error")), str(j))

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
