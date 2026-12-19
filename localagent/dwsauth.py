"""dws 鉴权看护：启动/每日检查 + 鉴权类失败自动拉起 `dws auth login`。

背景（2026-10-21 实录）：refresh token 30 天有效，过期后轮询持续失败长达数周，
小窗 toast「采集中断 N 分钟」不足以让用户注意到需要重新扫码。本模块：
- 本地读 `~/.dws/profiles.json`（零网络）判断 refreshExpAt 剩余天数；
- 剩余不足 auth_renew_days 时提前拉起登录，避免过期才补救；
- 轮询报鉴权类错误（category=auth）时立即拉起登录（单飞 + 冷却防重）；
- 登录子进程带看护：成功（profiles 恢复健康）→ 提醒恢复；超时未扫码 → 终止待冷却重试。
"""
import asyncio
import json
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

from .db import now

DEFAULT_PROFILE_PATH = Path.home() / ".dws" / "profiles.json"

_AUTH_MARKERS = ('"category": "auth"', '"category":"auth"', "dws auth login")

WATCH_INTERVAL = 5.0  # 登录看护轮询间隔（秒）


def is_auth_error(err_text):
    """区分鉴权失败与网络/服务失败：仅鉴权错误需要拉起登录。"""
    t = str(err_text)
    return any(m in t for m in _AUTH_MARKERS)


def read_profile(path=None):
    p = Path(path) if path else DEFAULT_PROFILE_PATH
    try:
        data = json.loads(p.read_text())
        profiles = data.get("profiles") or [{}]
        return profiles[0] or {}
    except Exception:
        return {}


def auth_state(path=None, renew_days=5.0):
    """返回 (state, refresh_exp_dt)。state ∈ ok / expiring / expired / missing。"""
    prof = read_profile(path)
    if not prof or prof.get("status") != "active":
        return "missing", None
    try:
        exp = datetime.fromisoformat(prof["refreshExpAt"])
    except Exception:
        return "missing", None
    cur = datetime.now(exp.tzinfo)
    if exp <= cur:
        return "expired", exp
    if (exp - cur) < timedelta(days=renew_days):
        return "expiring", exp
    return "ok", exp


class DwsAuthWatch:
    def __init__(self, cfg, db, notifier=None, profile_path=None):
        self.cfg = cfg
        self.db = db
        self.notifier = notifier
        self.profile_path = str(profile_path) if profile_path else DEFAULT_PROFILE_PATH
        dt = cfg.dingtalk if hasattr(cfg, "dingtalk") else {}
        self.renew_days = float(dt.get("auth_renew_days", 5))
        self.check_hours = float(dt.get("auth_check_hours", 24))
        self.retry_minutes = float(dt.get("auth_retry_minutes", 60))
        self.login_timeout_minutes = float(dt.get("auth_login_timeout_minutes", 10))
        self.watch_interval = WATCH_INTERVAL
        self._proc = None
        self._watch_task = None
        self._last_attempt = None

    # ---------- 检查入口 ----------

    def startup_check(self):
        state, exp = auth_state(self.profile_path, self.renew_days)
        self._record_state(state, exp)
        if state in ("expired", "expiring", "missing"):
            self.ensure_login(f"startup:{state}")
        return state

    async def periodic_loop(self):
        while True:
            await asyncio.sleep(self.check_hours * 3600)
            try:
                state, exp = auth_state(self.profile_path, self.renew_days)
                self._record_state(state, exp)
                if state in ("expired", "expiring"):
                    self.ensure_login(f"daily:{state}")
            except Exception as e:
                self.db.audit("dingtalk", "auth_check_failed", "", str(e)[:200])

    def on_poll_error(self, err_text):
        """poll 循环失败回调：仅鉴权类错误触发登录；返回是否触发。"""
        if not is_auth_error(err_text):
            return False
        self.db.set_state("dingtalk_conn", "auth_expired")
        self.db.audit("dingtalk", "auth_error_detected", "", str(err_text)[:200])
        return self.ensure_login("poll_auth_error")

    # ---------- 登录拉起（单飞 + 冷却） ----------

    def ensure_login(self, reason):
        if self._proc is not None and self._proc.poll() is None:
            return False  # 已有登录在进行
        if self._last_attempt is not None and (
                time.time() - self._last_attempt) < self.retry_minutes * 60:
            return False  # 冷却期内
        self._last_attempt = time.time()
        proc = self._spawn(["dws", "auth", "login"])
        if proc is None:
            self.db.audit("dingtalk", "dws_login_spawn_failed", "", f"reason={reason}")
            return False
        self._proc = proc
        self.db.audit("dingtalk", "dws_login_triggered", "",
                      f"reason={reason} pid={getattr(proc, 'pid', '-')}")
        self._notify(f"dws 鉴权需要续期（{reason}），已自动打开登录页，请扫码授权")
        if self._watch_task is not None:
            self._watch_task.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return True  # 无事件循环（同步场景）：仅 spawn，由 poll 恢复自然感知
        self._watch_task = loop.create_task(self._watch_login(proc, reason))
        return True

    def _spawn(self, argv):
        try:
            log = open(self._log_path(), "ab")
        except Exception:
            log = subprocess.DEVNULL
        try:
            return subprocess.Popen(
                argv, stdout=log, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True)
        except Exception:
            if log is not subprocess.DEVNULL:
                try:
                    log.close()
                except Exception:
                    pass
            return None

    def _log_path(self):
        ws = getattr(self.cfg, "workspace", "") or "."
        d = Path(ws) / "logs"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return str(d / "dws_auth.log")

    # ---------- 登录看护 ----------

    async def _watch_login(self, proc, reason):
        deadline = self.login_timeout_minutes * 60
        waited = 0.0
        while True:
            if self._healthy():
                self.db.audit("dingtalk", "dws_login_success", "", f"reason={reason}")
                self.db.set_state("dingtalk_conn", "dws_polling")
                self._notify("dws 登录成功，鉴权已续期")
                return
            rc = proc.poll()
            if rc is not None:
                self.db.audit("dingtalk", "dws_login_failed", "",
                              f"reason={reason} rc={rc}")
                self._notify(f"dws 登录未完成（rc={rc}），冷却后自动重试")
                return
            if waited >= deadline:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    pass
                self.db.audit("dingtalk", "dws_login_timeout", "",
                              f"reason={reason} {int(deadline / 60)}min")
                self._notify("dws 登录超时未扫码，冷却后自动重试")
                return
            await asyncio.sleep(self.watch_interval)
            waited += self.watch_interval

    def _healthy(self):
        state, _ = auth_state(self.profile_path, renew_days=0)
        return state == "ok"

    # ---------- 状态与提醒 ----------

    def _record_state(self, state, exp):
        if exp is not None:
            left = (exp - datetime.now(exp.tzinfo)).total_seconds() / 86400
            txt = f"{state} | refresh 剩 {max(left, 0):.1f} 天"
        else:
            txt = state
        self.db.set_state("dws_auth", txt)
        self.db.audit("dingtalk", "auth_checked", "", txt)

    def _notify(self, text):
        self.db.set_state("pet_toast", text)
        self.db.set_state("pet_toast_ts", now())
        if self.notifier is not None:
            try:
                self.notifier.critical(text)
            except Exception:
                pass
