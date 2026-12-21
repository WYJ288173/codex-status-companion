"""V29 回归（消息中枢三项体验修正，用户指令）：
① 私聊分类常驻 tabs——进入私聊分类后可一键回钉群分类（原先无 tabs 无法回退）；
② 钉群消息按消息主时间（预警时间→钉群消息时间→采集时间）开窗与倒序——
   dws 延迟回填的老消息（msg_time 两个月前、received_at 现在）不再占据近3天窗口；
③ 私聊仅处理真人消息——报警助手等机器人播报私聊不采集、不入任何中枢视图
   （默认名单 + dingtalk.private_bot_senders 扩展）。
运行：./.venv/bin/python tests/test_v29_hub_polish.py
"""
import asyncio
import inspect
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
    from localagent import configsync, inbox as ib
    from localagent.dingtalk import DwsDingTalk, private_bot_senders
    ws = os.path.join(REPO, "tmp", "v29_ws")
    if os.path.exists(ws):
        shutil.rmtree(ws)
    os.makedirs(os.path.join(ws, "config"), exist_ok=True)
    os.makedirs(os.path.join(ws, "reports"), exist_ok=True)
    for f in ("agent.yaml", "auth_list.yaml", "solutions.yaml",
              "skill_policy.yaml", "reply_policy.yaml"):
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
        {"name": "底座测试群", "mode": "alert", "id": "cidA1", "enabled": True},
    ])
    os.environ["LOCALAGENT_WORKSPACE"] = ws
    from localagent.main import bootstrap
    app = bootstrap()
    db = app.db
    cfg = app.cfg

    # ---------- 0. 名单：默认 + 扩展 ----------
    class PCfg:
        def __init__(self, d):
            self._d = d
            self.groups = []

        @property
        def dingtalk(self):
            return self._d

    check("默认机器人名单含报警助手", "报警助手" in private_bot_senders(PCfg({})))
    check("private_bot_senders 扩展合并去重",
          private_bot_senders(PCfg({"private_bot_senders": ["机器猪", "报警助手"]}))
          == ["报警助手", "机器猪"])

    # ---------- 1. 采集：机器人播报私聊不落地 ----------
    def bot_dws(pairs):
        async def _fd(argv):
            return {"result": {"conversationMessagesList": [
                {"openConversationId": f"cid-{s}", "singleChat": True, "messages": [
                    {"openMessageId": f"v29-priv-{s}", "sender": s,
                     "senderOpenDingTalkId": f"uid-{s}", "content": "问一下改签规则",
                     "createTime": "2026-12-21 10:00:00"}]}
                for s in pairs]}}
        return _fd

    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    CST = _tz(_td(hours=8))
    cap = []

    async def collector(m):
        cap.append(m)
        return True

    d1 = DwsDingTalk(PCfg({"private_collect": True}), db, collector)
    d1._dws = bot_dws(["报警助手", "张三"])
    _t = _dt.now(CST)
    await d1._poll_private(_t, _t)
    check("私聊采集跳过报警助手机器人（仅真人落地）",
          [m["sender"] for m in cap] == ["张三"], str([m["sender"] for m in cap]))
    cap2 = []
    d2 = DwsDingTalk(PCfg({"private_collect": True,
                           "private_bot_senders": ["机器猪"]}), db,
                     lambda m: asyncio.sleep(0, result=cap2.append(m) or True))
    d2._dws = bot_dws(["机器猪", "李四"])
    await d2._poll_private(_t, _t)
    check("扩展名单机器人同样拒采",
          [m["sender"] for m in cap2] == ["李四"], str([m["sender"] for m in cap2]))

    # ---------- 2. 造数据：真人私聊 + 报警群 + 回填老消息 ----------
    r1 = await app.pipeline.process({"msg_id": "v29-pv1", "group": "私聊:张三",
                                     "sender": "张三",
                                     "text": "帮我查一下订单9985903660002改签为什么失败",
                                     "at_me": True, "conv_type": "private",
                                     "conv_id": "cidP1", "reply_target": "user-z1"})
    check("真人私聊消息分析成功", r1.get("handled") is True and r1.get("run_id"), str(r1))
    r2 = await app.pipeline.process({"msg_id": "v29-al1", "group": "底座测试群",
                                     "sender": "机器人",
                                     "text": "改签底座告警：订单 9985903660001 验价失败",
                                     "at_me": False})
    check("报警消息分析成功", r2.get("handled") is True and r2.get("run_id"), str(r2))

    from localagent.db import now

    def seed(mid, group, text, rule, run_id=None, conv=None, msg_time=None,
             received=None, sender="同事A"):
        db.insert("messages", ignore=True, msg_id=mid, group_name=group,
                  sender=sender, received_at=received or now(),
                  matched_entry_id="e", matched_rule=rule, run_id=run_id,
                  source_text=text, conversation_type=conv, msg_time=msg_time)

    # 存量机器人私聊（采集过滤生效前的历史数据）：视图层也要排除
    seed("v29-bot1", "私聊:报警助手", "### 【BCP】改签审计播报 报警助手bot",
         "private_direct", conv="private", msg_time="2026-12-21 09:00:00",
         sender="报警助手")
    seed("v29-bot2", "私聊:报警助手", "### 【BCP】改签审计播报 二条",
         "private_direct", conv="private", msg_time="2026-12-21 08:00:00",
         sender="报警助手")
    # dws 延迟回填：msg_time 两个月前、received_at 现在（真实场景 stale_backfill）
    seed("v29-old1", "底座测试群", "### 老回填审计播报（2026-10）",
         "stale_backfill", msg_time="2026-10-25 20:31:15")
    # 排序验证：B 的 received_at 最新（回填），但消息时间早于 A → A 应排在 B 前
    seed("v29-newA", "底座测试群", "### 新消息A（消息时间较晚）", "kw:验价失败",
         msg_time=(_dt.now(CST) - _td(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
         received=(_dt.now(CST) - _td(minutes=30)).isoformat(timespec="seconds"))
    seed("v29-newB", "底座测试群", "### 新消息B（消息时间较早）", "kw:验价失败",
         msg_time=(_dt.now(CST) - _td(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
         received=_dt.now(CST).isoformat(timespec="seconds"))

    # ---------- 3. collect：主时间窗口 + 倒序 + 机器人排除 ----------
    items_all, total = ib.collect(db, cfg)
    ids = [it["msg"]["msg_id"] for it in items_all]
    check("回填老消息（消息时间两个月前）不入近3天窗口",
          "v29-old1" not in ids, str(ids))
    check("机器人私聊消息不进任何中枢视图",
          not any(it["msg"]["group_name"] == "私聊:报警助手" for it in items_all))
    check("真人私聊与钉群消息正常在列", "v29-pv1" in ids and "v29-al1" in ids)
    ia, ib_ = ids.index("v29-newA"), ids.index("v29-newB")
    check("按消息主时间倒序（消息时间晚的排前，采集时间序被纠正）",
          ia < ib_, f"A@{ia} B@{ib_} ids={ids}")
    effs = [it["eff"] for it in items_all if it["msg"]["msg_id"] in ("v29-newA", "v29-newB")]
    check("item 携带主时间 eff", len(effs) == 2 and effs[0] > effs[1], str(effs))
    # 预警时间优先：正文含「预警时间」的消息主时间取正文值
    seed("v29-at1", "底座测试群",
         "预警时间: 2026/12/21 09:50\n应用: change-flight-tp 验价失败",
         "kw:验价失败", msg_time="2026-12-20 23:00:00")
    row_at = db.one("SELECT * FROM messages WHERE msg_id='v29-at1'")
    check("eff_time_of 预警时间优先于 msg_time",
          ib.eff_time_of(row_at) == "2026-12-21 09:50:00", ib.eff_time_of(row_at))

    # ---------- 4. private_sessions：仅真人会话 ----------
    rows, total_s, pend, expd, concl = ib.private_sessions(db, cfg, days=0)
    sess = [r["sess"] for r in rows]
    check("私聊分类仅真人会话（报警助手会话排除）",
          "私聊:张三" in sess and "私聊:报警助手" not in sess, str(sess))
    check("私聊会话总数不含机器人", total_s == len(sess) == 1, str((total_s, sess)))

    # ---------- 5. 页面渲染：私聊分类常驻 tabs ----------
    from localagent import webapp
    w = webapp.build_app(app)
    routes = {getattr(rt, "path", ""): rt for rt in w.routes}

    def html_of(path, **kw):
        j = routes[path].endpoint(**kw)
        if inspect.isawaitable(j):
            j = asyncio.get_event_loop().run_until_complete(j)
        return j.body.decode()

    h = html_of("/inbox", source="private")
    check("私聊分类渲染分类 tabs（可回退钉群消息）",
          "/inbox?source=group" in h and "钉群消息" in h and "私聊消息" in h)
    check("私聊分类 tab 高亮私聊消息",
          h.find("私聊消息</a>") > h.find("/inbox?source=private") > -1)
    check("私聊分类说明含机器人不采集", "机器人播报不采集" in h)
    check("私聊分类无报警助手会话卡片", "报警助手" not in h)
    h = html_of("/inbox", source="group")
    check("钉群分类渲染分类 tabs", "/inbox?source=private" in h and "全部" in h)
    check("钉群分类回填老消息不渲染", "老回填审计播报" not in h)
    check("钉群分类渲染真人新消息（按主时间倒序在前）",
          h.find("新消息A") < h.find("新消息B"), "A 应排在 B 前")
    h = html_of("/inbox")
    check("全部视图渲染 tabs", "钉群消息" in h and "私聊消息" in h)
    check("全部视图机器人私聊不渲染", "报警助手bot" not in h)

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
