import json
import os
import shutil
import zipfile
from datetime import datetime, timedelta

from .db import now
from .dingtalk import CST

DIRS = ["reports", "evidence", "archive", "logs", "data", "config", "assets"]


def private_run_ids(db):
    return [r["run_id"] for r in db.q("SELECT run_id FROM runs "
                                      "WHERE trigger_type='dingtalk_private'")]


def _scan_dir(root):
    total = 0
    for base, _, files in os.walk(root):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(base, f))
            except OSError:
                pass
    return total


def scan(workspace):
    out = {}
    for d in DIRS:
        p = os.path.join(workspace, d)
        out[d] = _scan_dir(p) if os.path.isdir(p) else 0
    out["total"] = sum(out.values())
    return out


def _cutoff(days):
    return (datetime.now(CST) - timedelta(days=days)).strftime("%Y-%m-%d")


def _day_dirs(base, before_day, after_day=None):
    """返回 base 下日期目录名列表（YYYY-MM-DD），before_day 之前（可选 after_day 之后）。"""
    if not os.path.isdir(base):
        return []
    out = []
    for name in os.listdir(base):
        if len(name) != 10 or not os.path.isdir(os.path.join(base, name)):
            continue
        if name < before_day and (after_day is None or name >= after_day):
            out.append(name)
    return sorted(out)


def cleanup_expired(db, workspace, cfg):
    """按保留策略删除超期数据（报告/证据/审计/消息），返回删除计数。"""
    st = cfg.agent.get("storage", {})
    rep_days = int(st.get("report_days", 90))
    ev_days = int(st.get("evidence_days", 30))
    audit_days = int(st.get("audit_days", 180))
    msg_days = int(st.get("analysis_days", 3))
    deleted = {"report_dirs": 0, "evidence_dirs": 0, "audit_rows": 0, "message_rows": 0}

    for day in _day_dirs(os.path.join(workspace, "reports"), _cutoff(rep_days)):
        shutil.rmtree(os.path.join(workspace, "reports", day), ignore_errors=True)
        deleted["report_dirs"] += 1
    db.conn.execute("DELETE FROM reports_meta WHERE substr(created_at,1,10) < ?",
                    (_cutoff(rep_days),))
    for day in _day_dirs(os.path.join(workspace, "evidence"), _cutoff(ev_days)):
        shutil.rmtree(os.path.join(workspace, "evidence", day), ignore_errors=True)
        deleted["evidence_dirs"] += 1
    db.conn.execute("DELETE FROM evidence WHERE substr(created_at,1,10) < ?",
                    (_cutoff(ev_days),))
    r = db.conn.execute("DELETE FROM audit_logs WHERE substr(ts,1,10) < ?",
                        (_cutoff(audit_days),))
    deleted["audit_rows"] = r.rowcount
    r = db.conn.execute("DELETE FROM messages WHERE substr(received_at,1,10) < ?",
                        (_cutoff(msg_days),))
    deleted["message_rows"] = r.rowcount
    db.conn.commit()
    if any(deleted.values()):
        db.audit("storage", "cleanup_expired", "", str(deleted))
    return deleted


def cleanup_analysis(db, days=3):
    """删除超过指定天数的分析记录（runs/alerts/auth_exec/evidence/reports_meta/messages）。
    私聊数据豁免（PRD V5 #5）：dingtalk_private 的 run 及其关联行、conversation_type='private'
    的消息不随 3 天自动清扫删除，保留期由 cleanup_private 手动清理（30/90 天），
    避免收件箱结论被提前清掉。"""
    cutoff = _cutoff(days)
    priv = "SELECT run_id FROM runs WHERE trigger_type='dingtalk_private'"
    not_private = f"(run_id IS NULL OR run_id NOT IN ({priv}))"
    deleted = 0
    plan = [("auth_exec", "ts", f" AND {not_private}"),
            ("alerts", "created_at", f" AND {not_private}"),
            ("evidence", "created_at", f" AND {not_private}"),
            ("reports_meta", "created_at", f" AND {not_private}"),
            ("messages", "received_at",
             " AND (conversation_type IS NULL OR conversation_type != 'private')"),
            ("runs", "started_at", " AND trigger_type != 'dingtalk_private'")]
    for table, col, guard in plan:
        r = db.conn.execute(f"DELETE FROM {table} WHERE substr({col},1,10) < ?{guard}",
                            (cutoff,))
        deleted += r.rowcount
    db.conn.commit()
    db.audit("storage", "cleanup_analysis", "", f"deleted {deleted} rows, cutoff={cutoff}")
    return deleted


def _private_stale_ids(db, ign_cut, rep_cut):
    """可删除的私聊 run 集合：全部关联草稿均超各自保留期（rejected/pending 超
    ignored 期、replied 超 replied 期、无草稿 run 超 ignored 期）。"""
    keep = set()
    for r in db.q("SELECT ae.run_id AS rid, ae.exec_result AS res, ae.ts AS ts "
                  "FROM auth_exec ae JOIN runs ru ON ae.run_id=ru.run_id "
                  "WHERE ru.trigger_type='dingtalk_private' AND ae.action_type='message_write'"):
        cut = rep_cut if r["res"] == "replied" else ign_cut
        if (r["ts"] or "")[:10] >= cut:
            keep.add(r["rid"])
    for r in db.q("SELECT run_id, started_at FROM runs WHERE trigger_type='dingtalk_private'"):
        if (r["started_at"] or "")[:10] >= ign_cut:
            keep.add(r["run_id"])
    return [rid for rid in private_run_ids(db) if rid not in keep]


def cleanup_private(db, ignored_days=30, replied_days=90):
    """私聊收件箱手动清理（PRD V5 #5 / Q4 决策）：只删过期未采纳数据——
    ignored（已丢弃）、expired（待回复超期未处理）、未分析闲聊 超过 ignored_days 可删，
    replied 结论保留 replied_days；仍在等待处理的草稿永不删除。
    返回删除计数并写审计；不会自动触发，仅由 /private 页面手动调用。"""
    ign_cut, rep_cut = _cutoff(ignored_days), _cutoff(replied_days)
    ids = _private_stale_ids(db, ign_cut, rep_cut)
    deleted = {"auth_exec": 0, "alerts": 0, "evidence": 0, "reports_meta": 0,
               "runs": 0, "messages": 0, "irrelevant_messages": 0}
    if ids:
        ph = ",".join("?" for _ in ids)
        for table in ("auth_exec", "alerts", "evidence", "reports_meta"):
            deleted[table] = db.conn.execute(
                f"DELETE FROM {table} WHERE run_id IN ({ph})", ids).rowcount
        deleted["runs"] = db.conn.execute(
            f"DELETE FROM runs WHERE run_id IN ({ph})", ids).rowcount
        deleted["messages"] = db.conn.execute(
            f"DELETE FROM messages WHERE run_id IN ({ph})", ids).rowcount
    r = db.conn.execute(
        "DELETE FROM messages WHERE conversation_type='private' AND run_id IS NULL "
        "AND substr(received_at,1,10) < ?", (ign_cut,))
    deleted["irrelevant_messages"] = r.rowcount
    db.conn.commit()
    db.audit("storage", "cleanup_private", "", json.dumps(deleted, ensure_ascii=False))
    return deleted


def private_cleanup_preview(db, ignored_days=30, replied_days=90):
    """清理前预览（数量确认用，不做任何删除）。"""
    ign_cut, rep_cut = _cutoff(ignored_days), _cutoff(replied_days)
    ids = _private_stale_ids(db, ign_cut, rep_cut)
    r = db.one("SELECT COUNT(*) c FROM messages WHERE conversation_type='private' "
               "AND run_id IS NULL AND substr(received_at,1,10) < ?", ign_cut)
    return {"stale_runs": len(ids), "irrelevant_messages": r["c"],
            "ignored_days": ignored_days, "replied_days": replied_days}


def private_usage(db):
    """私聊收件箱占用统计（条数 + 估算体积），供 /private 页面显示。"""
    m = db.one("SELECT COUNT(*) c, COALESCE(SUM(LENGTH(source_text)),0) b FROM messages "
               "WHERE conversation_type='private'")
    a = db.one("SELECT COUNT(*) c, COALESCE(SUM(LENGTH(payload)),0) b FROM auth_exec ae "
               "JOIN runs ru ON ae.run_id=ru.run_id "
               "WHERE ru.trigger_type='dingtalk_private' AND ae.action_type='message_write'")
    r = db.one("SELECT COUNT(*) c, COALESCE(SUM(LENGTH(source_text)),0) b FROM runs "
               "WHERE trigger_type='dingtalk_private'")
    return {"messages": m["c"], "runs": r["c"], "drafts": a["c"],
            "bytes": m["b"] + a["b"] + r["b"]}


def archive_old(db, workspace, months=6, purge_months=12):
    """6 个月~1 年的报告/证据压缩归档到 archive/；返回归档月份数。"""
    before = _cutoff(months * 30)
    after = _cutoff(purge_months * 30)
    archived = []
    arc = os.path.join(workspace, "archive")
    os.makedirs(arc, exist_ok=True)
    for kind in ("reports", "evidence"):
        for day in _day_dirs(os.path.join(workspace, kind), before, after):
            month = day[:7]
            zpath = os.path.join(arc, f"{kind}-{month}.zip")
            src = os.path.join(workspace, kind, day)
            with zipfile.ZipFile(zpath, "a", zipfile.ZIP_DEFLATED) as z:
                for base, _, files in os.walk(src):
                    for f in files:
                        fp = os.path.join(base, f)
                        z.write(fp, os.path.relpath(fp, src))
            shutil.rmtree(src, ignore_errors=True)
            archived.append(f"{kind}/{day}")
    db.conn.commit()
    db.audit("storage", "archive_old", "", f"{len(archived)} dirs")
    return archived


def purge_year(db, workspace, purge_months=12):
    """清空超过 1 年的数据：DB 行 + 归档 zip + 残留日期目录。"""
    before = _cutoff(purge_months * 30)
    purged = {"db_rows": 0, "archive_files": 0, "dirs": 0}
    for table in ("runs", "reports_meta", "evidence", "audit_logs", "messages", "alerts", "auth_exec"):
        col = {"runs": "started_at", "reports_meta": "created_at", "evidence": "created_at",
               "audit_logs": "ts", "messages": "received_at", "alerts": "created_at",
               "auth_exec": "ts"}[table]
        r = db.conn.execute(f"DELETE FROM {table} WHERE substr({col},1,10) < ?", (before,))
        purged["db_rows"] += r.rowcount
    db.conn.commit()
    arc = os.path.join(workspace, "archive")
    if os.path.isdir(arc):
        for f in os.listdir(arc):
            m = f.split("-")
            if len(m) >= 2 and f"{m[-2]}-{m[-1].split('.')[0]}" < before[:7]:
                os.remove(os.path.join(arc, f))
                purged["archive_files"] += 1
    for kind in ("reports", "evidence"):
        for day in _day_dirs(os.path.join(workspace, kind), before):
            shutil.rmtree(os.path.join(workspace, kind, day), ignore_errors=True)
            purged["dirs"] += 1
    db.audit("storage", "purge_year", "", str(purged))
    return purged


def enforce_quota(db, workspace, cfg):
    """总容量超 quota_gb 时按 证据→报告 从最旧清到配额内，返回清理条目数。"""
    quota = int(cfg.agent.get("storage", {}).get("quota_gb", 5)) * 1024 ** 3
    cleaned = 0
    while scan(workspace)["total"] > quota:
        oldest = None
        for kind in ("evidence", "reports"):
            days = _day_dirs(os.path.join(workspace, kind), "9999-99-99")
            if days:
                oldest = (kind, days[0])
                break
        if not oldest:
            break
        kind, day = oldest
        shutil.rmtree(os.path.join(workspace, kind, day), ignore_errors=True)
        db.conn.execute(f"DELETE FROM {kind if kind == 'evidence' else 'reports_meta'} "
                        f"WHERE substr(created_at,1,10) = ?", (day,))
        db.conn.commit()
        cleaned += 1
    if cleaned:
        db.audit("storage", "enforce_quota", "", f"{cleaned} dirs")
    return cleaned
