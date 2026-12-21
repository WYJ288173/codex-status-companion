"""V33 回归（审计契约白名单：audit_logs 只落五类高价值事件）：
① db.audit 入口统一把关——白名单外动作一律不落库（契约固化在 db.AUDIT_ACTIONS）；
② 五类代表动作在白名单内：数据变更 / 对外发声 / 安全授权决策 / 关键故障恢复 / 生命周期；
③ 流水与遥测类动作被拒：环境快照、待确认队列状态、例行心跳、弹窗节拍、消费体启动等；
④ 超期清理零删除不写心跳审计，实际删除才留痕。
运行：./.venv/bin/python tests/test_v33_audit_contract.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from localagent.db import DB, AUDIT_ACTIONS
from localagent import storage

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    check("审计契约为非空 frozenset", isinstance(AUDIT_ACTIONS, frozenset)
          and len(AUDIT_ACTIONS) > 50, str(len(AUDIT_ACTIONS)))

    ws = tempfile.mkdtemp()
    db = DB(os.path.join(ws, "t.sqlite"))

    for a in ("msg_matched", "modal_reopen", "auth_checked", "reply_pending",
              "write_suggested", "write_pending_confirm", "plan_step_pending_confirm",
              "versions_detected", "engines_probed", "raw_output", "analyze_done",
              "toast", "modal_raised", "stream_consumer_started", "correlation_detected",
              "pet_already_running", "pet_skipped", "menubar_skipped", "cleanup_analysis",
              "startup_cleanup_analysis", "task_success", "task_failed",
              "private_irrelevant", "private_matched"):
        db.audit("x", a, "t")
    n = db.one("SELECT COUNT(*) c FROM audit_logs")["c"]
    check("白名单外动作一律不落库", n == 0, str(n))

    for a in ("reply_sent", "inbox_bulk_delete", "write_executed_confirmed",
              "poll_recovered", "agent_started", "dws_login_triggered",
              "alerts_ignored_all", "engine_failed", "task_denied",
              "solution_gate_toggled", "feedback", "audit_bulk_delete"):
        db.audit("x", a, "t", "d")
    n = db.one("SELECT COUNT(*) c FROM audit_logs")["c"]
    check("五类代表动作正常落库", n == 12, str(n))

    # ---------- 清理留痕：零删除不写、实际删除才写 ----------
    ws2 = tempfile.mkdtemp()
    db2 = DB(os.path.join(ws2, "t.sqlite"))
    os.makedirs(os.path.join(ws2, "reports"), exist_ok=True)
    os.makedirs(os.path.join(ws2, "evidence"), exist_ok=True)

    class Cfg:
        agent = {}

    storage.cleanup_expired(db2, ws2, Cfg())
    check("零删除的例行清理不写审计",
          db2.one("SELECT COUNT(*) c FROM audit_logs")["c"] == 0)
    db2.audit("task", "agent_started", "", "old")
    db2.exec("UPDATE audit_logs SET ts='2026-01-01T00:00:00+08:00'")
    storage.cleanup_expired(db2, ws2, Cfg())
    rows = db2.q("SELECT * FROM audit_logs")
    check("实际删除才写 cleanup_expired 留痕",
          len(rows) == 1 and rows[0]["action"] == "cleanup_expired"
          and "audit_rows" in (rows[0]["detail"] or ""), str([dict(r) for r in rows]))

    src_db = open(os.path.join(REPO, "localagent", "db.py"), encoding="utf-8").read()
    check("契约固化在 db.py 且 audit() 入口把关",
          "AUDIT_ACTIONS" in src_db and "if action not in AUDIT_ACTIONS" in src_db)
    check("契约文档写明五类判据", "数据变更" in src_db and "对外发声" in src_db
          and "安全授权决策" in src_db and "关键故障与恢复" in src_db and "生命周期" in src_db)

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
