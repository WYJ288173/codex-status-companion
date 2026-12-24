"""D6 统一收件箱（设计 §3.3/§5.1）：读时推导统一处理状态 + /inbox 数据组装。

推导器只做投影：messages → runs → alerts → auth_exec 实时推导，不新增状态列、
不迁移数据——旧页面逻辑零改动，旧链路行为变化自动反映到统一视图（无双写不一致
风险）。消息量级（单人值班，日均百条内）读时推导无性能压力。

Phase 1 为读视图：动作仍留在旧页（/alerts /replies /private /authlist），
/inbox 提供筛选、统一状态徽标、意图标签与钻入链接；动作区迁移是 Phase 3。
"""
import json
from datetime import datetime, timedelta

from .dingtalk import CST, private_bot_senders

# 采集/路由阶段被跳过的消息（run_id 为空）：冷却/过期/重复/非本人/无关闲聊。
# V39 采集即落库后，路由早退分支（暂停/静默/未配置/无匹配）也带上注记 rule，
# 避免这些「不分析」的行长期顶着「待分析」状态。
SKIP_RULES = ("cooldown", "stale_backfill", "stale_delivery", "duplicate_alert",
              "broadcast_not_my_owner", "alarm_not_my_owner", "unrecognized",
              "private_irrelevant", "tasks_paused", "non_at_me_silent",
              "no_match", "not_configured", "no_read_entry")

# 跳过理由（用户可见文案）：已忽略必须能回答「为什么忽略」。
# 与 SKIP_RULES 一一对应（test_v39 校验全集相等），新增跳过规则时必须补理由。
SKIP_REASONS = {
    "cooldown": "冷却窗口内的重复报警（同报警数据短窗内已触发过）",
    "stale_backfill": "预警时间超2小时的老消息回填，只记录不分析",
    "stale_delivery": "迟到投递：预警时间距采集已超60分钟",
    "duplicate_alert": "重复报警：同一报警数据已有分析，已归并既有分析",
    "broadcast_not_my_owner": "审计播报归属他人（本人非其中任一规则的 owner）",
    "alarm_not_my_owner": "报警归属他人（规则 owner/状态变更人非本人）",
    "unrecognized": "@我请求无法识别（非报警/订单/traceId/问题描述）",
    "private_irrelevant": "私聊无关闲聊，未命中工作咨询关键词",
    "tasks_paused": "分析任务处于暂停状态",
    "non_at_me_silent": "非@我消息且全局监听未开启",
    "no_match": "未命中任何报警规则，也非@我请求",
    "not_configured": "所在群未配置@我采集",
    "no_read_entry": "群配置了@我但读授权缺失（授权被收紧）",
}


def skip_reason(rule):
    """跳过注记 → 用户可读理由；未知规则回退原始 code。"""
    return SKIP_REASONS.get(rule or "", rule or "")


def eff_time_of(msg):
    """消息主时间（与 /alerts 钉群消息清单同一语义）：正文「预警时间」→
    钉群消息时间 msg_time → 采集时间 received_at。dws 延迟回填的老消息
    按真实消息时间归位，不占近期窗口（用户指令：钉群消息仅展示最近 3 天、
    按最新时间倒序）。返回 "YYYY-MM-DD HH:MM:SS" 可字符串比较。"""
    from .correlate import alert_time_of
    if not isinstance(msg, dict):
        msg = dict(msg)
    at = alert_time_of(msg.get("source_text") or "")
    if at:
        return at + ":00"
    mt = (msg.get("msg_time") or "").strip().replace("T", " ")
    if len(mt) >= 16:
        return mt[:19] if len(mt) >= 19 else mt + ":00"
    return (msg.get("received_at") or "")[:19].replace("T", " ")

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
    source: ""/private/group/at_me/alert（group=钉群=at_me+alert，与 private
    构成消息中枢两大分类；at_me/alert 为兼容旧链接的子集筛选）；
    itype: ""/consult/execute；state: 状态分组
    ""/pending/reply/auth/done/ignored；kw 关键词（模糊匹配正文/群名/发送人/
    报警 summary/咨询问题，大小写不敏感）；days 时间窗（0=全部 30 天）。
    窗口与排序均按消息主时间 eff_time_of（预警时间→钉群消息时间→采集时间）：
    dws 延迟回填的老消息不再占据近期窗口（用户指令：仅展示最近 3 天、
    按最新时间倒序）；机器人播报私聊（报警助手等）不属于待处理消息，全视图排除。
    返回 (items, total)：items 已按主时间倒序 + 需人工介入置顶。"""
    from .intent import intent_of
    days = days if days in (1, 3, 7, 30) else 3
    cutoff = (datetime.now(CST) - timedelta(days=days)).isoformat(timespec="seconds")
    sql = ("SELECT m.*, r.status AS run_status, r.trigger_type, r.report_path, "
           "r.engine, r.error_msg FROM messages m LEFT JOIN runs r ON m.run_id=r.run_id "
           "WHERE m.received_at >= ?")
    args = [cutoff]
    if source == "private":
        sql += " AND m.conversation_type='private'"
    bots = [f"私聊:{b}" for b in private_bot_senders(cfg)]
    if bots:
        sql += f" AND m.group_name NOT IN ({','.join('?' for _ in bots)})"
        args.extend(bots)
    sql += " ORDER BY m.received_at DESC, m.rowid DESC LIMIT ?"
    args.append(limit)
    rows = [dict(r) for r in db.q(sql, *args)]
    # 主时间窗口：received_at 预筛为超集（消息时间≤采集时间），此处按主时间收紧
    cutoff_cmp = cutoff[:19].replace("T", " ")
    rows = [r for r in rows if eff_time_of(r) >= cutoff_cmp]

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
        if source == "group" and m_source not in ("at_me", "alert"):
            continue
        if source in ("at_me", "alert") and m_source != source:
            continue
        if itype and itype_v != itype:
            continue
        if state and STATE_META[m_state][2] != state:
            continue
        if kw:
            hay = " ".join(filter(None, [
                r["source_text"] or "", r["group_name"] or "", r["sender"] or "",
                " ".join(a.get("summary") or "" for a in alert_rows),
                (intent or {}).get("ask") or ""])).lower()
            if kw.lower() not in hay:
                continue
        wr = _latest(wrs.get(rid, []))
        why = ""
        if m_state == "needs_human":
            why = (wr or {}).get("reject_reason") or ""
        elif m_state == "failed_retry" and run is not None:
            why = run.get("error_msg") or ""
        elif m_state == "ignored":
            # 已忽略必有理由：带 run 的（手动忽略/草稿废弃）走 why 详情行；
            # 无 run 的系统跳过由渲染层括号注记展示（skip_reason）
            if run is not None:
                mw = _latest(mws.get(rid, []))
                if mw is not None and mw.get("exec_result") == "rejected":
                    why = "回复草稿已废弃（用户丢弃）"
                else:
                    why = "报警已手动忽略"
        items.append({
            "msg": r, "run": run, "alerts": alert_rows, "state": m_state,
            "state_label": STATE_META[m_state][0], "state_cls": STATE_META[m_state][1],
            "source": m_source, "intent": intent, "intent_type": itype_v,
            "severity": severity_of(alert_rows), "why": (why or "")[:120],
            "eff": eff_time_of(r),
        })
    # 需人工介入置顶（设计：critical 置顶标红），其余按消息主时间倒序
    items.sort(key=lambda x: x["eff"], reverse=True)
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


# D4 L2 参数预览（设计 §4.1）：消息实体键 → 方案/工具参数键别名
ENTITY_PARAM_ALIASES = {
    "modifyid": ("modify_ids", "order_ids"), "orderid": ("order_ids",),
    "traceid": ("trace_ids",), "alertcode": ("alert_codes",),
    "amount": ("amounts",),
}


def load_report_json(cfg, run):
    """读 run 报告 JSON 侧车（结论/建议/证据），无文件或损坏返回 None。"""
    import os
    if run is None or not run.get("report_path"):
        return None
    p = os.path.join(cfg.workspace, run["report_path"][:-3] + ".json")
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _entity_for_param(key, intent):
    ent = (intent or {}).get("entities") or {}
    for ek in ENTITY_PARAM_ALIASES.get(key.lower(), ()):
        vals = ent.get(ek) or []
        if vals:
            return str(vals[0]), f"消息实体（{ek}）"
    return None, None


def param_preview(action, tool, intent, suggestions):
    """L2 参数预览（设计 §4.1）：每个参数 {key, desc, value, source, valid, note}。
    取值优先级：方案固定值 > 引擎建议（按 feature 匹配）> 消息实体 > 未取到；
    校验：KB validation 正则 + values 白名单（KB 校验为预检，授权条目正则为终检）。"""
    import re as _re
    sug = next((x for x in (suggestions or [])
                if isinstance(x, dict) and x.get("feature") == (action or {}).get("feature")), {})
    sug_params = sug.get("params") or {}
    fixed = (action or {}).get("fixed_params") or {}
    out = []
    for p in (tool or {}).get("params") or []:
        key = str(p.get("key", ""))
        value, source = None, None
        if key in fixed:
            value, source = str(fixed[key]), "方案固定值"
        elif key in sug_params and sug_params[key] not in (None, ""):
            value, source = str(sug_params[key]), "引擎建议"
        else:
            value, source = _entity_for_param(key, intent)
        valid, note = True, ""
        if value is None:
            value, valid, note = "", False, "未取到（执行计划将在此截断）"
        else:
            vals = p.get("values") or {}
            if vals and str(value) not in {str(k) for k in vals}:
                valid, note = False, f"不在取值白名单（{ ' / '.join(str(k) for k in vals) }）"
            pat = p.get("validation")
            if pat and valid and not _re.match(str(pat) + "$", str(value)):
                valid, note = False, f"未通过校验 {pat}"
        out.append({"key": key, "desc": p.get("desc", ""), "value": value,
                    "source": source or "", "valid": valid, "note": note})
    return out


def l3_status(db, cfg, action, tool, params, source):
    """L3 授权检查（设计 §4.1）：exec_channel → auth_list 条目状态汇总。
    返回 (level, reason)：ready=可执行（终检在二次确认）/ blocked=阻塞原因 /
    missing=条目不存在。条目正则为终检，此处读时推导展示。"""
    from . import authlist
    entry_id = (tool or {}).get("exec_channel") or (action or {}).get("write_entry_id")
    if not entry_id:
        return "missing", "未配置授权通道"
    entry = next((e for e in cfg.auth_entries if e.get("id") == entry_id), None)
    if entry is None:
        return "missing", f"授权条目 {entry_id} 不存在"
    if not entry.get("enabled"):
        return "blocked", f"授权条目已停用（{entry_id}）"
    ctx = {"alert": {"type": "AUDIT", "source": source or "alert"},
           "params": {k: v for k, v in (params or {}).items() if v != ""},
           "analysis": {"source": source or "alert"}}
    ok, reason = authlist.check_write(db, entry, ctx)
    if not ok:
        return "blocked", f"{entry_id}：{reason}"
    return "ready", f"{entry_id} 已就绪（执行仍需二次确认）"


def chain_of(db, cfg, msg_row):
    """执行链三级读时推导（设计 §4.1/§5.1 消息详情）：L1 方案匹配（告警码
    重解析）→ L2 工具解析（tool_id → KB + 参数预览）→ L3 授权状态。
    返回 {"l1": [...], "l2": [...]}；l2 每步含 param 预览与 l3 状态；
    L1 未命中返回空 l2 + miss 标记（方案草稿建议在批次六落地）。"""
    from . import solutions as solmod
    from . import toolkb
    from .intent import intent_of
    from .matcher import parse_audit_broadcast, parse_sunfire_alert
    import re as _re
    text = msg_row["source_text"] or ""
    audit_parsed = parse_audit_broadcast(text)
    parsed = parse_sunfire_alert(text) if not audit_parsed else None
    codes = [it["code"] for it in audit_parsed["items"]] if audit_parsed else (
        [parsed["code"]] if parsed and parsed.get("code") else [])
    if codes:
        codes = list(dict.fromkeys(codes))  # 播报同码多条去重
    if not codes:
        # 单条 BCP 告警格式（### 【BCP】…(CODE) / ruleCode=CODE 链接）回退提取
        codes = list(dict.fromkeys(
            _re.findall(r"ruleCode=([A-Z][A-Z0-9_]+)", text)
            or _re.findall(r"^###\s*【BCP】[^\n]*\(([A-Z][A-Z0-9_]+)\)", text, _re.M)))
    matched = solmod.find_solutions_for_codes(cfg.solutions, codes)
    l1 = [{"code": s.get("code"), "name": s.get("name", ""),
           "enabled": bool(s.get("enabled")), "codes": codes} for s in matched]
    run = None
    if msg_row.get("run_id"):
        row = db.one("SELECT * FROM runs WHERE run_id=?", msg_row["run_id"])
        run = dict(row) if row else None
    report = load_report_json(cfg, run)
    tools = toolkb.load_tools(cfg.workspace)
    intent = intent_of(msg_row)
    l2 = []
    for s in matched:
        for a in solmod.normalize_actions(s):
            if a.get("type") not in solmod.WRITE_ACTION_TYPES:
                continue
            tool = toolkb.resolve(a, tools)
            pv = param_preview(a, tool, intent, (report or {}).get("suggestions"))
            values = {p["key"]: p["value"] for p in pv if p["value"] != ""}
            source = "audit_broadcast" if audit_parsed else "alert"
            level, reason = l3_status(db, cfg, a, tool, values, source)
            l2.append({"solution": s.get("code"), "action": a.get("name") or a.get("type"),
                       "type": a.get("type"), "entry_id": a.get("write_entry_id"),
                       "tool": tool, "tool_missing": bool(a.get("tool_id")) and tool is None,
                       "legacy": not a.get("tool_id"), "params": pv,
                       "l3_level": level, "l3_reason": reason})
    return {"l1": l1, "l1_miss": not matched and (codes or []), "l2": l2,
            "intent": intent, "run": run, "report": report}


def action_href(item):
    """Phase 1 读视图：按统一状态给出旧页处理入口（动作迁移是 Phase 3）。
    @我群消息属钉群分类，入口回消息中枢钉群视图；私聊仍钻会话详情。"""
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
        return "/inbox?source=group", "去钉群分类"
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


def private_sessions(db, cfg, kw="", days=30, limit=50, offset=0):
    """消息中枢·私聊分类（一对一单聊）：会话聚合视图（自 /private 页移植，
    仅 conversation_type='private'，@我群消息归钉群分类不入此视图；
    机器人播报私聊（报警助手等）不采集也不入此视图，仅真人会话）。
    返回 (rows, total, pend, expd, concl)：pend/expd 按会话的待回复/过期
    草稿计数，concl 会话最近分析结论。"""
    from datetime import datetime as _dt, timedelta as _td
    from .dingtalk import CST as _CST
    ign_days = int(cfg.agent.get("storage", {}).get("private_ignored_days", 30))
    cutoff = (_dt.now(_CST) - _td(days=ign_days)).strftime("%Y-%m-%d")
    where = "m.conversation_type='private'"
    args = []
    if kw:
        where += " AND (m.source_text LIKE ? OR m.group_name LIKE ?)"
        args.extend([f"%{kw}%", f"%{kw}%"])
    if days in (1, 3, 7, 30):
        where += " AND m.received_at >= ?"
        args.append((_dt.now(_CST) - _td(days=days)).isoformat(timespec="seconds"))
    bots = [f"私聊:{b}" for b in private_bot_senders(cfg)]
    if bots:
        where += f" AND m.group_name NOT IN ({','.join('?' for _ in bots)})"
        args.extend(bots)
    total = db.one(f"SELECT COUNT(DISTINCT m.group_name) c FROM messages m "
                   f"WHERE {where}", *args)["c"]
    rows = [dict(r) for r in db.q(
        f"SELECT m.group_name AS sess, COUNT(*) AS msg_cnt, "
        f"MAX(m.received_at) AS last_at, "
        f"SUM(CASE WHEN m.run_id IS NULL THEN 1 ELSE 0 END) AS unanalyzed "
        f"FROM messages m WHERE {where} GROUP BY m.group_name "
        f"ORDER BY last_at DESC LIMIT ? OFFSET ?", *args, limit, offset)]
    sess_names = [r["sess"] for r in rows]
    pend, expd, concl = {}, {}, {}
    if sess_names:
        ph = ",".join("?" for _ in sess_names)
        for r in db.q("SELECT m.group_name AS sess, ae.ts AS ts FROM auth_exec ae "
                      "JOIN messages m ON ae.run_id=m.run_id "
                      f"WHERE ae.exec_result='pending_reply' AND m.conversation_type='private' "
                      f"AND m.group_name IN ({ph})", *sess_names):
            box = expd if (r["ts"] or "")[:10] < cutoff else pend
            box[r["sess"]] = box.get(r["sess"], 0) + 1
        for r in db.q("SELECT m.group_name AS sess, ae.payload FROM auth_exec ae "
                      "JOIN messages m ON ae.run_id=m.run_id "
                      "WHERE ae.action_type='message_write' AND m.conversation_type='private' "
                      f"AND m.group_name IN ({ph}) ORDER BY ae.id DESC LIMIT 300",
                      *sess_names):
            if r["sess"] not in concl:
                try:
                    concl[r["sess"]] = (json.loads(r["payload"] or "{}") or {}).get("summary") or ""
                except Exception:
                    concl[r["sess"]] = ""
    return rows, total, pend, expd, concl
