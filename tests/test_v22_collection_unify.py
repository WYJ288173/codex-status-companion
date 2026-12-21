"""V22 回归（统一消息中枢 Phase 1 批次一）：D1 采集归一。
覆盖：collect_of 统一判定矩阵（groups.yaml 为采集唯一事实源）、poll_once
list-mentions 按群采集过滤（未配置/停用群拒因 not_configured）、群 list 仅对
alert/both 拉取、pipeline @我 拒因细分（not_configured vs unauthorized）、
at_me 群 @我直连现状保持、私聊联系人过滤（whitelist/blocklist）、
/groups 页模式语义化展示与私聊采集状态行。
运行：./.venv/bin/python tests/test_v22_collection_unify.py
"""
import asyncio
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


async def main():
    from localagent import configsync
    from localagent.dingtalk import DwsDingTalk, collect_of
    ws = os.path.join(REPO, "tmp", "v22_ws")
    if os.path.exists(ws):
        shutil.rmtree(ws)
    os.makedirs(os.path.join(ws, "config"), exist_ok=True)
    os.makedirs(os.path.join(ws, "reports"), exist_ok=True)
    for f in ("agent.yaml", "auth_list.yaml", "solutions.yaml", "reply_policy.yaml"):
        shutil.copy(os.path.join(REPO, "workspace", "config", f),
                    os.path.join(ws, "config", f))
    import yaml as _y
    ap = os.path.join(ws, "config", "agent.yaml")
    ad = _y.safe_load(open(ap)) or {}
    ad.setdefault("dingtalk", {})["listen_all"] = True
    ad.setdefault("notify", {})["aggregate_minutes"] = 0
    _y.safe_dump(ad, open(ap, "w"), allow_unicode=True, sort_keys=False)
    configsync.save_groups(ws, [
        {"name": "答疑群", "mode": "at_me", "id": "", "enabled": True,
         "collect_desc": "值班答疑"},
        {"name": "底座测试群", "mode": "alert", "id": "cidAlert1", "enabled": True},
        {"name": "审计测试群", "mode": "both", "id": "cidBoth1", "enabled": True},
        {"name": "停用群", "mode": "at_me", "id": "cidOff1", "enabled": False},
    ])
    os.environ["LOCALAGENT_WORKSPACE"] = ws
    from localagent.main import bootstrap
    app = bootstrap()
    db = app.db

    # ---------- 0. collect_of 统一判定矩阵 ----------
    GS = [{"name": "g-alert", "mode": "alert", "enabled": True},
          {"name": "g-atme", "mode": "at_me", "enabled": True},
          {"name": "g-both", "mode": "both", "enabled": True},
          {"name": "g-off", "mode": "at_me", "enabled": False},
          {"name": "g-bad", "mode": "weird", "enabled": True}]
    check("alert 群判定 alert", collect_of(GS, "g-alert") == "alert")
    check("at_me 群判定 at_me", collect_of(GS, "g-atme") == "at_me")
    check("both 群判定 both", collect_of(GS, "g-both") == "both")
    check("停用群判定 off", collect_of(GS, "g-off") == "off")
    check("非法 mode 判定 off", collect_of(GS, "g-bad") == "off")
    check("未配置群判定 off", collect_of(GS, "g-none") == "off")
    check("空配置判定 off", collect_of(None, "x") == "off")

    # ---------- 1. poll_once 采集过滤（list-mentions 按群判定） ----------
    captured = []

    async def on_message(msg):
        captured.append(msg)
        return True

    list_calls = []

    async def fake_dws(argv):
        if argv[2] == "list-mentions":
            def msg(mid, text):
                return {"openMessageId": mid, "sender": "同事A",
                        "content": text, "createTime": "2026-12-21 10:00:00"}
            return {"result": {"conversationMessagesList": [
                {"title": "答疑群", "messages": [msg("v22-m1", "@我 请分析订单 1")]},
                {"title": "底座测试群", "messages": [msg("v22-m2", "@我 改签验价失败")]},
                {"title": "未配置群", "messages": [msg("v22-m3", "@我 帮忙看下")]},
                {"title": "停用群", "messages": [msg("v22-m4", "@我 帮忙看下")]}]}}
        if argv[2] == "list":
            list_calls.append(argv[argv.index("--group") + 1])
            return {}
        return {}

    d = DwsDingTalk(app.cfg, db, on_message)
    d._dws = fake_dws
    d._poll_private = lambda s, e: asyncio.sleep(0, result=0)
    hits = await d.poll_once("2026-12-21 09:30:00")
    check("配置群 @我 落地（at_me/alert 均派发，现状保持）",
          [m["group"] for m in captured] == ["答疑群", "底座测试群"],
          str([m["group"] for m in captured]))
    check("未配置/停用群 @我 不落地", hits == 2 and
          not any(m["group"] in ("未配置群", "停用群") for m in captured))
    check("未配置/停用拒因 not_configured（聚合计数）", db.one(
        "SELECT COUNT(*) c FROM audit_logs WHERE action='msg_dropped_not_configured' "
        "AND target IN ('未配置群','停用群')")["c"] == 2)
    check("群全量 list 仅对 alert/both 拉取（采集范围同 groups.yaml）",
          sorted(list_calls) == ["cidAlert1", "cidBoth1"], str(list_calls))
    check("落地消息带 at_me 标记", all(m["at_me"] for m in captured))

    # ---------- 2. pipeline @我 拒因细分 ----------
    r = await app.pipeline.process({"msg_id": "v22-p1", "group": "底座测试群",
                                    "sender": "同事A", "text": "帮我看看这个",
                                    "at_me": True})
    check("alert 群 @我 未命中报警规则 → not_configured",
          r.get("reason") == "not_configured", str(r))
    check("拒因审计落 not_configured", db.one(
        "SELECT 1 FROM audit_logs WHERE action='msg_dropped_not_configured' "
        "AND target='底座测试群'") is not None)
    r = await app.pipeline.process({"msg_id": "v22-p2", "group": "答疑群",
                                    "sender": "同事A", "text": "随便聊聊",
                                    "at_me": True})
    check("at_me 群无关键词 → unrecognized（现状）",
          r.get("reason") == "at_me_unrecognized", str(r))
    at_me_entry = next(e for e in app.cfg.auth_entries
                       if e.get("id") == "dingtalk-read-audit-at-me")
    at_me_entry["enabled"] = False
    r = await app.pipeline.process({"msg_id": "v22-p3", "group": "答疑群",
                                    "sender": "同事A", "text": "随便聊聊",
                                    "at_me": True})
    at_me_entry["enabled"] = True
    check("配置 at_me 但读授权收紧 → unauthorized（区别于未配置）",
          r.get("reason") == "no_read_entry", str(r))
    check("授权收紧拒因仍报 unauthorized", db.one(
        "SELECT 1 FROM audit_logs WHERE action='msg_dropped_unauthorized' "
        "AND target='答疑群'") is not None)

    # ---------- 3. at_me 群 @我直连现状保持 ----------
    r = await app.pipeline.process({"msg_id": "v22-p4", "group": "答疑群",
                                    "sender": "同事A",
                                    "text": "请分析下订单 826126067190 的改签状态",
                                    "at_me": True})
    check("at_me 群带关键词消息走分析（现状保持）",
          r.get("handled") is True and r.get("run_id"), str(r))
    row = db.one("SELECT run_id FROM messages WHERE msg_id='v22-p4'")
    check("@我直连消息 run 回写", row and row["run_id"] == r["run_id"])

    # ---------- 4. 私聊联系人过滤（whitelist/blocklist） ----------
    class PCfg:
        def __init__(self, d):
            self._d = d
            self.groups = []

        @property
        def dingtalk(self):
            return self._d

    def priv_dws(conv_sender_pairs):
        async def _fd(argv):
            return {"result": {"conversationMessagesList": [
                {"openConversationId": f"cid-{s}", "singleChat": True, "messages": [
                    {"openMessageId": f"v22-priv-{s}", "sender": s,
                     "senderOpenDingTalkId": f"uid-{s}", "content": "问一下改签规则",
                     "createTime": "2026-12-21 10:00:00"}]}
                for s in conv_sender_pairs]}}
        return _fd

    cap2 = []

    def collector(bucket):
        async def on_msg(m):
            bucket.append(m)
            return True
        return on_msg

    d1 = DwsDingTalk(PCfg({"private_collect": True,
                           "private_whitelist": ["张三"]}), db, collector(cap2))
    d1._dws = priv_dws(["张三", "李四"])
    from datetime import datetime as _dt
    _t = _dt.now()
    await d1._poll_private(_t, _t)
    check("whitelist 仅采白名单联系人", [m["sender"] for m in cap2] == ["张三"])
    cap3 = []
    d2 = DwsDingTalk(PCfg({"private_collect": True,
                           "private_blocklist": ["李四"]}), db, collector(cap3))
    d2._dws = priv_dws(["张三", "李四"])
    await d2._poll_private(_t, _t)
    check("blocklist 精确排除联系人",
          [m["sender"] for m in cap3] == ["张三"] and len(cap3) == 1,
          str([m["sender"] for m in cap3]))

    # ---------- 4b. 私聊采集只认一对一单聊（list-all 群聊会话丢弃） ----------
    def mixed_dws():
        async def _fd(argv):
            return {"result": {"conversationMessagesList": [
                {"openConversationId": "cid-grp", "singleChat": False,
                 "title": "出海订单监控群", "messages": [
                     {"openMessageId": "v22-grp-1", "sender": "机器猪",
                      "senderOpenDingTalkId": "uid-robot", "content": "订单信息 A+ 香港",
                      "createTime": "2026-12-21 10:00:00"}]},
                {"openConversationId": "cid-own", "singleChat": True, "messages": [
                    {"openMessageId": "v22-own-1", "sender": "王五",
                     "senderOpenDingTalkId": "uid-w5", "content": "问一下改签规则",
                     "createTime": "2026-12-21 10:00:00"}]},
                {"openConversationId": "cid-nofield", "title": "缺字段会话", "messages": [
                    {"openMessageId": "v22-nof-1", "sender": "赵六",
                     "senderOpenDingTalkId": "uid-z6", "content": "问一下退票规则",
                     "createTime": "2026-12-21 10:00:00"}]}]}}
        return _fd

    cap4 = []
    d3 = DwsDingTalk(PCfg({"private_collect": True}), db, collector(cap4))
    d3._dws = mixed_dws()
    await d3._poll_private(_t, _t)
    check("群聊会话（singleChat=False）不落地", [m["sender"] for m in cap4] == ["王五"],
          str([m["sender"] for m in cap4]))
    check("群聊丢弃拒因 not_configured（含标题与条数）", db.one(
        "SELECT 1 FROM audit_logs WHERE action='msg_dropped_not_configured' "
        "AND target='出海订单监控群' AND detail LIKE '%list-all 群聊会话未配置%'") is not None)
    check("singleChat 缺字段按群聊严格丢弃", "赵六" not in [m["sender"] for m in cap4]
          and db.one("SELECT 1 FROM audit_logs WHERE action='msg_dropped_not_configured' "
                     "AND target='缺字段会话'") is not None)
    check("一对一单聊正常采集", len(cap4) == 1 and cap4[0]["conv_type"] == "private"
          and cap4[0]["group"] == "私聊:王五")

    # ---------- 5. /groups 页语义化展示 ----------
    import inspect
    from localagent import webapp
    w = webapp.build_app(app)
    routes = {}
    for rt in w.routes:
        routes[getattr(rt, "path", "")] = rt
    j = routes["/groups"].endpoint()
    if inspect.isawaitable(j):
        j = asyncio.get_event_loop().run_until_complete(j)
    h = j.body.decode()
    check("模式语义化说明渲染", "报警全量采集" in h and "仅采集@我消息" in h
          and "报警全量 + @我 都采集" in h)
    check("collect_desc 展示", "值班答疑" in h)
    check("停用群标注实际不采集", "实际不采集" in h)
    check("私聊采集状态行", "私聊采集：开启（默认）" in h
          and "/inbox?source=private" in h)
    check("添加群提示含 at_me 语义", "at_me=@我专项" in h)

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
