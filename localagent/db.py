import sqlite3
import threading
import uuid
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, task_id TEXT, trigger_type TEXT, source TEXT,
  status TEXT, engine TEXT, engine_version TEXT,
  started_at TEXT, finished_at TEXT, report_path TEXT, error_msg TEXT,
  source_text TEXT);
CREATE TABLE IF NOT EXISTS alerts (
  alert_id TEXT PRIMARY KEY, run_id TEXT, source_group TEXT, severity TEXT,
  summary TEXT, detail TEXT, status TEXT, created_at TEXT, acked_at TEXT,
  ignore_until TEXT, reopen_at TEXT);
CREATE TABLE IF NOT EXISTS messages (
  msg_id TEXT PRIMARY KEY, group_name TEXT, sender TEXT, received_at TEXT,
  matched_entry_id TEXT, matched_rule TEXT, run_id TEXT);
CREATE TABLE IF NOT EXISTS audit_logs (
  log_id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, category TEXT,
  action TEXT, target TEXT, detail TEXT, run_id TEXT);
CREATE TABLE IF NOT EXISTS auth_exec (
  id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id TEXT, run_id TEXT,
  action_type TEXT, matched INTEGER, reject_reason TEXT, exec_result TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS reports_meta (
  report_id TEXT PRIMARY KEY, run_id TEXT, title TEXT, file_path TEXT,
  created_at TEXT, feedback_state TEXT);
CREATE TABLE IF NOT EXISTS evidence (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, type TEXT,
  file_path TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS conn_state (
  key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS skill_invocations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, run_id TEXT, request_id TEXT,
  skill TEXT, mode TEXT, engine TEXT, status TEXT, duration_ms INTEGER,
  prompt_digest TEXT, result_summary TEXT, artifacts_json TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS dev_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, source_run_id TEXT,
  title TEXT, draft_md TEXT, status TEXT, aone_url TEXT, aone_id TEXT,
  current_step TEXT, step_artifacts_json TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS analysis_playbooks (
  signature TEXT PRIMARY KEY, rule_name TEXT, err_code TEXT,
  conclusion TEXT, summary TEXT, evidence TEXT, skills_used TEXT,
  anomalies TEXT, source_run_id TEXT, hits INTEGER DEFAULT 0,
  engine TEXT, engine_version TEXT,
  created_at TEXT, updated_at TEXT, last_used_at TEXT);
"""


def now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# 审计契约（V33）：audit_logs 只落「数据变更 / 对外发声 / 安全授权决策 / 关键故障与恢复 /
# 生命周期」五类事件，保证开发者能短时间通读、事后可追责取证。
# 不落库：流水/遥测类（引擎环境快照、消息路由、弹窗节拍、待确认队列状态、例行心跳）——
# 事实由 messages / runs / auth_exec / conn_state 等业务表承载。
# 新增打点前先对照五类判据，不满足就不进白名单。
AUDIT_ACTIONS = frozenset({
    # —— 数据变更（谁在什么时候动了什么数据）——
    "inbox_bulk_delete", "audit_bulk_delete", "alerts_ignored_all", "alert_acked",
    "alert_ignored", "alert_dedup_ignored", "replies_ignored_all", "feedback",
    "cleanup_expired", "cleanup_private", "archive_old", "purge_year", "enforce_quota",
    "stale_runs_marked_failed", "batch_escalated", "request_purged_dangling",
    "alert_merged", "taken_over_cleanup", "playbook_saved", "playbook_reused",
    "tool_added", "tool_edited", "tool_saved", "tool_deleted",
    "reanalyze", "rerun_submitted", "manual_trigger_solution",
    "create_requested", "created", "create_failed", "engine_unavailable",
    # —— 对外发声（agent 发出的钉群/私聊消息与发送决策）——
    "reply_sent", "reply_sent_private", "reply_sent_manual", "reply_auto",
    "reply_auto_normal", "reply_auto_failed", "reply_auto_blocked",
    "reply_normal_skipped", "reply_normal_blocked", "reply_normal_failed",
    "reply_skipped", "reply_failed", "reply_no_reply", "reply_all_sent",
    "reply_all_error", "reply_edited", "send_manual_failed", "send_reply_error",
    "plan_reply_sent", "plan_reply_send_failed", "critical_notice",
    # —— 安全/授权决策（写闸、方案闸、条目、开关、skill 执行授权）——
    "write_executed", "write_executed_confirmed", "write_confirm_submitted",
    "write_rejected", "write_failed", "write_blocked_by_switch",
    "write_blocked_by_solution_gate", "write_limit_suggested",
    "plan_step_missing_params", "plan_step_no_entry",
    "plan_step_rejected", "solution_gate_toggled", "solution_added",
    "solution_draft_added", "solution_edited", "solution_deleted",
    "solution_synced_yuque", "entry_toggle", "entry_enabled", "entry_disabled",
    "entry_added", "entry_edited", "entry_maxexec_updated", "entry_auto_disabled", "writes_switch_toggled",
    "auto_reply_types_updated", "tasks_pause_toggled", "process_mode_toggled",
    "listen_all_toggled", "engine_fallback_toggled", "private_collect_on",
    "private_collect_off", "task_confirm_submitted", "task_denied",
    "task_pending_auth", "dev_request_created", "dev_request_failed",
    "request_draft_created", "request_confirmed", "suite_step_done",
    "suite_step_failed", "suite_step_submitted",
    # —— 关键故障与恢复（含降级、断采、鉴权异常）——
    "engine_failed", "engine_downgraded", "model_downgraded",
    "engine_resource_unavailable", "engine_models_exhausted",
    "engine_unavailable_run", "probe_failed", "process_error", "auth_watch_error",
    "auth_check_failed", "auth_error_detected", "dws_login_spawn_failed",
    "dws_login_triggered", "dws_login_success", "dws_login_failed",
    "dws_login_timeout", "poll_failed", "poll_recovered", "private_poll_failed",
    "stream_consumer_error", "stream_consumer_restart", "task_bg_error",
    "task_callback_error", "skill_config_warnings",
    # —— 生命周期（进程/连接启停）——
    "agent_started", "agent_stopped", "agent_quit_requested", "conn_started",
    "pet_process_spawned", "menubar_process_spawned",
    "pet_spawn_failed", "menubar_spawn_failed",
})


def new_id(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class DB:
    def __init__(self, path):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # 单连接跨线程共享（dws 轮询/pipeline/FastAPI 线程池），必须串行化防 Row 状态错乱
        self._lock = threading.RLock()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        try:
            self.conn.execute("ALTER TABLE runs ADD COLUMN source_text TEXT")
        except Exception:
            pass
        try:
            self.conn.execute("ALTER TABLE auth_exec ADD COLUMN payload TEXT")
        except Exception:
            pass
        try:
            self.conn.execute("ALTER TABLE messages ADD COLUMN source_text TEXT")
        except Exception:
            pass
        try:
            self.conn.execute("ALTER TABLE messages ADD COLUMN parsed_json TEXT")
        except Exception:
            pass
        try:
            self.conn.execute("ALTER TABLE messages ADD COLUMN msg_time TEXT")
        except Exception:
            pass
        # 会话模型扩展：区分群聊/私聊，记录会话与回复目标（旧行 NULL 兼容）
        for col in ("conversation_type", "conversation_id", "reply_target"):
            try:
                self.conn.execute(f"ALTER TABLE messages ADD COLUMN {col} TEXT")
            except Exception:
                pass
        # D3 意图分类落库（统一消息中枢批次二）：预判/AI 理解层收敛结果（旧行 NULL=unknown）
        for col in ("intent_type", "intent_json"):
            try:
                self.conn.execute(f"ALTER TABLE messages ADD COLUMN {col} TEXT")
            except Exception:
                pass
        # 报警数据身份（V36 一报一题）：run 与其报警业务id 绑定，供同订单重复报警归并查询
        try:
            self.conn.execute("ALTER TABLE runs ADD COLUMN alert_oid TEXT")
        except Exception:
            pass
        for idx, sql in [
            ("idx_runs_started", "CREATE INDEX IF NOT EXISTS idx_runs_started ON runs(started_at)"),
            ("idx_runs_oid", "CREATE INDEX IF NOT EXISTS idx_runs_oid ON runs(alert_oid)"),
            ("idx_alerts_created", "CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at)"),
            ("idx_msgs_received", "CREATE INDEX IF NOT EXISTS idx_msgs_received ON messages(received_at)"),
            ("idx_auth_ts", "CREATE INDEX IF NOT EXISTS idx_auth_ts ON auth_exec(ts)"),
            ("idx_audit_ts", "CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_logs(ts)"),
        ]:
            try:
                self.conn.execute(sql)
            except Exception:
                pass
        self.conn.commit()

    def insert(self, table, ignore=False, **kw):
        verb = "INSERT OR IGNORE" if ignore else "INSERT"
        cols = ", ".join(kw)
        ph = ", ".join("?" for _ in kw)
        with self._lock:
            self.conn.execute(f"{verb} INTO {table} ({cols}) VALUES ({ph})", list(kw.values()))
            self.conn.commit()

    def update(self, table, key, key_val, **kw):
        sets = ", ".join(f"{k} = ?" for k in kw)
        with self._lock:
            self.conn.execute(f"UPDATE {table} SET {sets} WHERE {key} = ?",
                              list(kw.values()) + [key_val])
            self.conn.commit()

    def exec(self, sql, *args):
        with self._lock:
            cursor = self.conn.execute(sql, args)
            self.conn.commit()
            return cursor.rowcount

    def q(self, sql, *args):
        with self._lock:
            return self.conn.execute(sql, args).fetchall()

    def one(self, sql, *args):
        with self._lock:
            return self.conn.execute(sql, args).fetchone()

    def audit(self, category, action, target="", detail="", run_id=None):
        if action not in AUDIT_ACTIONS:
            return
        self.insert("audit_logs", ts=now(), category=category, action=action,
                    target=target, detail=detail, run_id=run_id)

    def set_state(self, key, value):
        with self._lock:
            self.conn.execute("INSERT INTO conn_state (key, value, updated_at) VALUES (?,?,?) "
                              "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                              (key, value, now()))
            self.conn.commit()

    def get_state(self, key, default=None):
        r = self.one("SELECT value FROM conn_state WHERE key=?", key)
        return r["value"] if r else default

    def count_exec(self, entry_id):
        r = self.one("SELECT COUNT(*) c FROM auth_exec WHERE entry_id=? AND matched=1", entry_id)
        return r["c"] if r else 0
