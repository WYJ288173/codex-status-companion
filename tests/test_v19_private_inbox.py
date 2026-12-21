"""V19 回归（PRD-V5 #5 批次二）：私聊与@我 收件箱、结论状态机、批量回复、
手动清理（30/90 天）、采集开关默认开与授权前不发送红线。
运行：./.venv/bin/python tests/test_v19_private_inbox.py
"""
import asyncio
import inspect
import json
import os
import shutil
import sys
from datetime import datetime, timedelta

os.environ["LOCALAGENT_MOCK"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CST = timezone = None


async def main():
    from localagent.dingtalk import CST
    ws = os.path.join(REPO, "tmp", "v19_ws")
    data_dir = os.path.join(ws, "data")
    if os.path.exists(data_dir):
        shutil.rmtree(data_dir)
    os.makedirs(os.path.join(ws, "config"), exist_ok=True)
    os.makedirs(os.path.join(ws, "reports"), exist_ok=True)
    for f in ("agent.yaml", "auth_list.yaml", "solutions.yaml", "reply_policy.yaml"):
        shutil.copy(os.path.join(REPO, "workspace", "config", f),
                    os.path.join(ws, "config", f))
    import yaml as _y
    ap = os.path.join(ws, "config", "agent.yaml")
    ad = _y.safe_load(open(ap)) or {}
    ad.setdefault("dingtalk", {})["listen_all"] = True
    ad["dingtalk"].pop("private_collect", None)  # 测代码默认值（Q3 默认开）
    ad.setdefault("notify", {})["aggregate_minutes"] = 0
    ad.setdefault("storage", {})["private_ignored_days"] = 30
    ad["storage"]["private_replied_days"] = 90
    _y.safe_dump(ad, open(ap, "w"), allow_unicode=True, sort_keys=False)
    from localagent import configsync
    configsync.save_groups(ws, [
        {"name": "改签底座质量监控", "mode": "alert", "process_mode": "all", "id": "",
         "enabled": True, "auto_reply_types": ["验价"]},
        {"name": "答疑群", "mode": "at_me", "id": "", "enabled": True},
    ])
    os.environ["LOCALAGENT_WORKSPACE"] = ws
    from localagent.main import bootstrap
    app = bootstrap()
    db = app.db

    def reply_sent_count():
        return db.one("SELECT COUNT(*) c FROM audit_logs "
                      "WHERE action IN ('reply_sent','reply_sent_private')")["c"]

    # ---------- 1. private_collect 默认开（Q3） ----------
    from localagent.dingtalk import DwsDingTalk

    class PollCfg:
        def __init__(self, d):
            self._d = d
            self._g = []

        @property
        def dingtalk(self):
            return self._d

        @property
        def groups(self):
            return self._g

    async def fake_dws(argv):
        return {}

    called = []
    d1 = DwsDingTalk(PollCfg({}), db, None)
    d1._dws = fake_dws

    async def fake_priv(s, e):
        called.append(1)
        return 0
    d1._poll_private = fake_priv
    await d1.poll_once("2026-12-20 10:00:00")
    check("private_collect 缺省时默认开启（Q3）", called == [1])
    d2 = DwsDingTalk(PollCfg({"private_collect": False}), db, None)
    d2._dws = fake_dws
    called2 = []
    d2._poll_private = fake_priv
    await d2.poll_once("2026-12-20 10:00:00")
    check("显式 false 时关闭采集", called2 == [])

    # ---------- 2. 私聊链路：授权前不发送（红线） ----------
    c0 = reply_sent_count()
    r1 = await app.pipeline.process(
        {"msg_id": "v19-p1", "group": "私聊:张三", "sender": "张三",
         "text": "帮我查一下订单9985903660001改签为什么失败", "at_me": True,
         "conv_type": "private", "conv_id": "cidP1", "reply_target": "user-zhang-123"})
    check("私聊工作咨询被分析", r1.get("handled") and r1.get("run_id"), str(r1))
    row1 = db.one("SELECT * FROM auth_exec WHERE run_id=? AND exec_result='pending_reply'",
                  r1["run_id"])
    check("私聊产生待回复草稿", row1 is not None)
    check("授权前不发送：分析后零投递", reply_sent_count() == c0, str(reply_sent_count()))

    r2 = await app.pipeline.process(
        {"msg_id": "v19-p2", "group": "私聊:李四", "sender": "李四",
         "text": "今天天气不错", "at_me": True, "conv_type": "private",
         "conv_id": "cidP2", "reply_target": "user-li-456"})
    check("闲聊私聊仅记录不分析", r2.get("reason") == "private_irrelevant", str(r2))

    r3 = await app.pipeline.process(
        {"msg_id": "v19-at1", "group": "答疑群", "sender": "同事甲",
         "text": "@我 分析订单9985903660002 改签失败原因", "at_me": True})
    check("@我消息被分析", r3.get("handled") and r3.get("run_id"), str(r3))
    check("@我授权前同样不发送", reply_sent_count() == c0, str(reply_sent_count()))

    # ---------- 3. 消息中枢·私聊分类（/private 旧链接 307 重定向） ----------
    from localagent import webapp
    w = webapp.build_app(app)
    routes = {getattr(r, "path", ""): r for r in w.routes}

    def html_of(path, **kw):
        j = routes[path].endpoint(**kw)
        if inspect.isawaitable(j):
            j = asyncio.get_event_loop().run_until_complete(j)
        return j.body.decode()
    red = routes["/private"].endpoint()
    check("/private 旧链接 307 重定向到私聊分类",
          getattr(red, "status_code", None) == 307
          and "/inbox?source=private" in (red.headers.get("location") or ""),
          str(getattr(red, "status_code", None)))
    h = html_of("/inbox", source="private")
    check("私聊分类页可访问", "消息中枢 · 私聊消息" in h, h[:120])
    check("采集开关显示默认开启", "采集开启" in h and "采集关闭" not in h, h[:300])
    check("私聊会话卡片聚合", "私聊:张三" not in h and "张三" in h, h[:300])
    check("V28 边界：@我群会话不进私聊分类", "同事甲" not in h and "答疑群" not in h, h[:400])
    check("会话卡片含待回复与未分析计数", "待回复 1" in h and "未分析 1" in h, h)
    check("闲聊会话只记录展示", "李四" in h)
    check("清理入口与保留期说明", "清理过期未采纳" in h and "30" in h and "90" in h)
    check("占用统计显示", "占用约" in h)
    check("统一分页接入", "共 " in h and "第 1/" in h)

    # ---------- 4. 会话详情页 ----------
    hv = html_of("/private/conv", sess="私聊:张三")
    check("详情页渲染消息流", "张三" in hv and "改签为什么失败" in hv)
    check("详情页状态徽标待回复", "待回复" in hv)
    check("详情页含草稿编辑与逐条回复", "ed_" in hv and "发送回复" in hv and "丢弃" in hv)
    check("详情页批量回复入口", "回复全部待回复（1）" in hv)
    check("详情页展示报告入口", "查看报告" in hv)
    hv2 = html_of("/private/conv", sess="私聊:李四")
    check("闲聊消息状态为未分析", "未分析（闲聊）" in hv2, hv2[:300])

    # ---------- 5. 状态机：expired 渲染期计算 ----------
    old_ts = (datetime.now(CST) - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S")
    db.insert("runs", run_id="run-exp", task_id="private-direct",
              trigger_type="dingtalk_private", source="私聊:王五", status="success",
              started_at=old_ts, finished_at=old_ts, report_path=None, error_msg=None,
              source_text="旧私聊问题")
    db.insert("messages", msg_id="v19-exp1", group_name="私聊:王五", sender="王五",
              received_at=old_ts, matched_entry_id="private-direct",
              matched_rule="private_direct", run_id="run-exp",
              source_text="订单9985903660003 退款没到账", conversation_type="private",
              conversation_id="cidW", reply_target="user-wang")
    db.insert("auth_exec", entry_id="dingtalk-write-reply", run_id="run-exp",
              action_type="message_write", matched=1, reject_reason="私聊默认不自动回复",
              exec_result="pending_reply", ts=old_ts,
              payload=json.dumps({"group": "私聊:王五", "markdown": "旧草稿",
                                  "summary": "旧结论", "anomalies": []}, ensure_ascii=False))
    hv3 = html_of("/private/conv", sess="私聊:王五")
    check("超期待回复渲染为已过期", "已过期</span>" in hv3, hv3[:300])
    h2 = html_of("/inbox", source="private")
    check("私聊分类卡片含已过期计数", "已过期 1" in h2, h2)

    # ---------- 6. reply_all 批量回复：不确定表述跳过 + 正常发送 ----------
    class FakeReq:
        def __init__(self, data):
            self._d = data

        async def json(self):
            return self._d
    # 给张三会话补一条含不确定表述的草稿：直接改 payload 注入标记词
    pl1 = json.loads(row1["payload"])
    pl1["markdown"] = "结论疑似历史积压，建议观察"
    db.exec("UPDATE auth_exec SET payload=? WHERE id=?",
            json.dumps(pl1, ensure_ascii=False), row1["id"])
    j = await routes["/api/private/reply_all"].endpoint(FakeReq({"sess": "私聊:张三"}))
    check("批量回复跳过不确定表述草稿", j.get("sent") == 0 and j.get("total") == 1
          and j.get("skipped") and "疑似" in j["skipped"][0]["reason"], str(j))
    check("跳过时零投递", reply_sent_count() == c0, str(reply_sent_count()))
    # 去掉不确定表述后批量发送成功
    pl1["markdown"] = "结论已核实：历史积压已恢复"
    db.exec("UPDATE auth_exec SET payload=? WHERE id=?",
            json.dumps(pl1, ensure_ascii=False), row1["id"])
    j = await routes["/api/private/reply_all"].endpoint(FakeReq({"sess": "私聊:张三"}))
    check("批量回复发送成功", j.get("sent") == 1 and j.get("total") == 1, str(j))
    check("批量发送走私聊通道并审计", reply_sent_count() == c0 + 1
          and db.one("SELECT 1 FROM audit_logs WHERE action='reply_all_sent'") is not None)
    check("发送后状态机置为已回复",
          db.one("SELECT exec_result FROM auth_exec WHERE id=?", row1["id"])["exec_result"]
          == "replied")
    hv4 = html_of("/private/conv", sess="私聊:张三")
    check("详情页状态更新为已回复", "已回复</span>" in hv4, hv4[:300])

    # ---------- 7. toggle 开关持久化 + 引导态 ----------
    j = routes["/api/settings/private_collect_toggle"].endpoint()
    check("toggle 关闭采集并写审计",
          j.get("private_collect") is False
          and db.one("SELECT 1 FROM audit_logs WHERE action='private_collect_off'") is not None,
          str(j))
    import yaml as _y2
    yv = _y2.safe_load(open(os.path.join(ws, "config", "agent.yaml")))["dingtalk"][
        "private_collect"]
    check("开关写入 agent.yaml 持久化", yv is False, str(yv))
    check("热生效：运行态 cfg 已切换", app.pipeline.cfg.dingtalk.get("private_collect") is False)
    h3 = html_of("/inbox", source="private")
    check("关闭态显示引导语", "采集关闭" in h3 and "开启私聊采集" in h3, h3[:400])
    check("关闭态历史会话仍可查看", "张三" in h3)
    j = routes["/api/settings/private_collect_toggle"].endpoint()
    check("toggle 重新开启", j.get("private_collect") is True, str(j))

    # ---------- 8. cleanup_analysis 豁免私聊数据 ----------
    from localagent import storage as st
    d4 = (datetime.now(CST) - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S")
    db.insert("runs", run_id="run-priv-old", task_id="private-direct",
              trigger_type="dingtalk_private", source="私聊:赵六", status="success",
              started_at=d4, finished_at=d4, report_path=None, error_msg=None,
              source_text="老私聊")
    db.insert("messages", msg_id="v19-priv-old", group_name="私聊:赵六", sender="赵六",
              received_at=d4, matched_entry_id="private-direct",
              matched_rule="private_direct", run_id="run-priv-old", source_text="老私聊内容",
              conversation_type="private", conversation_id="cidZ", reply_target="user-zhao")
    db.insert("auth_exec", entry_id="dingtalk-write-reply", run_id="run-priv-old",
              action_type="message_write", matched=1, reject_reason="x",
              exec_result="pending_reply", ts=d4, payload="{}")
    db.insert("messages", msg_id="v19-grp-old", group_name="改签底座质量监控", sender="s",
              received_at=d4, matched_entry_id="e", matched_rule="alert", run_id=None,
              source_text="x")
    st.cleanup_analysis(db, 3)
    check("3 天清扫豁免私聊消息",
          db.one("SELECT 1 FROM messages WHERE msg_id='v19-priv-old'") is not None)
    check("3 天清扫豁免私聊 run 与草稿",
          db.one("SELECT 1 FROM runs WHERE run_id='run-priv-old'") is not None
          and db.one("SELECT 1 FROM auth_exec WHERE run_id='run-priv-old'") is not None)
    check("3 天清扫照常清理群消息",
          db.one("SELECT 1 FROM messages WHERE msg_id='v19-grp-old'") is None)

    # ---------- 9. cleanup_private 边界（30/90 天，手动触发） ----------
    def old(days):
        return (datetime.now(CST) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    # 三类可删：ignored 超期 / expired(pending 超期) / replied 超 90 天
    for rid, res, days in (("run-ign", "rejected", 31), ("run-exp2", "pending_reply", 31),
                           ("run-rep-old", "replied", 91)):
        db.insert("runs", run_id=rid, task_id="private-direct",
                  trigger_type="dingtalk_private", source="私聊:钱七", status="success",
                  started_at=old(days), finished_at=old(days), report_path=None,
                  error_msg=None, source_text="x")
        db.insert("messages", msg_id=f"v19-{rid}", group_name="私聊:钱七", sender="钱七",
                  received_at=old(days), matched_entry_id="private-direct",
                  matched_rule="private_direct", run_id=rid, source_text="x",
                  conversation_type="private", conversation_id="cidQ",
                  reply_target="user-qian")
        db.insert("auth_exec", entry_id="dingtalk-write-reply", run_id=rid,
                  action_type="message_write", matched=1, reject_reason="x",
                  exec_result=res, ts=old(days), payload="{}")
    # 两类保留：replied 10 天 / pending 10 天
    for rid, res in (("run-rep-new", "replied"), ("run-pend-new", "pending_reply")):
        db.insert("runs", run_id=rid, task_id="private-direct",
                  trigger_type="dingtalk_private", source="私聊:孙八", status="success",
                  started_at=old(10), finished_at=old(10), report_path=None,
                  error_msg=None, source_text="x")
        db.insert("messages", msg_id=f"v19-{rid}", group_name="私聊:孙八", sender="孙八",
                  received_at=old(10), matched_entry_id="private-direct",
                  matched_rule="private_direct", run_id=rid, source_text="x",
                  conversation_type="private", conversation_id="cidS",
                  reply_target="user-sun")
        db.insert("auth_exec", entry_id="dingtalk-write-reply", run_id=rid,
                  action_type="message_write", matched=1, reject_reason="x",
                  exec_result=res, ts=old(10), payload="{}")
    # 闲聊：超期可删 / 未超期保留
    db.insert("messages", msg_id="v19-irr-old", group_name="私聊:李四", sender="李四",
              received_at=old(31), matched_entry_id="private-direct",
              matched_rule="private_irrelevant", run_id=None, source_text="老闲聊",
              conversation_type="private", conversation_id="cidL", reply_target="")
    db.insert("messages", msg_id="v19-irr-new", group_name="私聊:李四", sender="李四",
              received_at=old(5), matched_entry_id="private-direct",
              matched_rule="private_irrelevant", run_id=None, source_text="新闲聊",
              conversation_type="private", conversation_id="cidL", reply_target="")
    pv = st.private_cleanup_preview(db, 30, 90)
    # 4 = 本节三类(ign/exp2/rep-old) + 第5节王五超期草稿 run-exp（同为 pending 超期）
    check("预览计数正确（不删除）",
          pv["stale_runs"] == 4 and pv["irrelevant_messages"] == 1, str(pv))
    out = st.cleanup_private(db, 30, 90)
    check("清理删除三类过期数据", out["runs"] == 4 and out["messages"] == 4
          and out["irrelevant_messages"] == 1, str(out))
    check("王五超期草稿一并清理",
          db.one("SELECT 1 FROM runs WHERE run_id='run-exp'") is None)
    check("已回复 90 天内数据保留",
          db.one("SELECT 1 FROM runs WHERE run_id='run-rep-new'") is not None)
    check("待处理草稿不被误删",
          db.one("SELECT 1 FROM runs WHERE run_id='run-pend-new'") is not None
          and db.one("SELECT 1 FROM auth_exec WHERE run_id='run-pend-new'") is not None)
    check("窗口内闲聊保留、超期闲聊删除",
          db.one("SELECT 1 FROM messages WHERE msg_id='v19-irr-new'") is not None
          and db.one("SELECT 1 FROM messages WHERE msg_id='v19-irr-old'") is None)
    check("清理写入审计",
          db.one("SELECT 1 FROM audit_logs WHERE action='cleanup_private'") is not None)

    # 页面 API 预览/清理（走 webapp 端点）
    j = routes["/api/private/cleanup_preview"].endpoint()
    check("清理预览 API 可用", "stale_runs" in j and j["ignored_days"] == 30, str(j))
    j = routes["/api/private/cleanup"].endpoint()
    check("清理 API 返回删除计数并含闲聊合并", "messages" in j and "irrelevant_messages"
          not in j, str(j))

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
