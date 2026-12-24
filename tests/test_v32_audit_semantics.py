"""V32 回归（审计口径收紧：审计日志只记改变状态/影响决策/开发者取证需要的事件）：
① 管道流水打点（msg_matched/alert_batched/各类拒因/自回复守卫/迟到/重复）不再写
   audit_logs，事实由 messages.matched_rule 与 runs 行承载；
② 采集故障改状态转换式审计：poll_failed 仅进入失败写 1 条、恢复写 poll_recovered
   （含中断时长）；3 次重试逐条审计与 poll_down_alert 逐次审计移除，断采 toast 保留；
③ 私聊采集失败按「连续失败只记首条」；④ modal_reopen 弹窗节拍审计移除（首次弹起保留）。
运行：./.venv/bin/python tests/test_v32_audit_semantics.py
"""
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from localagent.db import DB, AUDIT_ACTIONS
from localagent.notify import Notifier
from localagent.pipeline import Pipeline

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_PIPE = open(os.path.join(REPO, "localagent", "pipeline.py"), encoding="utf-8").read()
SRC_DT = open(os.path.join(REPO, "localagent", "dingtalk.py"), encoding="utf-8").read()
SRC_NF = open(os.path.join(REPO, "localagent", "notify.py"), encoding="utf-8").read()


def main():
    # ---------- 1. 源码口径：流水类动作不再打审计 ----------
    chaff = ["msg_matched", "alert_batched", "msg_dropped_unauthorized",
             "msg_dropped_not_configured", "msg_skipped_stale", "stale_delivery_skipped",
             "self_reply_skipped", "broadcast_skipped_other_owner", "duplicate_alert_skipped",
             "alert_batch_analyzed", "at_me_unrecognized"]
    bad = [a for a in chaff if f'audit("dingtalk", "{a}"' in SRC_PIPE]
    check("pipeline 流水类打点全部摘除", not bad, str(bad))
    check("paused 跳过不再逐条打审计（开关本身有审计）",
          'audit("task", "msg_skipped_paused"' not in SRC_PIPE)
    check("采集分发拒因不再打审计", '"msg_dropped_not_configured"' not in SRC_DT)

    # ---------- 2. 轮询故障：状态转换式审计 ----------
    check("poll_failed 只剩状态转换一处写入", SRC_DT.count('"poll_failed"') == 1)
    check("恢复事件 poll_recovered 存在且带中断时长",
          '"poll_recovered"' in SRC_DT and "分钟后恢复" in SRC_DT)
    check("poll_down_alert 逐次审计移除", '"poll_down_alert"' not in SRC_DT)
    check("断采 toast 提醒保留", "采集中断已" in SRC_DT)
    check("失败快速重试与鉴权看护保留",
          "for attempt in range(3)" in SRC_DT and "on_poll_error" in SRC_DT)
    check("私聊采集失败连续失败只记首条",
          "_priv_err_on" in SRC_DT and SRC_DT.count('"private_poll_failed"') == 1)

    # ---------- 3. 弹窗节拍不打审计 ----------
    check("modal_reopen 节拍审计移除", '"modal_reopen"' not in SRC_NF)
    check("modal_raised 节拍审计也移除（V33 白名单收紧）",
          '"modal_raised"' not in SRC_NF or "modal_raised" not in AUDIT_ACTIONS)

    # ---------- 4. 运行时：拒因/守卫路径行为不变且零流水审计 ----------
    ws = tempfile.mkdtemp()
    db = DB(os.path.join(ws, "t.sqlite"))
    read_entry = {"id": "read-g1", "app": "dingtalk", "scope": "read", "enabled": True,
                  "feature": "读取群消息", "constraints": {"groups": ["g1"]},
                  "alertRules": [{"type": "keyword", "keywords": ["生单", "报警"]}]}

    class V32Cfg:
        workspace = ws
        agent = {}
        notify = {}
        dingtalk = {"listen_all": True}
        auth_entries = [read_entry]
        groups = []
        solutions = []
        mock = True

    class FakeDing:
        def __init__(self):
            self.calls = []

        def reply(self, g, t):
            self.calls.append((g, t))
            return True

    cfg = V32Cfg()
    p = Pipeline(cfg, db, Notifier(cfg, db), FakeDing())
    audit0 = db.one("SELECT COUNT(*) c FROM audit_logs")["c"]
    now = datetime.now().astimezone()

    def alert_text(ts):
        return (f"{ts.strftime('%Y/%m/%d %H:%M')}\n华扬\nchange-flight-tp\n"
                f"改签底座-offer生单指标\n国内-offer生单成功率\n"
                f"共有1条数据触发[critical]报警，摘要：\n"
                f"* [国内,C-1-1009,选择乘机人已值机不可改,b2c] 成功率\n")

    r = asyncio.run(p.process({"msg_id": "v32-sr", "group": "g1", "sender": "LocalAgent",
                               "text": "**LocalAgent 分析结论（仅供参考）**\n已值机拦截",
                               "at_me": False}))
    check("自回复守卫仍拦截", r.get("reason") == "self_reply", str(r))
    check("自回复消息不落地",
          db.one("SELECT 1 FROM messages WHERE msg_id='v32-sr'") is None)

    r = asyncio.run(p.process({"msg_id": "v32-stale", "group": "g1", "sender": "sunfire",
                               "text": alert_text(now - timedelta(minutes=90)),
                               "at_me": False}))
    check("迟到投递仍只记录不分析", r.get("reason") == "stale_delivery", str(r))
    m = db.one("SELECT matched_rule, run_id FROM messages WHERE msg_id='v32-stale'")
    check("迟到消息行 matched_rule 注记（事实在消息行）",
          m["matched_rule"] == "stale_delivery" and m["run_id"] is None, str(dict(m)))

    # 家族级去重按 run 状态判「已有分析」：种子补 success run 行（V39 后消息
    # 悬空 run_id 不再参与去重，与 oid 级口径一致）
    db.insert("runs", run_id="run-v32-dup", task_id="read-g1", trigger_type="dingtalk_alert",
              source="g1", status="success", engine=None, engine_version=None,
              started_at=now.isoformat(timespec="seconds"), finished_at=None,
              report_path=None, error_msg=None, source_text=None)
    db.insert("messages", ignore=True, msg_id="v32-dup0", group_name="g1", sender="sunfire",
              received_at=now.isoformat(timespec="seconds"),
              matched_entry_id="read-g1", matched_rule="kw", run_id="run-v32-dup",
              source_text=alert_text(now - timedelta(minutes=1)))
    r = asyncio.run(p.process({"msg_id": "v32-dup", "group": "g1", "sender": "sunfire",
                               "text": alert_text(now - timedelta(minutes=1)),
                               "at_me": False}))
    check("重复报警仍拦截", r.get("reason") == "duplicate_alert", str(r))
    m = db.one("SELECT matched_rule, run_id FROM messages WHERE msg_id='v32-dup'")
    check("重复消息行 matched_rule 注记", m["matched_rule"] == "duplicate_alert"
          and m["run_id"] is None, str(dict(m)))

    r = asyncio.run(p.process({"msg_id": "v32-nomatch", "group": "gX", "sender": "a",
                               "text": "无关消息", "at_me": False}))
    check("非授权群非@消息仍丢弃", r.get("reason") == "no_match", str(r))
    r = asyncio.run(p.process({"msg_id": "v32-nc", "group": "gX", "sender": "a",
                               "text": "@我 看下订单", "at_me": True}))
    check("未配置群 @我 仍拒因 not_configured", r.get("reason") == "not_configured", str(r))

    check("以上路径全程零流水审计写入",
          db.one("SELECT COUNT(*) c FROM audit_logs")["c"] == audit0,
          str(db.q("SELECT action, target FROM audit_logs")))

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
