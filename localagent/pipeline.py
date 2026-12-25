import asyncio
import json
import os
import re
from datetime import datetime

from . import authlist, correlate, engine, reports
from . import intent as intentmod
from . import solutions as solmod
from .db import new_id, now
from .matcher import match_alert, parse_sunfire_alert, parse_audit_broadcast, Cooldowns
from . import matcher

# 不确定表述黑名单：含任一表述的结论禁止自动回复钉群（只能是确定性根因结论）
UNCERTAIN_MARKERS = ("归因待定", "未证实", "未取到", "未核实", "无法确认",
                     "取证失败", "疑似", "存疑", "待验证", "原因不明", "根因未明")

# 历史关联统计特征词：命中的异常条目在回复中标注 [历史关联]，与当前报警发现区分
HISTORY_MARKERS = ("日均", "近30天", "近7天", "告警天数", "持续失败")


class Pipeline:
    def __init__(self, cfg, db, notifier, ding):
        self.cfg = cfg
        self.db = db
        self.notifier = notifier
        self.ding = ding
        self.cooldowns = Cooldowns(int(cfg.notify.get("cooldown_seconds", 300)))
        self.queue = None
        self._batches = {}
        # V40 SLA：有界并发引擎分析（信号量懒建，首个分析提交时创建）
        self._analysis_sem = None
        self._sem_size = 0

    def _agg_minutes(self):
        """同群报警聚合窗口（分钟）；mock 模式默认 0（即时分析），显式配置优先。"""
        default = 0 if getattr(self.cfg, "mock", False) else 5
        return int(self.cfg.notify.get("aggregate_minutes", default))

    async def enqueue(self, msg):
        """轮询入口：只入队不分析，采集循环永不被引擎阻塞。
        消息在入队前先落库（matched_rule/run_id 留空 → 中枢推导「待分析」），
        保证 worker 被长分析占用时消息中枢仍实时可见；process 消费后经
        _mark_msg 回写路由与分析结果。自回复回声不落库（self_reply 降噪，
        落库会让机器人自身结论被当成新报警反复写回）。"""
        if self.queue is None:
            self.queue = asyncio.Queue()
        if isinstance(msg, dict) and msg.get("__flush__"):
            await self.queue.put(msg)
            return
        # V40 SLA：到达时刻在入队时定格——聚合窗口从真实采集时刻起算，
        # worker 被占用导致的排队时间不再延长聚合等待
        msg.setdefault("arrived_at", now())
        if not (msg.get("text") or "").lstrip("*").strip().startswith("LocalAgent 分析结论"):
            self._persist_arrival(msg)
        await self.queue.put(msg)

    def _conv_fields(self, msg):
        """会话字段口径（与 _analyze_items 历史行为一致）：私聊带 conv_id，
        群聊按 groups 配置反查会话 id。"""
        conv_type = msg.get("conv_type") or "group"
        if conv_type == "private":
            conv_id = msg.get("conv_id") or ""
        else:
            conv_id = next((g.get("id") for g in self.cfg.groups
                            if g.get("name") == msg.get("group")), "") or ""
        return conv_type, conv_id

    def _persist_arrival(self, msg):
        """采集即落库（最小行）：received_at 取真实到达时刻，路由/分析列留空。
        落库失败降级为只入队（老行为：process 时兜底插入），不让消息因
        DB 抖动在采集侧丢失。"""
        try:
            conv_type, conv_id = self._conv_fields(msg)
            self.db.insert("messages", ignore=True,
                           msg_id=msg["msg_id"], group_name=msg["group"],
                           sender=msg.get("sender") or "unknown",
                           received_at=now(), msg_time=msg.get("msg_time") or None,
                           matched_entry_id=None, matched_rule=None, run_id=None,
                           source_text=msg.get("text") or "",
                           conversation_type=conv_type, conversation_id=conv_id,
                           reply_target=msg.get("reply_target") or msg.get("group") or "")
        except Exception as e:
            self.db.audit("task", "process_error",
                          (msg.get("group") or "")[:50],
                          f"arrival_persist_failed: {str(e)[:150]}")

    def _mark_msg(self, msg, entry_id=None, rule=None, run_id=None, parsed_json=None):
        """process 阶段回写路由/分析结果到采集时已落库的消息行（received_at 不动，
        保留真实到达时刻）。行不存在（直调 process 的模拟注入等未经 enqueue 的
        消息）时兜底补插完整行，保持 process 独立可用。"""
        sets = {}
        if entry_id is not None:
            sets["matched_entry_id"] = entry_id
        if rule is not None:
            sets["matched_rule"] = rule
        if run_id is not None:
            sets["run_id"] = run_id
        if parsed_json is not None:
            sets["parsed_json"] = parsed_json
        n = 0
        if sets:
            cols = ", ".join(f"{k}=?" for k in sets)
            n = self.db.exec(f"UPDATE messages SET {cols} WHERE msg_id=?",
                             *list(sets.values()), msg["msg_id"])
        if n == 0:
            conv_type, conv_id = self._conv_fields(msg)
            self.db.insert("messages", ignore=True,
                           msg_id=msg["msg_id"], group_name=msg["group"],
                           sender=msg.get("sender") or "unknown",
                           received_at=now(), msg_time=msg.get("msg_time") or None,
                           matched_entry_id=entry_id, matched_rule=rule, run_id=run_id,
                           source_text=msg.get("text") or "",
                           conversation_type=conv_type, conversation_id=conv_id,
                           reply_target=msg.get("reply_target") or msg.get("group") or "")

    async def worker_loop(self):
        """串行消费队列保证路由/守卫/去重的判定顺序；分析执行按 defer 提交到
        有界并发池（V40 SLA：并发 2 路，用户已确认），worker 不再被引擎长分析占住。"""
        if self.queue is None:
            self.queue = asyncio.Queue()
        while True:
            msg = await self.queue.get()
            try:
                if isinstance(msg, dict) and msg.get("__flush__"):
                    await self._flush(msg["__flush__"], defer=True)
                else:
                    await self.process(msg, defer=True)
            except Exception as e:
                self.db.audit("task", "process_error",
                              str((msg or {}).get("group", ""))[:50], str(e)[:200])

    def _batch_key(self, group, text):
        """批聚合键：群 + 报警数据身份。一报一题（V36）：同一订单/业务id 触发的多条报警
        = 同一条报警数据 = 一个 run/一份报告，不同订单绝不混入同一份报告；
        聚合型报警（无业务id）退回报警家族维度（V34 行为）。"""
        oid = matcher.alert_oid_of(text)
        if oid:
            return f"{group}::oid:{oid}"
        fam = correlate.family_key(text)
        return f"{group}::{fam}" if fam else f"{group}::misc"

    def _clean_taken_over(self, rule_code, actor):
        """他人接手审计告警后，清理该规则既往已采集的消息及其 run/报告（含只记录
        未分析的注记行）。播报是多规则聚合（内含本人 item 的分析）不整体清理；
        run 内混有非该规则消息时跳过该 run，避免误删同批其他规则的分析。"""
        db = self.db
        rows = [dict(r) for r in db.q(
            "SELECT msg_id, run_id, source_text FROM messages WHERE source_text LIKE ?",
            f"%ruleCode={rule_code}%")]
        hits = [r for r in rows
                if rule_code in re.findall(r"ruleCode=([A-Za-z0-9_]+)",
                                           r["source_text"] or "")
                and "告警定时播报" not in (r["source_text"] or "")[:60]]
        if not hits:
            return {"runs": [], "messages": 0, "files": 0}
        run_msgs, loose = {}, []
        for r in hits:
            if r["run_id"]:
                run_msgs.setdefault(r["run_id"], []).append(r["msg_id"])
            else:
                loose.append(r["msg_id"])
        del_runs, del_msgs = [], list(loose)
        for rid, mids in run_msgs.items():
            rmsgs = [dict(x) for x in db.q(
                "SELECT msg_id FROM messages WHERE run_id=?", rid)]
            if all(x["msg_id"] in mids for x in rmsgs):
                del_runs.append(rid)
                del_msgs.extend(x["msg_id"] for x in rmsgs)
        files = []
        for rid in del_runs:
            for rp in db.q("SELECT report_path FROM runs WHERE run_id=? "
                           "AND report_path IS NOT NULL", rid):
                for cand in (rp["report_path"], rp["report_path"][:-3] + ".json"):
                    f = os.path.join(self.cfg.workspace, cand)
                    if os.path.exists(f):
                        files.append(f)
        if del_runs:
            ph = ",".join("?" * len(del_runs))
            for tbl in ("messages", "alerts", "auth_exec", "reports_meta",
                        "audit_logs", "runs"):
                db.exec(f"DELETE FROM {tbl} WHERE run_id IN ({ph})", *del_runs)
        if loose:
            ph = ",".join("?" * len(loose))
            db.exec(f"DELETE FROM messages WHERE msg_id IN ({ph})", *loose)
        for f in files:
            os.remove(f)
        if del_runs or loose:
            db.audit("task", "taken_over_cleanup", rule_code,
                     json.dumps({"actor": actor, "runs": del_runs,
                                 "messages": len(del_msgs), "files": len(files)},
                                ensure_ascii=False))
        return {"runs": del_runs, "messages": len(del_msgs), "files": len(files)}


    def _flush_delay_s(self, arrival, agg_min):
        """聚合窗口剩余秒数：从消息真实到达时刻起算（V40 SLA）。worker 被占用时
        消息在队列里排队，路由开批已是几分钟后——剩余窗口按到达时刻折算，超窗即 0
        （开批后立即冲刷），排队时间不再叠加等待。"""
        try:
            elapsed = (datetime.fromisoformat(now())
                       - datetime.fromisoformat(arrival)).total_seconds()
        except (TypeError, ValueError):
            elapsed = 0.0
        return max(0.0, agg_min * 60 - elapsed)

    async def _schedule_flush(self, batch_key, delay_s):
        """聚合窗口到期后触发批分析；delay_s 为相对当前时刻的剩余秒数。
        有 worker 时经队列投递 flush 标记（路由仍串行，分析由并发池执行）。"""
        if self.queue is None:
            async def _direct():
                await asyncio.sleep(delay_s)
                await self._flush(batch_key)
            asyncio.ensure_future(_direct())
            return
        queue = self.queue

        async def _later():
            await asyncio.sleep(delay_s)
            await queue.put({"__flush__": batch_key})
        asyncio.ensure_future(_later())

    async def _flush(self, batch_key, defer=False):
        b = self._batches.pop(batch_key, None)
        if not b or not b["items"]:
            return
        await self._analyze_items(b["items"], defer=defer)

    def _effective_process_mode(self, group_name):
        """群级 process_mode 覆盖 > agent.yaml dingtalk.process_mode（默认 at_me_only）。"""
        for g in self.cfg.groups:
            if g.get("name") == group_name and g.get("process_mode"):
                return g["process_mode"]
        return self.cfg.dingtalk.get("process_mode", "at_me_only")

    async def process(self, msg, defer=False):
        """msg: {msg_id, group, sender, text, at_me}
        路由：先按群 read-all 条目做报警匹配（覆盖 @主班 的 Sunfire 报警），
        未命中且 at_me 时走 @我 专项分析；否则丢弃。
        defer=True（worker 路径）：路由/落库/开批后即返回，引擎分析提交并发池；
        defer=False（直调/测试/模拟注入/rerun）：同步等待分析完成。"""
        db = self.db
        if db.get_state("tasks_paused") == "1":
            self._mark_msg(msg, rule="tasks_paused")
            return {"handled": False, "reason": "tasks_paused"}
        # 全局静默开关（默认开）：非@我消息不进分析、只带 non_at_me_silent 注记落库；
        # 后台开启 listen_all 后监听处理所有告警消息（优先于群级 process_mode）。
        if not msg.get("at_me") and not bool(self.cfg.dingtalk.get("listen_all", False)):
            self._mark_msg(msg, rule="non_at_me_silent")
            return {"handled": False, "reason": "non_at_me_silent"}
        if msg.get("conv_type") == "private":
            return await self._process_private(msg, defer=defer)
        # 自回复降噪：LocalAgent 自己回复到群里的结论消息被读回后不得当成新报警分析，
        # 否则会形成自我匹配、污染同类关联池并产生重复结论
        if (msg.get("text") or "").lstrip("*").strip().startswith("LocalAgent 分析结论"):
            return {"handled": False, "reason": "self_reply"}
        entries = self.cfg.auth_entries
        parsed = parse_sunfire_alert(msg["text"])
        audit_parsed = parse_audit_broadcast(msg["text"])
        audit_json = json.dumps(audit_parsed, ensure_ascii=False) if audit_parsed else None

        read_all = authlist.find_read_entry(entries, msg["group"], False)
        alert_hit = match_alert(read_all, msg) if read_all else None
        if alert_hit:
            entry, rule_hit = read_all, alert_hit
            trigger, source = "dingtalk_alert", "monitor_alert"
            if audit_parsed:
                source = "audit_broadcast"
                # 审计播报按 item 级 owner 判定归属：本人至少是其中一条规则的 owner 才分析；
                # 「华扬」仅出现在责任人/接手人字段时消息级子串会误放，不再作为放行依据
                owner_name = self.cfg.dingtalk.get("owner_name", "华扬")
                if not msg.get("at_me") and not any(
                        owner_name in (it.get("owner") or "") for it in audit_parsed["items"]):
                    self._mark_msg(msg, entry["id"], "broadcast_not_my_owner")
                    return {"handled": False, "reason": "broadcast_owner_not_me"}
            elif not msg.get("at_me"):
                # 非 @我 的单条告警卡片/核对状态变更通知按归属过滤：卡片看「规则owner」
                # 字段、状态变更看变更人，归属他人只记录注记不分析；无归属标记的报警
                # （Sunfire 等其他格式）不适用本过滤
                owner_name = self.cfg.dingtalk.get("owner_name", "华扬")
                _mo = re.search(r"\*\*规则owner:\*\*\s*@?\s*(\S+)", msg["text"])
                _ma = re.search(r"变更内容:\s*(\S+?)\(\d+\)于", msg["text"])
                if (_mo or _ma) and not (
                        (_mo and owner_name in _mo.group(1))
                        or (_ma and _ma.group(1) == owner_name)):
                    if _ma and _ma.group(1) != owner_name and "已接手" in msg["text"]:
                        # 他人接手同规则审计告警：该规则既往已采集的消息/run/报告一并清理
                        # （用户要求：即使之前被采集了，发现被其他人接手后也清理掉）
                        _rc = re.search(r"ruleCode=([A-Za-z0-9_]+)", msg["text"])
                        if _rc:
                            self._clean_taken_over(_rc.group(1), _ma.group(1))
                    self._mark_msg(msg, entry["id"], "alarm_not_my_owner")
                    return {"handled": False, "reason": "alarm_owner_not_me"}
            # 新鲜度守卫：dws 会延迟回填数小时~数天前的老消息，
            # 预警时间超过 2 小时的老消息只记录不分析，避免老报警反复占据页面
            # （用户显式重跑除外：原始报警时间必然偏老）
            _at = correlate.alert_time_of(msg["text"])
            if _at and not msg.get("rerun"):
                from datetime import datetime as _dt, timedelta as _td, timezone as _tz
                _cutoff = (_dt.now(_tz(_td(hours=8))) - _td(hours=2)).strftime("%Y-%m-%d %H:%M")
                if _at[:16] < _cutoff:
                    self._mark_msg(msg, entry["id"], "stale_backfill")
                    return {"handled": False, "reason": "stale_backfill"}
            # 迟到投递降噪：预警时间远早于采集时间（默认60分钟）视为迟到投递，
            # 只记录不分析不回复，避免老报警被当成新报警回复到群里
            # （用户显式重跑除外）
            if _at and not audit_parsed and not msg.get("rerun"):
                from datetime import datetime as _dt, timedelta as _td, timezone as _tz
                _tz8 = _tz(_td(hours=8))
                try:
                    _at_dt = _dt.strptime(_at + " +0800", "%Y-%m-%d %H:%M %z")
                    _delay_min = (_dt.now(_tz8) - _at_dt).total_seconds() / 60
                except ValueError:
                    _delay_min = 0.0
                _stale_limit = int(self.cfg.notify.get("stale_delivery_minutes", 60))
                if _delay_min > _stale_limit:
                    self._mark_msg(msg, entry["id"], "stale_delivery")
                    return {"handled": False, "reason": "stale_delivery"}
            # 报警数据级去重（一报一题，V36）：同一订单/业务id 的重复报警归并进既有 run，
            # 不再开新分析——同一条报警数据只对应一次分析、一份报告；
            # 归并范围 = 分析中/已成功（running/success）且在去重窗内，上次分析失败的照常重新分析。
            # 窗口时长 notify.dedup_minutes（默认 240 分钟）可配。
            _oid = matcher.alert_oid_of(msg["text"])
            if _oid and not audit_parsed:
                from datetime import datetime as _dt, timedelta as _td, timezone as _tz
                _dedup_min = int(self.cfg.notify.get("dedup_minutes", 240))
                _cut = (_dt.now(_tz(_td(hours=8))) - _td(minutes=_dedup_min)).isoformat(timespec="seconds")
                _r = db.one("SELECT run_id, status FROM runs WHERE alert_oid=? AND started_at > ? "
                            "ORDER BY started_at DESC LIMIT 1", _oid, _cut)
                if _r and _r["status"] in ("running", "success"):
                    self._mark_msg(msg, entry["id"], "duplicate_alert", _r["run_id"])
                    db.audit("task", "alert_merged", msg["group"],
                             f"oid={_oid} 归并到既有报警数据 {_r['run_id']}({_r['status']})",
                             _r["run_id"])
                    return {"handled": False, "reason": "duplicate_alert",
                            "run_id": _r["run_id"], "merged": True}
            # 同报警去重（仅无业务id 的聚合型报警）：同家族+同预警时间已有分析 run 不重析；
            # 有业务id 的报警走上方报警数据级去重，同时间同家族但不同订单 = 不同报警数据不得误伤。
            # 与 oid 级去重同口径：只归并 running/success 的 run——上次分析失败
            # （failed/engine_unavailable）照常重新分析，否则失败 run 的重跑/重试
            # 会被自己的旧消息挡住
            if _at and not audit_parsed and not _oid:
                _fam = correlate.family_key(msg["text"])
                if _fam:
                    for _r in db.q(
                            "SELECT m.source_text FROM messages m "
                            "JOIN runs r ON m.run_id = r.run_id "
                            "WHERE r.status IN ('running','success') "
                            "ORDER BY m.received_at DESC LIMIT 100"):
                        _st = _r["source_text"] or ""
                        if (correlate.family_key(_st) == _fam
                                and correlate.alert_time_of(_st) == _at):
                            self._mark_msg(msg, entry["id"], "duplicate_alert")
                            return {"handled": False, "reason": "duplicate_alert"}
            # 报警数据身份进冷却维度：同订单快速重复报警互相抑制；不同订单互不误伤（各是各的报警数据）
            # 聚合窗口开启时 cooldown 在开批时判定（见下），窗口内报警进批不丢弃；
            # 用户显式重跑不受报警风暴抑制
            cd_key = f"{msg['group']}:{(parsed or {}).get('app') or ''}:{_oid or ''}"
            if (not msg.get("rerun")
                    and not (self._agg_minutes() > 0 and not audit_parsed)
                    and self.cooldowns.hit(cd_key)):
                self._mark_msg(msg, entry["id"], "cooldown")
                return {"handled": False, "reason": "cooldown"}
        elif msg["at_me"]:
            entry = authlist.find_read_entry(entries, msg["group"], True)
            if entry is None:
                # D1 拒因细分：群未配置@我采集（groups.yaml mode 不含 at_me）报
                # not_configured；配置了但读授权被收紧（auth_list 直改脱同步）报 unauthorized
                from .dingtalk import collect_of
                if collect_of(self.cfg.groups, msg["group"]) in ("at_me", "both"):
                    self._mark_msg(msg, rule="no_read_entry")
                    return {"handled": False, "reason": "no_read_entry"}
                self._mark_msg(msg, rule="not_configured")
                return {"handled": False, "reason": "not_configured"}
            if not any(k in msg["text"] for k in
                       ("分析", "报警", "审计", "订单", "traceId", "异常", "订正", "退票", "改签", "审查", "工单")):
                self.ding.reply(msg["group"],
                                "无法识别分析请求。支持用法：@我 + 报警内容 / 订单号 / traceId / 问题描述。")
                self._mark_msg(msg, entry["id"], "unrecognized")
                return {"handled": False, "reason": "at_me_unrecognized"}
            rule_hit = "at_me_direct"
            trigger, source = "dingtalk_at_me", "audit_group_at_me"
            if not msg.get("rerun") and self.cooldowns.hit(f"{msg['group']}:atme"):
                self._mark_msg(msg, entry["id"], "cooldown")
                return {"handled": False, "reason": "cooldown"}
        else:
            # 非授权群的非@消息：采集已落库（中枢可见），路由标记 no_match
            self._mark_msg(msg, rule="no_match")
            return {"handled": False, "reason": "no_match"}

        codes = [it["code"] for it in audit_parsed["items"]] if audit_parsed else []
        matched_sols = solmod.find_solutions_for_codes(self.cfg.solutions, codes)
        # D3 预判层（设计 §3.1）：路由后、分析前打粗标签；报警/审计命中即 execute
        pre_label, pre_reason = intentmod.pre_classify(msg["text"], parsed, audit_parsed)
        item = {"msg": msg, "entry": entry, "rule_hit": rule_hit, "trigger": trigger,
                "source": source, "parsed": parsed, "audit_parsed": audit_parsed,
                "audit_json": audit_json, "codes": codes, "matched_sols": matched_sols,
                "arrived_at": msg.get("arrived_at") or now(),
                "pre_intent": ({"type": pre_label, "reason": pre_reason}
                               if pre_label in ("consult", "execute") else None)}

        # 同群聚合窗口：同一「报警数据」（同订单/业务id）短窗内多条报警合并为一次分析、
        # 一条统一回复；不同报警数据（不同订单/不同家族）各开各批、各产独立 run/报告；
        # @我 与审计播报即时处理不聚合；no_aggregate（模拟注入）直通
        agg_min = self._agg_minutes()
        if (agg_min > 0 and trigger == "dingtalk_alert" and not audit_parsed
                and not msg.get("no_aggregate")):
            bkey = self._batch_key(msg["group"], msg["text"])
            b = self._batches.get(bkey)
            if b is None:
                # 开批冷却带报警数据维度：同订单重复报警互相抑制；不同订单/家族互不误伤
                _boid = matcher.alert_oid_of(msg["text"])
                cd_key = (f"{msg['group']}:{(parsed or {}).get('app') or ''}:oid:{_boid}"
                          if _boid else
                          f"{msg['group']}:{(parsed or {}).get('app') or ''}:"
                          f"{correlate.family_key(msg['text']) or 'misc'}")
                if self.cooldowns.hit(cd_key):
                    self._mark_msg(msg, entry["id"], "cooldown")
                    return {"handled": False, "reason": "cooldown"}
                b = {"items": []}
                self._batches[bkey] = b
            b["items"].append(item)
            if len(b["items"]) == 1:
                # 窗口从首条消息真实到达时刻折算剩余（V40 SLA）：排队耗时不吃窗口
                await self._schedule_flush(bkey, self._flush_delay_s(item["arrived_at"], agg_min))
            return {"handled": True, "batched": True, "batch_size": len(b["items"])}
        return await self._analyze_items([item], defer=defer)

    def _store_intent(self, run_id, ai_intent, pre):
        """D3 意图落库（设计 §3.1）：finalize_intent 统一收敛后写入 messages 意图列，
        返回收敛结果 dict（成功路径回写报告侧车用）。"""
        itype, ijson = intentmod.finalize_intent(
            ai_intent, (pre or {}).get("type"), (pre or {}).get("reason", ""))
        self.db.exec("UPDATE messages SET intent_type=?, intent_json=? WHERE run_id=?",
                     itype, ijson, run_id)
        return json.loads(ijson)

    def _find_playbook(self, text):
        """按报警签名查已沉淀分析方案（V40 SLA）：同规则（+同错误码）= 同类问题。"""
        sig = matcher.alert_signature(text)
        if not sig:
            return None
        row = self.db.one("SELECT * FROM analysis_playbooks WHERE signature=?", sig)
        return dict(row) if row else None

    def _render_playbook(self, pb):
        """沉淀方案注入引擎上下文：历史根因 + 已验证排查路径 + 复用要求。
        质量不降级：要求用本次报警的 trace/订单重新取证确认根因复现，
        发现差异立即放弃沉淀路径回到标准全面分析。"""
        def _jload(s, default):
            try:
                v = json.loads(s or "")
                return v if isinstance(v, type(default)) else default
            except Exception:
                return default
        ev = _jload(pb.get("evidence"), [])[:10]
        ans = _jload(pb.get("anomalies"), [])[:5]
        sk = _jload(pb.get("skills_used"), [])
        lines = [f"【沉淀分析方案（历史同类报警已验证，第{int(pb['hits'] or 0) + 1}次复用）】",
                 f"历史根因结论：{pb.get('conclusion') or '-'}"]
        if ans:
            lines.append(f"历史异常定级：{'；'.join(str(a) for a in ans if a)}")
        if ev:
            lines.append("历史已验证排查路径（优先复用，按序快速核验）：")
            lines.extend(f"{i}. {e.get('action')} → {e.get('finding')}"
                         for i, e in enumerate(ev, 1) if isinstance(e, dict))
        if sk:
            lines.append(f"历史使用 skill：{'、'.join(str(x) for x in sk if x)}")
        lines.append(
            "复用要求：用本次报警的 trace/订单按上述路径重新取证，确认历史根因是否复现——"
            "证据一致则按历史结论快速出报告（evidence 仍须给本次取证记录）；"
            "发现差异（错误码/链路/根因不同）时立即放弃沉淀路径，回到标准流程全面分析，"
            "并在 analysis 中注明与历史根因的差异点。")
        return "\n".join(lines)

    def _sediment_playbook(self, run_id, text, result, eng, ver):
        """分析方案沉淀（V40 SLA）：成功且结论确定的问题类分析自动把根因与已验证
        排查路径沉淀为方案。质量门禁：normal 结论不沉淀；归因待定/含不确定表述
        的结论不沉淀（不确定根因复用会误导取证）。同签名再沉淀以最新 run 覆盖，
        hits（复用计数）保留。"""
        if not result or result.get("normal"):
            return None
        concl = (result.get("conclusion") or "").strip()
        if (not concl or concl.startswith("【归因待定】")
                or any(m in concl for m in UNCERTAIN_MARKERS)):
            return None
        sig = matcher.alert_signature(text)
        if not sig:
            return None
        db = self.db
        rule_name, _, err_code = sig[len("rule:"):].partition("|err:")
        ev = json.dumps([{"action": e.get("action"), "finding": e.get("finding")}
                         for e in (result.get("evidence") or [])
                         if isinstance(e, dict)][:10], ensure_ascii=False)
        ans = json.dumps([a.get("summary") for a in (result.get("anomalies") or [])
                          if isinstance(a, dict)][:5], ensure_ascii=False)
        sk = json.dumps(result.get("skills_used") or [], ensure_ascii=False)
        row = db.one("SELECT 1 FROM analysis_playbooks WHERE signature=?", sig)
        if row:
            db.exec("UPDATE analysis_playbooks SET rule_name=?, err_code=?, conclusion=?, "
                    "summary=?, evidence=?, skills_used=?, anomalies=?, source_run_id=?, "
                    "engine=?, engine_version=?, updated_at=? WHERE signature=?",
                    rule_name, err_code or None, concl, result.get("summary", ""),
                    ev, sk, ans, run_id, eng, ver, now(), sig)
        else:
            db.insert("analysis_playbooks", signature=sig, rule_name=rule_name,
                      err_code=err_code or None, conclusion=concl,
                      summary=result.get("summary", ""), evidence=ev, skills_used=sk,
                      anomalies=ans, source_run_id=run_id, hits=0,
                      engine=eng, engine_version=ver,
                      created_at=now(), updated_at=now(), last_used_at=None)
        db.audit("task", "playbook_saved", sig, f"{run_id} 根因沉淀：{concl[:80]}", run_id)
        return sig

    async def _analyze_items(self, items, defer=False):
        """对 1 条或聚合批内多条报警执行一次分析：批内报警合并文本、共用一个 run、
        只产出一条统一回复。路由/落库/上下文组装在本段同步完成（守卫与去重判定
        保持串行有序）；引擎分析与回复由 _execute_analysis 执行——worker 路径
        defer=True 提交有界并发池立即返回，直调路径同步等待。"""
        db = self.db
        first = items[0]
        msg = first["msg"]
        trigger, source = first["trigger"], first["source"]
        parsed, audit_parsed = first["parsed"], first["audit_parsed"]
        codes, matched_sols = first["codes"], first["matched_sols"]
        batched = len(items) > 1
        identities = []
        if batched:
            parts = []
            for i, it in enumerate(items, 1):
                t = it["msg"]["text"]
                at = correlate.alert_time_of(t)
                rn = (parse_sunfire_alert(t) or {}).get("rule_name") or ""
                identities.append({"time": at, "rule": rn})
                parts.append(f"[第{i}/{len(items)}条报警] 预警时间 {at[5:] if at else '-'}"
                             f"｜规则 {rn or '未知'}\n{t}")
            text = "\n\n".join(parts)
        else:
            text = msg["text"]

        run_id = new_id("run")
        # D3：预判粗标签以批内第一条为准（合并文本共用一个 run/意图）
        pre = first.get("pre_intent") or {}
        # 报警数据身份随 run 落库（一报一题）：同订单后续重复报警按 alert_oid 归并
        db.insert("runs", run_id=run_id, task_id=first["entry"]["id"], trigger_type=trigger,
                  source=msg["group"], status="running", engine=None, engine_version=None,
                  started_at=now(), finished_at=None, report_path=None, error_msg=None,
                  source_text=text, alert_oid=matcher.alert_oid_of(text))
        for it in items:
            # 采集已落库的行只回写路由/分析结果（received_at 保留真实到达时刻）；
            # 直调 process 的合成消息由 _mark_msg 兜底补插（带会话字段）
            self._mark_msg(it["msg"], it["entry"]["id"], it["rule_hit"], run_id,
                           it["audit_json"])

        corr = correlate.build_context(db, text, codes, run_id=run_id)
        if corr:
            db.audit("task", "correlation_detected", msg["group"],
                     json.dumps({k: corr[k] for k in ("type_key", "count", "orders", "batch")},
                                ensure_ascii=False)[:300], run_id)
        ctx_text = text
        corr_ctx = correlate.render_context(corr)
        if corr_ctx:
            ctx_text = corr_ctx + "\n\n" + ctx_text
        sol_ctx = solmod.render_solution_context(matched_sols, self.cfg.workspace)
        if sol_ctx:
            ctx_text = sol_ctx + "\n\n" + ctx_text
        # 沉淀分析方案命中（V40 SLA）：同类报警优先复用历史已验证排查路径快速核验
        pb = self._find_playbook(text)
        pb_meta = None
        if pb:
            self.db.exec("UPDATE analysis_playbooks SET hits=hits+1, last_used_at=? "
                         "WHERE signature=?", now(), pb["signature"])
            pb_meta = {"signature": pb["signature"], "hits": int(pb["hits"] or 0) + 1,
                       "source_run": pb["source_run_id"]}
            self.db.audit("task", "playbook_reused", pb["signature"],
                          f"第{pb_meta['hits']}次复用（源 run {pb['source_run_id']}）", run_id)
            ctx_text = self._render_playbook(pb) + "\n\n" + ctx_text

        actx = {"run_id": run_id, "items": items, "msg": msg, "group": msg["group"],
                "trigger": trigger, "source": source, "parsed": parsed,
                "audit_parsed": audit_parsed, "codes": codes,
                "matched_sols": matched_sols, "batched": batched,
                "identities": identities, "text": text, "ctx_text": ctx_text,
                "corr": corr, "pre": pre, "pb": pb_meta}
        if defer:
            asyncio.ensure_future(self._execute_analysis(actx))
            return {"handled": True, "run_id": run_id, "deferred": True, "normal": None}
        return await self._execute_analysis(actx)

    def _analysis_gate(self):
        """引擎并发闸（V40 SLA，默认 2 路可配 notify.max_concurrent_analyses）。"""
        want = max(1, int(self.cfg.notify.get("max_concurrent_analyses", 2)))
        if self._analysis_sem is None or self._sem_size != want:
            self._analysis_sem = asyncio.Semaphore(want)
            self._sem_size = want
        return self._analysis_sem

    async def _execute_analysis(self, actx):
        """引擎分析+报告+回复（可并发段）：受有界信号量约束。defer 后台任务内的
        未捕获异常兜底记审计并把悬挂的 run 置 failed，不允许永远 running。"""
        async with self._analysis_gate():
            try:
                return await self._execute_analysis_inner(actx)
            except Exception as e:
                run_id = actx.get("run_id")
                self.db.audit("task", "process_error",
                              (actx.get("group") or "")[:50], str(e)[:200], run_id)
                row = (self.db.one("SELECT status FROM runs WHERE run_id=?", run_id)
                       if run_id else None)
                if row and row["status"] == "running":
                    self.db.update("runs", "run_id", run_id, status="failed",
                                   finished_at=now(), error_msg=str(e)[:500])
                return {"handled": True, "run_id": run_id, "status": "failed"}

    async def _execute_analysis_inner(self, actx):
        db = self.db
        msg = actx["msg"]
        run_id = actx["run_id"]
        trigger, source = actx["trigger"], actx["source"]
        parsed, audit_parsed = actx["parsed"], actx["audit_parsed"]
        codes, matched_sols = actx["codes"], actx["matched_sols"]
        batched, identities = actx["batched"], actx["identities"]
        text, ctx_text = actx["text"], actx["ctx_text"]
        corr, pre, pb, items = actx["corr"], actx["pre"], actx["pb"], actx["items"]
        try:
            result, eng, ver = await engine.analyze(
                self.cfg, db, {"text": ctx_text, "source": source,
                               "extra": {"group": msg["group"], "sender": msg["sender"],
                                         "alert": parsed,
                                         "audit_broadcast": audit_parsed,
                                         "alert_codes": codes,
                                         "correlation": corr,
                                         "pre_intent": pre or None,
                                         "matched_solutions": [
                                             {"code": x["code"], "write_gate": bool(x.get("enabled")),
                                              "write_entry_id": x.get("write_entry_id")}
                                             for x in matched_sols]}}, run_id)
        except engine.EngineUnavailable as e:
            # 引擎资源不可用（额度/限流/鉴权）：非分析失败，不写报告、不产报警，保留消息待重跑
            db.update("runs", "run_id", run_id, status="engine_unavailable",
                      finished_at=now(), error_msg=str(e)[:500])
            self._store_intent(run_id, None, pre)
            db.audit("engine", "engine_unavailable_run", msg["group"], str(e)[:300], run_id)
            self.notifier.toast(f"{msg['group']} 引擎资源不可用，可重试")
            return {"handled": False, "reason": "engine_unavailable", "run_id": run_id}
        except Exception as e:
            db.update("runs", "run_id", run_id, status="failed", finished_at=now(), error_msg=str(e))
            self._store_intent(run_id, None, pre)
            fail_result = {"normal": False,
                           "conclusion": f"AI 分析引擎执行失败，未产出结论。失败原因：{e}",
                           "anomalies": [{"severity": "P3", "summary": f"分析引擎执行失败：{e}"}],
                           "evidence": [{"action": "引擎调用", "finding": f"失败：{str(e)[:200]}"}]}
            try:
                reports.write_report(self.cfg, db, run_id, fail_result, msg["group"], "failed")
            except Exception:
                pass
            self.notifier.raise_alerts(run_id, msg["group"], fail_result["anomalies"])
            return {"handled": True, "run_id": run_id, "status": "failed"}

        # D3 统一收敛落库：AI 理解层优先（execute 需 confidence ≥ 0.8，Q2 精确性原则），
        # 收敛结果回写 result 使报告侧车与库内一致
        fin = self._store_intent(run_id, result.get("intent"), pre)
        result["intent"] = fin
        if pb:
            # 沉淀方案复用标注进报告侧车（V40 SLA），供事后审计快速核验的出处
            result["playbook"] = pb
        db.audit("intent", "classified", msg["group"],
                 f"type={fin['type']} conf={fin.get('confidence')} source={fin.get('source', 'ai')}",
                 run_id)
        if corr:
            result["correlation"] = corr
            if correlate.apply_batch_escalation(result, corr):
                db.audit("task", "batch_escalated", msg["group"],
                         f"{corr['count']}条同类/{len(corr['orders'])}订单，升级P2", run_id)
        if parsed and parsed.get("trace_id") and not result.get("evidence"):
            result.setdefault("evidence_warning",
                              "⚠️ 报警含 traceId 但引擎未产出日志取证，结论置信度不足；"
                              "建议在报警中心点\"重新分析\"补充要求。")
        if batched:
            result["batch_alerts"] = identities
        reports.write_report(self.cfg, db, run_id, result, msg["group"], eng)
        self._handle_suggestions(run_id, result, source, matched_sols, msg["group"])
        if result.get("normal"):
            db.update("runs", "run_id", run_id, status="success", finished_at=now(),
                      engine=eng, engine_version=ver)
            self.notifier.toast(f"{msg['group']} 分析正常 ✓")
            db.insert("alerts", alert_id=new_id("al"), run_id=run_id,
                      source_group=msg["group"], severity="OK",
                      summary=result.get("summary", ""), detail="",
                      status="no_problem", created_at=now(), acked_at=None,
                      ignore_until=None, reopen_at=None)
            recv_n = min(it["arrived_at"] for it in items) if batched else now()
            # 无问题结论同样先过 Reply Risk Gate：低风险场景（答疑/恢复）带 A 档证据时
            # 自动回复完整结论+依据；门禁未通过时回退到简短确认流程
            ctx_n = {"trigger": trigger, "at_me": trigger == "dingtalk_at_me",
                     "audit_parsed": audit_parsed,
                     "reply_target": msg.get("reply_target") or msg["group"]}
            g = self._gate_evaluate(msg["group"], result, run_id, text, recv_n, ctx_n)
            sent = False
            if g and g["gate"]["reply_decision"] == "auto_reply":
                md = self._identity_header(result, text, recv_n) + g["gate"]["reply_markdown"]
                certain, _why = self._certain_reply(result, md)
                if certain and self.ding.reply(msg["group"], md):
                    self.db.insert("auth_exec", entry_id=g["entry"]["id"], run_id=run_id,
                                   action_type="message_write", matched=1, reject_reason="",
                                   exec_result="replied", ts=now())
                    self.db.audit("dingtalk", "reply_auto", msg["group"],
                                  f"normal；{g['gate_brief']}", run_id)
                    sent = True
            if not sent:
                if trigger == "dingtalk_private":
                    # 私聊默认不自动回复：正常结论也生成草稿进待回复中心
                    md_n = self._build_normal_markdown(result, text, recv_n)
                    self.db.insert("auth_exec",
                                   entry_id=(g["entry"]["id"] if g else "dingtalk-write-reply"),
                                   run_id=run_id, action_type="message_write", matched=1,
                                   reject_reason="私聊默认不自动回复，请人工确认",
                                   exec_result="pending_reply", ts=now(),
                                   payload=json.dumps(
                                       {"group": msg["group"], "markdown": md_n,
                                        "reply_channel": "private",
                                        "reply_target": msg.get("reply_target") or "",
                                        "run_id": run_id, "alert_type": "private_qa",
                                        "summary": result.get("summary", ""), "anomalies": [],
                                        "gate": (g or {}).get("gate_meta", {})},
                                       ensure_ascii=False))
                    self.db.audit("dingtalk", "reply_pending", msg["group"],
                                  "private_normal", run_id)
                elif trigger == "dingtalk_at_me":
                    # PRD V5 #5 红线：@我结论授权前只呈现不发送——正常结论同样生成草稿
                    # （门禁 auto_reply 放行的场景仍按门禁发送，见上方 sent 分支）
                    md_n = self._build_normal_markdown(result, text, recv_n)
                    self.db.insert("auth_exec",
                                   entry_id=(g["entry"]["id"] if g else "dingtalk-write-reply"),
                                   run_id=run_id, action_type="message_write", matched=1,
                                   reject_reason="@我结论默认不自动发送，请人工确认",
                                   exec_result="pending_reply", ts=now(),
                                   payload=json.dumps(
                                       {"group": msg["group"], "markdown": md_n,
                                        "reply_channel": "group",
                                        "reply_target": msg.get("reply_target") or msg["group"],
                                        "run_id": run_id, "alert_type": "at_me_qa",
                                        "summary": result.get("summary", ""), "anomalies": [],
                                        "gate": (g or {}).get("gate_meta", {})},
                                       ensure_ascii=False))
                    self.db.audit("dingtalk", "reply_pending", msg["group"],
                                  "at_me_normal", run_id)
                else:
                    self._reply_normal(msg["group"], result, run_id, text, received_at=recv_n)
        else:
            db.update("runs", "run_id", run_id, status="success", finished_at=now(),
                      engine=eng, engine_version=ver)
            self.notifier.raise_alerts(run_id, msg["group"], result.get("anomalies", []))
            # 批回复的「采集」取批内最早到达时间（真实采集时刻），而非分析完成时刻
            recv = min(it["arrived_at"] for it in items) if batched else now()
            self._reply_if_allowed(msg["group"], result, run_id, text, received_at=recv,
                                   ctx={"trigger": trigger,
                                        "at_me": trigger == "dingtalk_at_me",
                                        "audit_parsed": audit_parsed,
                                        "reply_target": msg.get("reply_target") or msg["group"]})
        # 成功且结论确定的问题类分析自动沉淀方案（V40 SLA），供同类报警快速核验复用
        self._sediment_playbook(run_id, text, result, eng, ver)
        out = {"handled": True, "run_id": run_id, "normal": result.get("normal")}
        if batched:
            out["batch_size"] = len(items)
        return out

    def _reanalyze_prepare(self, orig_run_id, note):
        """同步准备：校验原 run、拼装重分析文本、落 run 记录。返回 (run_id, ctx) 或 None。"""
        db = self.db
        run0 = db.one("SELECT * FROM runs WHERE run_id=?", orig_run_id)
        if not run0:
            return None
        base_text = run0["source_text"] or ""
        text = (base_text + "\n\n【上一次分析结论】用户认为不准确。"
                + f"\n【用户补充输入】{note}\n请结合用户输入重新取证分析。")
        audit_parsed = None
        m0 = db.one("SELECT parsed_json FROM messages WHERE run_id=?", orig_run_id)
        if m0 and m0["parsed_json"]:
            try:
                audit_parsed = json.loads(m0["parsed_json"])
            except Exception:
                audit_parsed = None
        codes = [it["code"] for it in audit_parsed["items"]] if audit_parsed else []
        matched_sols = solmod.find_solutions_for_codes(self.cfg.solutions, codes)
        sol_ctx = solmod.render_solution_context(matched_sols, self.cfg.workspace)
        if sol_ctx:
            text = sol_ctx + "\n\n" + text
        run_id = new_id("run")
        db.insert("runs", run_id=run_id, task_id=run0["task_id"],
                  trigger_type="reanalyze", source=run0["source"], status="running",
                  engine=None, engine_version=None, started_at=now(),
                  finished_at=None, report_path=None, error_msg=None,
                  source_text=text, alert_oid=matcher.alert_oid_of(base_text))
        return run_id, {"run0": run0, "m0": m0, "text": text, "note": note,
                        "audit_parsed": audit_parsed, "codes": codes,
                        "matched_sols": matched_sols}

    async def _reanalyze_execute(self, run_id, ctx):
        """后台执行重分析：与客户端连接解耦，断开也不中断。"""
        db = self.db
        run0, m0, text, note = ctx["run0"], ctx["m0"], ctx["text"], ctx["note"]
        audit_parsed, codes, matched_sols = ctx["audit_parsed"], ctx["codes"], ctx["matched_sols"]
        orig_run_id = run0["run_id"]
        try:
            result, eng, ver = await engine.analyze(
                self.cfg, db, {"text": text, "source": "reanalyze",
                               "extra": {"previous_run": orig_run_id, "user_note": note,
                                         "audit_broadcast": audit_parsed, "alert_codes": codes}},
                run_id)
        except engine.EngineUnavailable as e:
            db.update("runs", "run_id", run_id, status="engine_unavailable",
                      finished_at=now(), error_msg=str(e)[:500])
            db.audit("engine", "engine_unavailable_run", run0["source"], str(e)[:300], run_id)
            return
        except Exception as e:
            db.update("runs", "run_id", run_id, status="failed",
                      finished_at=now(), error_msg=str(e))
            return
        reports.write_report(self.cfg, db, run_id, result, run0["source"], eng)
        db.conn.execute("UPDATE alerts SET status='reanalyzed' "
                        "WHERE run_id=? AND status IN ('pending','no_problem')",
                        (orig_run_id,))
        db.conn.commit()
        if result.get("normal"):
            db.update("runs", "run_id", run_id, status="success",
                      finished_at=now(), engine=eng, engine_version=ver)
            db.insert("alerts", alert_id=new_id("al"), run_id=run_id,
                      source_group=run0["source"], severity="OK",
                      summary=result.get("summary", ""), detail="",
                      status="no_problem", created_at=now(), acked_at=None,
                      ignore_until=None, reopen_at=None)
            self.notifier.toast(f"重新分析完成：正常 ✓")
        else:
            db.update("runs", "run_id", run_id, status="success",
                      finished_at=now(), engine=eng, engine_version=ver)
            grp = None
            src_type = "monitor_alert"
            if m0:
                row = db.one("SELECT group_name, parsed_json FROM messages WHERE run_id=?",
                             orig_run_id)
                if row:
                    grp = row["group_name"]
                    if row["parsed_json"]:
                        try:
                            pj = json.loads(row["parsed_json"])
                            if pj.get("kind") == "audit_broadcast":
                                src_type = "audit_broadcast"
                        except Exception:
                            pass
            if src_type == "monitor_alert" and run0["trigger_type"] == "dingtalk_at_me":
                src_type = "audit_group_at_me"
            self._handle_suggestions(run_id, result, src_type, matched_sols, grp)
            self.notifier.raise_alerts(run_id, run0["source"], result.get("anomalies", []))
            self._reply_if_allowed(run0["source"], result, run_id, run0["source_text"] or "",
                                   received_at=now())
        db.audit("task", "reanalyze", orig_run_id, note[:200], run_id)

    async def reanalyze(self, orig_run_id, note):
        """用户认为分析不准时，携带用户输入重新触发分析（同步等待完成，供测试/内部调用）。"""
        prep = self._reanalyze_prepare(orig_run_id, note)
        if not prep:
            return None
        run_id, ctx = prep
        await self._reanalyze_execute(run_id, ctx)
        return run_id

    async def rerun(self, run_id):
        """引擎资源不可用后的一键重跑：按原始消息语义重新分析（非「结论不准」的补充分析）。"""
        db = self.db
        run0 = db.one("SELECT * FROM runs WHERE run_id=?", run_id)
        if not run0:
            return None
        m0 = db.one("SELECT * FROM messages WHERE run_id=?", run_id)
        text = (m0["source_text"] if m0 and m0["source_text"] else run0["source_text"]) or ""
        if not text.strip():
            return None
        msg = {"msg_id": f"rerun-{run_id}-{new_id('m')}",
               "group": (m0["group_name"] if m0 else run0["source"]) or "",
               "sender": (m0["sender"] if m0 else "rerun") or "rerun",
               "text": text,
               # 重跑是用户显式动作，不受「非@我静默」门禁约束；
               # 原始报警时间必然已过时效守卫阈值，跳过迟到/回填降噪与聚合窗口立即分析
               "at_me": True, "rerun": True, "no_aggregate": True}
        db.audit("task", "rerun_submitted", msg["group"], f"from {run_id}", run_id)
        return await self.process(msg)

    def manual_trigger_solution(self, code, params, group):
        """报警中心手动触发某告警码的解决方案：直接按方案 actions 生成执行计划
        （pending_confirm），不重跑分析引擎。params 提供写动作所需参数，
        fixed_params 仍由配置强指定覆盖。四层门禁与计划化执行逻辑复用
        _handle_suggestions，真实执行仍须在二次确认页手动触发。"""
        sols = solmod.load_solutions(self.cfg.workspace)
        sol = solmod.get_solution(sols, code)
        if sol is None:
            return {"error": f"告警码 {code} 无对应解决方案"}
        if self.cfg.agent.get("writes_disabled", False):
            return {"error": "写操作紧急开关已开启，禁止触发"}
        if not sol.get("enabled"):
            return {"error": "方案写门禁未开启，请先在方案库开启该方案门禁"}
        params = params or {}
        suggestions = []
        for a in solmod.write_actions(sol):
            p = dict(params)
            fixed = a.get("fixed_params") or {}
            if isinstance(fixed, dict):
                p.update(fixed)
            suggestions.append({"app": a.get("app"), "feature": a.get("feature"),
                                "action_type": "data_correction", "params": p})
        db = self.db
        run_id = new_id("run")
        db.insert("runs", run_id=run_id, task_id="", trigger_type="manual_solution",
                  source=group or "", status="success", engine=None, engine_version=None,
                  started_at=now(), finished_at=now(), report_path=None, error_msg=None,
                  source_text=f"手动触发解决方案 {code}")
        result = {"normal": False, "summary": f"手动触发解决方案 {code}",
                  "anomalies": [], "suggestions": suggestions}
        self._handle_suggestions(run_id, result, "audit_broadcast", [sol], group)
        steps = db.q("SELECT id, entry_id, exec_result FROM auth_exec "
                     "WHERE run_id=? ORDER BY id", run_id)
        db.audit("task", "manual_trigger_solution", code,
                 json.dumps(params, ensure_ascii=False)[:200], run_id)
        return {"ok": True, "run_id": run_id,
                "steps": [{"id": s["id"], "entry": s["entry_id"],
                           "result": s["exec_result"]} for s in steps]}

    def _identity_header(self, result, source_text="", received_at=""):
        """回复卡片头部：报警身份（规则名/预警时间/采集时间/app），聚合批按规则计数收敛。"""
        md = "**LocalAgent 分析结论（仅供参考）**\n"
        parsed = parse_sunfire_alert(source_text) if source_text else None
        ba = result.get("batch_alerts") or []
        if ba:
            groups = {}
            for x in ba:
                groups.setdefault(x.get("rule") or "报警", []).append(x.get("time") or "")
            segs = []
            for rule, times in groups.items():
                ts = sorted(t for t in times if t)
                if len(ts) >= 2 and ts[0] != ts[-1]:
                    rng = f"（{ts[0][5:]}~{ts[-1][5:]}）"
                elif ts:
                    rng = f"（{ts[0][5:]}）"
                else:
                    rng = ""
                segs.append(f"{rule} {len(times)}次{rng}")
            desc = "；".join(segs)
            if len(desc) > 200:
                desc = "；".join(segs[:3]) + f" 等{len(ba)}条"
            line = f"> 聚合分析 {len(ba)} 条报警：{desc}"
            if parsed and parsed.get("app"):
                line += f"｜{parsed['app']}"
            md += line + "\n"
            if received_at:
                md += f"> 采集 {received_at[5:16].replace('T', ' ')}\n"
        else:
            at = correlate.alert_time_of(source_text) if source_text else ""
            if parsed and parsed.get("rule_name"):
                line = f"> 报警：{parsed['rule_name']}"
                if parsed.get("app"):
                    line += f"｜{parsed['app']}"
                md += line + "\n"
            t_parts = []
            if at:
                t_parts.append(f"预警时间 {at[5:]}")
            if received_at:
                t_parts.append(f"采集 {received_at[5:16].replace('T', ' ')}")
            if t_parts:
                md += "> " + "｜".join(t_parts) + "\n"
        return md

    def _build_reply_markdown(self, result, source_text="", received_at=""):
        """异常结论回复卡片：身份头 + summary + 异常明细；全文单行距不留空行；
        历史关联统计条目标注 [历史关联]。"""
        md = self._identity_header(result, source_text, received_at)
        md += result.get("summary", "")
        for a in result.get("anomalies", []):
            s = (a.get("summary") or "").strip()
            if any(k in s for k in HISTORY_MARKERS) and not s.startswith("[历史关联]"):
                s = "[历史关联] " + s
            md += f"\n- [{a.get('severity')}] {s}"
        return md

    def _build_normal_markdown(self, result, source_text="", received_at=""):
        """无问题结论的简短确认回复：身份头 + 已确认…无需处理。"""
        md = self._identity_header(result, source_text, received_at)
        md += f"已确认：{result.get('summary', '无异常')}，无需处理"
        return md

    @staticmethod
    def _certain_reply(result, md):
        """自动回复确定性门禁：结论必须以【外部域问题】/【域内问题】开头，
        且全文不含不确定表述；否则禁止自动回复（转人工审核）。"""
        concl = (result.get("conclusion") or "").strip()
        if not (concl.startswith("【外部域问题】") or concl.startswith("【域内问题】")):
            return False, "结论未以【外部域问题】/【域内问题】开头"
        text = concl + "\n" + md
        hit = next((m for m in UNCERTAIN_MARKERS if m in text), None)
        if hit:
            return False, f"结论含不确定表述「{hit}」"
        return True, ""

    def _group_auto_reply(self, group_name, alert_type=None):
        """仅白名单类型放行自动回复；unclassified 与未配置类型一律转人工。"""
        for g in self.cfg.groups:
            if g.get("name") == group_name:
                types = g.get("auto_reply_types") or []
                return bool(alert_type) and alert_type in types
        return False

    def _patch_report_meta(self, run_id, meta):
        """把回复决策写回报告 JSON 侧车（reply_decision/reply_reason/risk_markers 等）。"""
        r = self.db.one("SELECT report_path FROM runs WHERE run_id=?", run_id)
        path = r["report_path"] if r else None
        if not path:
            return
        p = os.path.join(self.cfg.workspace, path[:-3] + ".json")
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            data.update(meta)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
        except Exception:
            pass

    # 私聊工作咨询路由关键词：命中任一即进入分析，否则仅记录不分析
    PRIVATE_WORK_KW = ("订单", "改签", "退票", "验价", "验座", "询价", "生单", "出票",
                       "报警", "审计", "traceId", "eagleEye", "异常", "失败", "分析",
                       "帮我", "查一下", "咨询", "工单", "排查", "资损", "金额", "退款")

    async def _process_private(self, msg, defer=False):
        """私聊消息路由：工作咨询生成分析与回复草稿（默认不自动回复）；无关聊天仅记录。"""
        db = self.db
        text = msg.get("text") or ""
        if not any(k in text for k in self.PRIVATE_WORK_KW):
            self._mark_msg(msg, "private-direct", "private_irrelevant")
            db.audit("dingtalk", "private_irrelevant", msg["group"], text[:80], None)
            return {"handled": False, "reason": "private_irrelevant"}
        # 消息与 run 统一由 _analyze_items 落库（带私聊会话字段），
        # 此处不预插入：避免出现双 run（消息指向孤儿 running run、草稿挂在分析 run）
        db.audit("dingtalk", "private_matched", msg["group"], text[:80], None)
        pre_label, pre_reason = intentmod.pre_classify(text)
        item = {"msg": msg, "entry": {"id": "private-direct"}, "rule_hit": "private_direct",
                "trigger": "dingtalk_private", "source": "private_qa", "parsed": None,
                "audit_parsed": None, "audit_json": None, "codes": [], "matched_sols": [],
                "arrived_at": msg.get("arrived_at") or now(),
                "pre_intent": ({"type": pre_label, "reason": pre_reason}
                               if pre_label in ("consult", "execute") else None)}
        return await self._analyze_items([item], defer=defer)

    def _gate_evaluate(self, group, result, run_id, source_text="", received_at="", ctx=None):
        """Reply Risk Gate 评估：校验写条目、计算外层放行、执行门禁决策并回写 result/报告。
        返回 {gate, entry, gate_meta, type_tag, gate_brief}；不可回复场景返回 None。"""
        from . import correlate as corrmod
        from . import reply_policy as rp
        key = corrmod.family_key(source_text)
        alert_type = key.split(":", 1)[1] if key and key.startswith("kw:") else None
        if not self.cfg.dingtalk.get("reply_enabled", True):
            self.db.audit("dingtalk", "reply_skipped", group, "reply_enabled=false")
            return None
        is_private = (ctx or {}).get("trigger") == "dingtalk_private"
        entry = authlist.find_entry(self.cfg.auth_entries, "dingtalk", "write", "回复分析结论到值班群")
        if entry is None or (not is_private
                             and group not in entry.get("constraints", {}).get("groups", [])):
            self.db.insert("auth_exec", entry_id="dingtalk-write-reply", run_id=run_id,
                           action_type="message_write", matched=0,
                           reject_reason="no enabled entry or group not allowed",
                           exec_result="skipped", ts=now())
            return None
        policy = getattr(self.cfg, "reply_policy", None) or rp.default_policy()
        if is_private:
            group_auto = False  # 私聊默认永不自动回复，一律进待回复中心
        else:
            group_auto = self._group_auto_reply(group, alert_type)
            # 无家族关键词的低风险场景（监控恢复/答疑/历史重复）：群已配置自动回复白名单
            # 即视为外层放行，仍须通过门禁全部硬规则（A 档证据/风险标记/场景白名单）
            if not group_auto:
                scenario_pre = rp.classify_scenario(result, source_text, ctx or {})
                allowed_scn = (policy.get("auto_reply", {}) or {}).get(
                    "allowed_scenarios", [rp.SCN_LOW_RISK_QA, rp.SCN_MONITOR_RECOVERED,
                                          rp.SCN_HISTORY_DUPLICATE])
                if scenario_pre in allowed_scn and any(
                        g.get("name") == group and (g.get("auto_reply_types") or [])
                        for g in self.cfg.groups):
                    group_auto = True
        gate = rp.decide(policy, result, source_text, ctx=ctx or {},
                         group_auto=group_auto, reply_enabled=True)
        # 决策回写 result 与报告 JSON，保证每次处理可回溯
        result["scenario_type"] = gate["scenario_type"]
        result["risk_markers"] = gate["risk_markers"]
        result["reply_decision"] = gate["reply_decision"]
        result["reply_reason"] = gate["reply_reason"]
        result["evidence"] = gate["evidence"]
        gate_meta = {"scenario_type": gate["scenario_type"],
                     "risk_markers": gate["risk_markers"],
                     "evidence_grade": gate["evidence_grade"],
                     "reply_decision": gate["reply_decision"],
                     "reply_reason": gate["reply_reason"],
                     "source_type": (ctx or {}).get("trigger") or ""}
        self._patch_report_meta(run_id, gate_meta)
        gate_brief = (f"gate={gate['reply_decision']}"
                      f"（{gate['reply_reason']}；markers={','.join(gate['risk_markers']) or '无'}）")
        return {"gate": gate, "entry": entry, "gate_meta": gate_meta,
                "type_tag": alert_type or "unclassified", "gate_brief": gate_brief,
                "is_private": is_private,
                "reply_target": (ctx or {}).get("reply_target") or group}

    def _reply_if_allowed(self, group, result, run_id, source_text="", received_at="", ctx=None):
        """结论回复统一经 Reply Risk Gate：群级 auto_reply 只是外层放行条件，不能绕过门禁。"""
        g = self._gate_evaluate(group, result, run_id, source_text, received_at, ctx)
        if g is None:
            return
        gate, entry = g["gate"], g["entry"]
        type_tag, gate_brief, gate_meta = g["type_tag"], g["gate_brief"], g["gate_meta"]
        reply_channel = "private" if g["is_private"] else "group"
        reply_target = g["reply_target"]

        if gate["reply_decision"] == "no_reply":
            self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                           action_type="message_write", matched=1,
                           reject_reason=f"no_reply：{gate['reply_reason']}",
                           exec_result="skipped", ts=now())
            self.db.audit("dingtalk", "reply_no_reply", group, gate_brief, run_id)
            return

        if gate["reply_decision"] == "auto_reply":
            md = self._identity_header(result, source_text, received_at) + gate["reply_markdown"]
            certain, why = self._certain_reply(result, md)
            if certain and self.ding.reply(group, md):
                self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                               action_type="message_write", matched=1, reject_reason="",
                               exec_result="replied", ts=now())
                self.db.audit("dingtalk", "reply_auto", group,
                              f"alert_type={type_tag}；{gate_brief}", run_id)
                return
            if not certain:
                reason = f"门禁通过但确定性门禁拦截：{why}"
                self.db.audit("dingtalk", "reply_auto_blocked", group, reason, run_id)
            else:
                reason = "门禁通过但自动发送失败转人工"
                self.db.audit("dingtalk", "reply_auto_failed", group,
                              f"alert_type={type_tag}", run_id)
            self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                           action_type="message_write", matched=1,
                           reject_reason=f"自动回复被拦截：{reason}，请人工审核",
                           exec_result="pending_reply", ts=now(),
                           payload=json.dumps({"group": group,
                                               "reply_channel": reply_channel,
                                               "reply_target": reply_target,
                                               "markdown": self._build_reply_markdown(
                                                   result, source_text, received_at),
                                               "run_id": run_id, "alert_type": type_tag,
                                               "summary": result.get("summary", ""),
                                               "anomalies": result.get("anomalies", []),
                                               "gate": gate_meta}, ensure_ascii=False))
            return

        # pending_confirm：生成待确认草稿，payload 带门禁结果与拦截原因
        md_rich = self._build_reply_markdown(result, source_text, received_at)
        self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                       action_type="message_write", matched=1,
                       reject_reason=f"awaiting manual send (alert_type={type_tag})；"
                                     f"{gate['reply_reason']}",
                       exec_result="pending_reply", ts=now(),
                       payload=json.dumps({"group": group, "markdown": md_rich,
                                           "reply_channel": reply_channel,
                                           "reply_target": reply_target,
                                           "run_id": run_id, "alert_type": type_tag,
                                           "summary": result.get("summary", ""),
                                           "anomalies": result.get("anomalies", []),
                                           "gate": gate_meta}, ensure_ascii=False))
        self.db.audit("dingtalk", "reply_pending", group,
                      f"alert_type={type_tag}；{gate_brief}", run_id)

    def _reply_normal(self, group, result, run_id, source_text="", received_at=""):
        """无问题结论自动回群简短确认（reply_on_normal 开关，默认开）；
        发送失败转 pending_reply 供人工补发。"""
        if not self.cfg.dingtalk.get("reply_enabled", True):
            return
        if not self.cfg.dingtalk.get("reply_on_normal", True):
            self.db.audit("dingtalk", "reply_normal_skipped", group, "reply_on_normal=false", run_id)
            return
        # 资损/写操作/归因类场景即使是"无问题"结论也不自动确认，保留人工视角
        from . import reply_policy as rp
        markers = rp.detect_risk_markers(result, source_text, {})
        blocked = {"has_amount", "has_audit_loss_risk", "needs_write",
                   "needs_external_attribution"} & set(markers)
        if blocked:
            self.db.audit("dingtalk", "reply_normal_blocked", group,
                          ",".join(sorted(blocked)), run_id)
            return
        entry = authlist.find_entry(self.cfg.auth_entries, "dingtalk", "write", "回复分析结论到值班群")
        if entry is None or group not in entry.get("constraints", {}).get("groups", []):
            self.db.insert("auth_exec", entry_id="dingtalk-write-reply", run_id=run_id,
                           action_type="message_write", matched=0,
                           reject_reason="no enabled entry or group not allowed",
                           exec_result="skipped", ts=now())
            return
        md = self._build_normal_markdown(result, source_text, received_at)
        if self.ding.reply(group, md):
            self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                           action_type="message_write", matched=1, reject_reason="",
                           exec_result="replied", ts=now())
            self.db.audit("dingtalk", "reply_auto_normal", group, "", run_id)
            return
        self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                       action_type="message_write", matched=1,
                       reject_reason="awaiting manual send (normal confirm)",
                       exec_result="pending_reply", ts=now(),
                       payload=json.dumps({"group": group, "markdown": md,
                                           "run_id": run_id, "alert_type": "normal",
                                           "summary": result.get("summary", ""),
                                           "anomalies": []}, ensure_ascii=False))
        self.db.audit("dingtalk", "reply_normal_failed", group, "自动发送失败转人工", run_id)

    def send_reply(self, exec_id):
        """手动发送待回复；返回 (run_id, ok)。发送失败保持 pending_reply 可重试。"""
        row = self.db.one("SELECT * FROM auth_exec WHERE id=? AND exec_result='pending_reply'",
                          exec_id)
        if not row:
            return None
        payload = json.loads(row["payload"])
        group = payload["group"]
        md = payload["markdown"]
        if payload.get("reply_channel") == "private":
            ok = bool(self.ding.reply_private(payload.get("reply_target") or "", md))
        else:
            ok = bool(self.ding.reply(group, md))
        if ok:
            self.db.update("auth_exec", "id", exec_id,
                           exec_result="replied", reject_reason="")
            self.db.audit("dingtalk", "reply_sent_manual", group, "", row["run_id"])
        else:
            # 发送期间可能已被批量忽略；失败不能把已丢弃草稿恢复为待回复。
            self.db.exec("UPDATE auth_exec SET reject_reason=? "
                         "WHERE id=? AND exec_result='pending_reply'",
                         "发送失败：消息未投递到钉群，可重试（详见 reply_failed 审计）", exec_id)
            self.db.audit("dingtalk", "send_manual_failed", group, "", row["run_id"])
        return row["run_id"], ok

    def reject_reply(self, exec_id):
        row = self.db.one("SELECT * FROM auth_exec WHERE id=? AND exec_result='pending_reply'",
                          exec_id)
        if not row:
            return None
        self.db.update("auth_exec", "id", exec_id,
                       exec_result="rejected", reject_reason="user discarded")
        self.db.audit("dingtalk", "reply_rejected", "", "", row["run_id"])
        return row["run_id"]

    def reject_all_replies(self):
        """丢弃全部待回复草稿，保留内容和记录，不执行发送。"""
        count = self.db.exec("UPDATE auth_exec SET exec_result='rejected', "
                             "reject_reason='user bulk ignored' WHERE exec_result='pending_reply'")
        self.db.audit("dingtalk", "replies_ignored_all", "", f"count={count}")
        return count

    def _handle_suggestions(self, run_id, result, source, solutions=None, group=None):
        writes_disabled = bool(self.cfg.agent.get("writes_disabled", False))
        executed = False  # 单次任务最多执行 1 次写操作
        suggestions = result.get("suggestions", [])
        planned_features = set()
        planned_entry_ids = set()

        # 门禁开启的方案：严格按 actions 配置顺序生成执行计划（Agent 不决定动作与顺序）
        for sol in solutions or []:
            if writes_disabled or not sol.get("enabled"):
                continue
            plan = solmod.build_execution_plan(sol, suggestions)
            plan_id = f"{run_id}:{sol.get('code')}"
            for step in plan:
                if step.get("missing"):
                    self.db.insert("auth_exec", entry_id=step.get("entry_id") or sol.get("code"),
                                   run_id=run_id, action_type=step["type"], matched=0,
                                   reject_reason=f"计划第{step['step_no']}步缺少参数 {step['missing']}，计划截断",
                                   exec_result="suggested", ts=now())
                    self.db.audit("auth", "plan_step_missing_params", sol.get("code"),
                                  str(step["missing"]), run_id)
                    break
                if step["type"] == "ateye_write":
                    planned_features.add(step.get("feature") or "")
                    if step.get("entry_id"):
                        planned_entry_ids.add(step["entry_id"])
                    entry = next((e for e in self.cfg.auth_entries
                                  if e.get("id") == step.get("entry_id") and e.get("enabled")), None)
                    if entry is None:
                        self.db.insert("auth_exec", entry_id=str(step.get("entry_id")),
                                       run_id=run_id, action_type=step["type"], matched=0,
                                       reject_reason=f"计划第{step['step_no']}步授权条目缺失或停用，计划截断",
                                       exec_result="suggested", ts=now())
                        self.db.audit("auth", "plan_step_no_entry", str(step.get("entry_id")), "", run_id)
                        break
                    ctx = {"alert": {"type": "AUDIT", "source": source},
                           "params": step.get("params", {}), "analysis": {"source": source}}
                    ok, reason = authlist.check_write(self.db, entry, ctx)
                    if not ok:
                        self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                                       action_type=step["type"], matched=0,
                                       reject_reason=f"计划第{step['step_no']}步校验失败: {reason}，计划截断",
                                       exec_result="suggested", ts=now())
                        self.db.audit("auth", "plan_step_rejected", entry["id"], reason, run_id)
                        break
                    self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                                   action_type=step["type"], matched=1,
                                   reject_reason=f"plan {sol.get('code')} 第{step['step_no']}步",
                                   exec_result="pending_confirm", ts=now(),
                                   payload=json.dumps({"plan_id": plan_id, "step_no": step["step_no"],
                                                       "step_type": "write", "step_name": step["name"],
                                                       "suggestion": {"app": entry.get("app"),
                                                                      "feature": step.get("feature"),
                                                                      "params": step.get("params", {})},
                                                       "entry_id": entry["id"]}, ensure_ascii=False))
                    self.db.audit("auth", "plan_step_pending_confirm", entry["id"],
                                  f"{sol.get('code')} step{step['step_no']}", run_id)
                elif step["type"] == "dingtalk_reply" and group:
                    md = self._build_reply_markdown(result)
                    self.db.insert("auth_exec", entry_id="dingtalk-write-reply", run_id=run_id,
                                   action_type="message_write", matched=1,
                                   reject_reason=f"plan {sol.get('code')} 第{step['step_no']}步",
                                   exec_result="pending_confirm", ts=now(),
                                   payload=json.dumps({"plan_id": plan_id, "step_no": step["step_no"],
                                                       "step_type": "dingtalk_reply",
                                                       "step_name": step["name"],
                                                       "group": group, "markdown": md},
                                                      ensure_ascii=False))
                    self.db.audit("auth", "plan_step_pending_confirm", "dingtalk-write-reply",
                                  f"{sol.get('code')} step{step['step_no']}", run_id)

        for s in suggestions:
            if not isinstance(s, dict):
                s = {"app": None, "feature": str(s), "action_type": "data_correction", "params": {}}
            if s.get("feature") in planned_features:
                continue  # 已由执行计划接管，严格按配置执行
            entry = authlist.find_entry(self.cfg.auth_entries, s.get("app"), "write", s.get("feature"))
            if entry is not None and entry["id"] in planned_entry_ids:
                continue  # 同一授权条目已由执行计划接管
            ctx = {"alert": {"type": "REFUND_FEE_MISMATCH" if "金额" in s.get("feature", "") else "AUDIT",
                             "source": source},
                   "diff_amount": 45, "params": s.get("params", {}),
                   "analysis": {"source": source}}
            if writes_disabled:
                self.db.insert("auth_exec", entry_id=(entry or {}).get("id", f"{s.get('app')}/{s.get('feature')}"),
                               run_id=run_id, action_type=s.get("action_type"), matched=0,
                               reject_reason="writes_disabled 紧急开关已开启", exec_result="suggested", ts=now())
                self.db.audit("auth", "write_blocked_by_switch", s.get("app"), s.get("feature"), run_id)
                continue
            if entry is None:
                self.db.insert("auth_exec", entry_id=f"{s.get('app')}/{s.get('feature')}",
                               run_id=run_id, action_type=s.get("action_type"), matched=0,
                               reject_reason="no matching auth entry → suggest only",
                               exec_result="suggested", ts=now())
                self.db.audit("auth", "write_suggested", s.get("app"), json.dumps(s, ensure_ascii=False), run_id)
                continue
            gate_sol = solmod.find_gate_for_entry(solutions or [], entry["id"])
            if gate_sol and not gate_sol.get("enabled", False):
                self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                               action_type=s.get("action_type"), matched=0,
                               reject_reason=f"solution gate closed: 方案 {gate_sol['code']} 写操作门禁未开启",
                               exec_result="suggested", ts=now())
                self.db.audit("auth", "write_blocked_by_solution_gate", entry["id"],
                              gate_sol["code"], run_id)
                continue
            ok, reason = authlist.check_write(self.db, entry, ctx)
            if not ok:
                self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                               action_type=s.get("action_type"), matched=0,
                               reject_reason=reason, exec_result="suggested", ts=now())
                self.db.audit("auth", "write_rejected", entry["id"], reason, run_id)
                continue
            if authlist.write_requires_confirm(entry):
                self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                               action_type=s.get("action_type"), matched=1,
                               reject_reason="awaiting manual confirm"
                               + (" (online env)" if entry.get("env") == "online" else ""),
                               exec_result="pending_confirm", ts=now(),
                               payload=json.dumps({"suggestion": s, "entry_id": entry["id"]},
                                                  ensure_ascii=False))
                self.db.audit("auth", "write_pending_confirm", entry["id"], "", run_id)
                continue
            if executed:
                self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                               action_type=s.get("action_type"), matched=1,
                               reject_reason="single-run write limit reached",
                               exec_result="suggested", ts=now())
                self.db.audit("auth", "write_limit_suggested", entry["id"], "", run_id)
                continue
            ok, detail = authlist.execute_write(entry, s.get("params", {}))
            executed = True
            self.db.insert("auth_exec", entry_id=entry["id"], run_id=run_id,
                           action_type=s.get("action_type"), matched=1,
                           reject_reason="" if ok else detail[:200],
                           exec_result="executed" if ok else "failed", ts=now())
            self.db.audit("auth", "write_executed" if ok else "write_failed", entry["id"],
                          detail[:300], run_id)
            if not ok and entry.get("disableOnFailure"):
                authlist.disable_entry(self.cfg.workspace, entry["id"])
                self.db.audit("auth", "entry_auto_disabled", entry["id"], "disableOnFailure", run_id)
                self._reload_cfg()

    def _reload_cfg(self):
        from .config import Config
        self.cfg = Config()
