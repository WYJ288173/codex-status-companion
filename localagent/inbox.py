"""D6 统一收件箱（设计 §3.3/§5.1）：读时推导统一处理状态 + /inbox 数据组装。

推导器只做投影：messages → runs → alerts → auth_exec 实时推导，不新增状态列、
不迁移数据——旧页面逻辑零改动，旧链路行为变化自动反映到统一视图（无双写不一致
风险）。消息量级（单人值班，日均百条内）读时推导无性能压力。

Phase 1 为读视图：动作仍留在旧页（/alerts /replies /private /authlist），
/inbox 提供筛选、统一状态徽标、意图标签与钻入链接；动作区迁移是 Phase 3。
"""
import json
from datetime import datetime, timedelta

from .dingtalk import CST

# 采集/路由阶段被跳过的消息（run_id 为空）：冷却/过期/重复/非本人/无关闲聊
SKIP_RULES = ("cooldown", "stale_backfill", "stale_delivery", "duplicate_alert",
              "broadcast_not_my_owner", "unrecognized", "private_irrelevant")

# 统一状态 → (文案, 徽标 class, 状态分组)。分组对应筛选下拉：
# pending 待处理 / reply 待确认回复 / auth 待授权执行 / done 已闭环 / ignored 已忽略
STATE_META = {
    "needs_human": ("需人工介入", "err", "pending"),
    "executing": ("执行中", "warn", "auth"),
    "pending_confirm": ("执行待授权", "warn", "auth"),
    "pending_reply": ("回复待确认", "warn", "reply"),
    "expired": ("回复已过期", "err", "ignored"),
    "failed_retry": ("失败可重试", "err", "pending"),
    "alert_pending": ("异常待处理", "warn", "pending"),
    "replied": ("已回复·闭环", "ok", "done"),
    "executed": ("已执行·闭环", "ok", "done"),
    "acked": ("已确认·闭环", "ok", "done"),
    "no_problem": ("已分析·无问题", "ok", "done"),
    "analyzing": ("分析中", "warn", "pending"),
    "pending_analysis": ("待分析", "warn", "pending"),
    "ignored": ("已忽略", "err", "ignored"),
}

STATE_ORDER = ("needs_human", "executing", "pending_confirm", "pending_reply", "expired",
               "failed_retry", "alert_pending", "replied", "executed", "acked",
               "no_problem", "analyzing", "pending_analysis", "ignored")


def _latest(rows):
    return rows[-1] if rows else None


def derive_state(msg, run, alert_rows, mw_rows, wr_rows, reply_cutoff=""):
    """单条消息统一状态推导（设计 §3.3 表）。
    msg/run 为行或 None；alert_rows 该 run 的 alerts；mw_rows=message_write 类
    auth_exec（按 id 升序）；wr_rows=写执行类（ateye_write/skill_task 等）。
    reply_cutoff：私聊待回复过期判定（ts 前 10 位早于该日期视为过期）。"""
    if run is None:
        return "ignored" if (msg["matched_rule"] or "") in SKIP_RULES else "pending_analysis"
    if run["status"] == "running":
        return "analyzing"
    wr = _latest(wr_rows)
    if wr is not None:
        res = wr["exec_result"]
        if res in ("failed", "rejected"):
            return "needs_human"
        if res == "executing":
            return "executing"
        if res == "pending_confirm":
            return "pending_confirm"
    mw = _latest(mw_rows)
    if mw is not None:
        res = mw["exec_result"]
        if res == "pending_reply":
            expired = (mw["ts"] or "")[:10] < reply_cutoff if reply_cutoff else False
            return "expired" if expired else "pending_reply"
        if res == "replied":
            return "replied"
        if res == "rejected":
            return "ignored"
        if res == "skipped":  # 无发送通道：回复链死路，需人工介入
            return "needs_human"
    if run["status"] in ("failed", "engine_unavailable"):
        return "failed_retry"
    statuses = {a["status"] for a in alert_rows}
    if "pending" in statuses:
        return "alert_pending"
    if wr is not None and wr["exec_result"] == "executed":
        return "executed"
    if "acked" in statuses:
        return "acked"
    if "ignored" in statuses:
        return "ignored"
    return "no_problem"


def derive_source(msg, run):
    """来源徽标：private 私聊 / at_me 群@我 / alert 报警群（含审计播报）。"""
    trig = run["trigger_type"] if run is not None else None
    if trig == "dingtalk_private" or msg["conversation_type"] == "private":
        return "private"
    if trig == "dingtalk_at_me" or msg["matched_rule"] == "at_me_direct":
        return "at_me"
    return "alert"


def _sev_rank(s):
    return {"P0": 0, "P1": 1, "P2": 2, "P3": 3}.get((s or "")[:2], 9)


def severity_of(alert_rows):
    """执行类消息的异常等级（P0-P3 取最重）；无报警返回空。"""
    severities = [a["severity"] for a in alert_rows if a["status"] != "no_problem"]
    return min(severities, key=_sev_rank) if severities else ""


def collect(db, cfg, source="", itype="", state="", kw="", days=3, limit=2000):
    """读时组装收件箱列表（设计 §5.1 消息列表）。
    source: ""/private/at_me/alert；itype: ""/consult/execute；state: 状态分组
    ""/pending/reply/auth/done/ignored；kw 关键词；days 时间窗（0=全部 30 天）。
    返回 (items, total)：items 已按 received_at 倒序 + 需人工介入置顶。"""
    from .intent import intent_of
    days = days if days in (1, 3, 7, 30) else 3
    cutoff = (datetime.now(CST) - timedelta(days=days)).isoformat(timespec="seconds")
    sql = ("SELECT m.*, r.status AS run_status, r.trigger_type, r.report_path, "
           "r.engine, r.error_msg FROM messages m LEFT JOIN runs r ON m.run_id=r.run_id "
           "WHERE m.received_at >= ?")
    args = [cutoff]
    if kw:
        sql += " AND m.source_text LIKE ?"
        args.append(f"%{kw}%")
    sql += " ORDER BY m.received_at DESC, m.rowid DESC LIMIT ?"
    args.append(limit)
    rows = [dict(r) for r in db.q(sql, *args)]

    # 私聊待回复过期阈值（渲染期计算，与 /private 一致，不写库）
    ign_days = int(cfg.agent.get("storage", {}).get("private_ignored_days", 30))
    reply_cutoff = (datetime.now(CST) - timedelta(days=ign_days)).strftime("%Y-%m-%d")

    run_ids = sorted({r["run_id"] for r in rows if r["run_id"]})
    runs, alerts, mws, wrs = {}, {}, {}, {}
    if run_ids:
        ph = ",".join("?" for _ in run_ids)
        runs = {r["run_id"]: dict(r) for r in db.q(
            f"SELECT * FROM runs WHERE run_id IN ({ph})", *run_ids)}
        for a in db.q(f"SELECT * FROM alerts WHERE run_id IN ({ph}) "
                      "ORDER BY created_at", *run_ids):
            alerts.setdefault(a["run_id"], []).append(dict(a))
        for ae in db.q(f"SELECT * FROM auth_exec WHERE run_id IN ({ph}) ORDER BY id",
                       *run_ids):
            box = mws if ae["action_type"] == "message_write" else wrs
            box.setdefault(ae["run_id"], []).append(dict(ae))

    items = []
    for r in rows:
        rid = r["run_id"]
        run = runs.get(rid)
        alert_rows = alerts.get(rid, [])
        m_state = derive_state(r, run, alert_rows, mws.get(rid, []), wrs.get(rid, []),
                               reply_cutoff)
        m_source = derive_source(r, run)
        intent = intent_of(r)
        itype_v = r.get("intent_type") or (intent or {}).get("type") or ""
        if source and m_source != source:
            continue
        if itype and itype_v != itype:
            continue
        if state and STATE_META[m_state][2] != state:
            continue
        wr = _latest(wrs.get(rid, []))
        why = ""
        if m_state == "needs_human":
            why = (wr or {}).get("reject_reason") or ""
        elif m_state == "failed_retry" and run is not None:
            why = run.get("error_msg") or ""
        items.append({
            "msg": r, "run": run, "alerts": alert_rows, "state": m_state,
            "state_label": STATE_META[m_state][0], "state_cls": STATE_META[m_state][1],
            "source": m_source, "intent": intent, "intent_type": itype_v,
            "severity": severity_of(alert_rows), "why": (why or "")[:120],
        })
    # 需人工介入置顶（设计：critical 置顶标红），其余保持时间倒序
    items.sort(key=lambda x: (x["state"] != "needs_human",))
    return items, len(items)


def entities_of(intent):
    """从 intent_json 提取可展示实体（单号/traceId/告警码/金额）。"""
    if not isinstance(intent, dict):
        return []
    ent = intent.get("entities") or {}
    out = []
    for key, label in (("order_ids", "订单"), ("modify_ids", "改签单"),
                       ("trace_ids", "traceId"), ("alert_codes", "告警码"),
                       ("amounts", "金额")):
        for v in (ent.get(key) or [])[:4]:
            out.append((label, str(v)))
    return out


def action_href(item):
    """Phase 1 读视图：按统一状态给出旧页处理入口（动作迁移是 Phase 3）。"""
    st, src = item["state"], item["source"]
    if st in ("pending_reply", "expired"):
        return "/replies", "去待回复工作台"
    if st in ("pending_confirm", "executing", "needs_human"):
        return "/authlist", "去授权清单"
    if st == "alert_pending":
        return "/alerts", "去报警中心"
    if st == "failed_retry" and item["run"] is not None:
        return f"/history/{item['msg']['run_id']}", "查看失败详情"
    if src == "private":
        import urllib.parse as _u
        sess = item["msg"]["group_name"]
        return f"/private/conv?sess={_u.quote(sess)}", "去会话详情"
    if src == "at_me":
        return "/private", "去私聊收件箱"
    return "", ""


def state_counts(items):
    """筛选区各状态分组计数（含需人工介入独立计数）。"""
    counts = {"pending": 0, "reply": 0, "auth": 0, "done": 0, "ignored": 0,
              "needs_human": 0}
    for it in items:
        counts[STATE_META[it["state"]][2]] += 1
        if it["state"] == "needs_human":
            counts["needs_human"] += 1
    return counts
