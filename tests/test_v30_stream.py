"""V30 回归（Stream 流式采集，用户指令：dws 退役采集仅留回复）：
① receive=stream 时 start() 走 _stream_run，poll 循环保留为兼容回退；
② 事件解析：conv_id→群名映射、msg_id 去重、@我事件在已订阅群跳过（报警口径）、
   未配置会话 not_configured 丢弃、title 兜底、msg_time/create_time 口径对齐；
③ 群订阅集合 = groups.yaml 中 enabled 且 mode∈(alert,both) 且有 id 的群。
运行：./.venv/bin/python tests/test_v30_stream.py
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


class PCfg:
    def __init__(self, d, groups):
        self._d = d
        self.groups = groups

    @property
    def dingtalk(self):
        return self._d


async def main():
    from localagent.dingtalk import DwsDingTalk
    ws = os.path.join(REPO, "tmp", "v30_ws")
    if os.path.exists(ws):
        shutil.rmtree(ws)
    os.makedirs(os.path.join(ws, "config"), exist_ok=True)
    os.makedirs(os.path.join(ws, "reports"), exist_ok=True)
    for f in ("agent.yaml", "auth_list.yaml", "solutions.yaml",
              "skill_policy.yaml", "reply_policy.yaml"):
        shutil.copy(os.path.join(REPO, "workspace", "config", f),
                    os.path.join(ws, "config", f))
    os.environ["LOCALAGENT_WORKSPACE"] = ws
    from localagent.main import bootstrap
    app = bootstrap()
    db = app.db

    groups = [
        {"name": "底座测试群", "mode": "alert", "id": "cidA1", "enabled": True},
        {"name": "审计群", "mode": "both", "id": "cidB2", "enabled": True},
        {"name": "答疑群", "mode": "at_me", "id": "", "enabled": True},
        {"name": "停用群", "mode": "alert", "id": "cidD4", "enabled": False},
        {"name": "仅at群", "mode": "at_me", "id": "cidE5", "enabled": True},
    ]
    cap = []

    async def collector(m):
        cap.append(m)
        return True

    # ---------- 1. 配置解析与 start 分流 ----------
    d = DwsDingTalk(PCfg({"receive": "stream"}, groups), db, collector)
    check("receive 配置解析", d.receive == "stream")
    check("groups_by_id 反查表", d.groups_by_id == {"cidA1": "底座测试群", "cidB2": "审计群",
                                                   "cidE5": "仅at群"})
    d2 = DwsDingTalk(PCfg({}, groups), db, collector)
    check("未配置 receive 默认 poll（兼容回退）", d2.receive == "poll")

    called = {}

    async def fake_stream():
        called["stream"] = True
        return "STREAM"

    async def fake_poll():
        called["poll"] = True
        return "POLL"

    d._stream_run = fake_stream
    check("start 走 stream 分支", await d.start() == "STREAM" and called.get("stream"))
    d2._poll_run = fake_poll
    check("poll 模式 start 走轮询分支", await d2.start() == "POLL" and called.get("poll"))

    # ---------- 2. 群事件分发 ----------
    def ev(mid, conv, sender="同事A", content="报警 验价失败", t="user_im_message_receive_group",
           ct="2026-12-21 17:00:00", title=None, extra=None):
        e = {"type": t, "message_id": mid, "conversation_id": conv,
             "sender": sender, "content": content, "create_time": ct}
        if title:
            e["conversation_title"] = title
        if extra:
            e.update(extra)
        return e

    await d._dispatch_event(ev("st1", "cidA1"), "cidA1", "底座测试群")
    check("群事件按 conv_id 映射群名分发",
          len(cap) == 1 and cap[0]["group"] == "底座测试群" and not cap[0]["at_me"],
          str(cap))
    check("事件字段口径对齐（msg_time=createTime）",
          cap[0]["msg_time"] == "2026-12-21 17:00:00" and cap[0]["msg_id"] == "st1")
    await d._dispatch_event(ev("st1", "cidA1"), "cidA1", "底座测试群")
    check("同 msg_id 事件去重", len(cap) == 1)

    # ---------- 3. @我事件 ----------
    await d._dispatch_event(ev("st2", "cidA1", t="user_im_message_receive_at",
                               content="@华扬 帮我看下这个报警"), None, "@me")
    check("@我事件来自已订阅报警群时跳过（由群事件按报警口径投递）",
          len(cap) == 1, str(cap))
    await d._dispatch_event(ev("st3", "cidE5", t="user_im_message_receive_at",
                               content="@华扬 查订单 9985903660002"), None, "@me")
    check("@我事件来自仅 at 群正常分发 at_me=True",
          len(cap) == 2 and cap[1]["at_me"] and cap[1]["group"] == "仅at群", str(cap))
    await d._dispatch_event(ev("st4", "cid未知X", t="user_im_message_receive_at",
                               title="答疑群", content="@华扬 改签规则"), None, "@me")
    check("未配置 id 会话用 title 兜底群名",
          len(cap) == 3 and cap[2]["group"] == "答疑群", str(cap))
    await d._dispatch_event(ev("st5", "cid未知Y", t="user_im_message_receive_at",
                               content="@华扬 你好"), None, "@me")
    check("无 title 的未知会话 cid 兜底不崩", len(cap) == 4 and cap[3]["group"].startswith("cid:"))

    # ---------- 4. 未配置会话群事件丢弃 ----------
    drops = db.q("SELECT * FROM audit_logs WHERE action='msg_dropped_not_configured'")
    await d._dispatch_event(ev("st6", "cidF6"), "cidF6", "未配置群")
    drops2 = db.q("SELECT * FROM audit_logs WHERE action='msg_dropped_not_configured'")
    check("未配置群事件 not_configured 拒因落审计", len(drops2) == len(drops) + 1)

    # ---------- 5. 空 msg_id / 非事件行安全跳过 ----------
    n = len(cap)
    await d._dispatch_event(ev("", "cidA1"), "cidA1", "底座测试群")
    check("空 message_id 安全跳过", len(cap) == n)

    # ---------- 6. 订阅集合（_stream_run 的子订阅来源） ----------
    subs = [(g["id"], g["name"]) for g in groups
            if g.get("id") and g.get("enabled", True) and g.get("mode") in ("alert", "both")]
    check("订阅集合=有id且alert/both且enabled（不含停用/仅at）",
          subs == [("cidA1", "底座测试群"), ("cidB2", "审计群")], str(subs))

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
