"""V16 回归：dws 鉴权看护——本地 profiles.json 检查、鉴权类失败识别、
自动拉起登录（单飞/冷却/看护成功/失败/超时）、poll 鉴权错误联动、main 接线。
运行：./.venv/bin/python tests/test_v16_auth_watch.py
"""
import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from localagent import dwsauth
from localagent.db import DB
from localagent.dwsauth import DwsAuthWatch, auth_state, is_auth_error, read_profile
from localagent.notify import Notifier

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


CST = timezone(timedelta(hours=8))


class FakeCfg:
    workspace = ""
    agent = {}
    notify = {}
    dingtalk = {"auth_renew_days": 5, "auth_check_hours": 24,
                "auth_retry_minutes": 60, "auth_login_timeout_minutes": 10}
    auth_entries = []
    groups = []
    mock = True


class FakeProc:
    def __init__(self, rc=None):
        self.pid = 4242
        self._rc = rc
        self.terminated = False

    def poll(self):
        return self._rc

    def terminate(self):
        self.terminated = True
        self._rc = -15

    def wait(self, timeout=None):
        return self._rc


class FakeUI:
    def __init__(self):
        self.toasts = []

    def toast(self, text):
        self.toasts.append(text)

    def modal(self, alerts):
        pass


def write_profile(path, refresh_days, status="active"):
    prof = {"status": status,
            "refreshExpAt": (datetime.now(CST) + timedelta(days=refresh_days)).isoformat(timespec="seconds"),
            "lastLoginAt": "2026-12-19T11:40:48+08:00"}
    with open(path, "w") as f:
        json.dump({"version": 1, "profiles": [prof]}, f)


def make_watch(db, **over):
    cfg = FakeCfg()
    cfg.workspace = ws
    cfg.dingtalk = dict(FakeCfg.dingtalk, **over)
    return DwsAuthWatch(cfg, db, profile_path=prof_path)


ws = tempfile.mkdtemp()
db = DB(os.path.join(ws, "t.sqlite"))
prof_path = os.path.join(ws, "profiles.json")

# ---------- 1. auth_state 本地判定（零网络） ----------
write_profile(prof_path, 20)
check("auth_state ok（剩 20 天）", auth_state(prof_path, 5)[0] == "ok")
write_profile(prof_path, 3)
check("auth_state expiring（剩 3 天 < renew 5 天）", auth_state(prof_path, 5)[0] == "expiring")
write_profile(prof_path, -1)
check("auth_state expired（已过期）", auth_state(prof_path, 5)[0] == "expired")
write_profile(prof_path, 3, status="disabled")
check("auth_state 非 active 视为 missing", auth_state(prof_path, 5)[0] == "missing")
os.remove(prof_path)
check("auth_state 文件缺失 missing", auth_state(prof_path, 5)[0] == "missing")
check("read_profile 容错返回空 dict", read_profile(prof_path) == {})

# ---------- 2. 鉴权类失败识别（与网络故障区分） ----------
AUTH_ERR = ('dws [\'message\', \'list-mentions\'] rc=2: {\n  "error": {"actions": ["dws auth login"],'
            ' "category": "auth", "hint": "运行 \'dws auth login\' 完成登录后重试"}')
DNS_ERR = ('dws [\'message\', \'list-mentions\'] rc=1: dial tcp: lookup mcp-gw.dingtalk.com:'
           ' no such host')
check("鉴权错误识别为 auth", is_auth_error(AUTH_ERR))
check("DNS 网络错误不识别为 auth", not is_auth_error(DNS_ERR))
check("普通异常不识别为 auth", not is_auth_error("timeout"))

# ---------- 3. ensure_login：拉起 + 审计 ----------
w = make_watch(db)
spawned = []


class FakeWatch(DwsAuthWatch):
    def _spawn(self, argv):
        spawned.append(argv)
        return FakeProc(rc=None)


fw = FakeWatch(w.cfg, db, profile_path=prof_path)
write_profile(prof_path, -1)
ok = fw.ensure_login("startup:expired")
check("ensure_login 触发拉起", ok and len(spawned) == 1 and spawned[0][:3] == ["dws", "auth", "login"])
check("拉起写审计 dws_login_triggered",
      db.one("SELECT COUNT(*) c FROM audit_logs WHERE action='dws_login_triggered'")["c"] == 1)
check("拉起设置 pet toast", "扫码" in (db.get_state("pet_toast") or ""))

# ---------- 4. 单飞：登录进行中不重复拉起 ----------
ok2 = fw.ensure_login("poll_auth_error")
check("登录进行中单飞拦截", ok2 is False and len(spawned) == 1)

# ---------- 5. 冷却：进程结束后冷却期内不拉起 ----------
fw._proc = FakeProc(rc=0)  # 模拟登录进程已结束
ok3 = fw.ensure_login("daily:expiring")
check("冷却期内不重复拉起", ok3 is False and len(spawned) == 1)

fw2 = FakeWatch(w.cfg, db, profile_path=prof_path)
fw2.retry_minutes = 0  # 冷却归零后可再次拉起
fw2._proc = FakeProc(rc=0)
fw2._last_attempt = 0
ok4 = fw2.ensure_login("daily:expiring")
check("冷却归零后可再次拉起", ok4 is True and len(spawned) == 2)

# ---------- 6. on_poll_error：仅鉴权错误联动 ----------
db2 = DB(os.path.join(ws, "t2.sqlite"))
w2 = make_watch(db2)
trig = []


class TWatch(DwsAuthWatch):
    def _spawn(self, argv):
        trig.append(argv)
        return FakeProc(rc=None)


tw = TWatch(w2.cfg, db2, profile_path=prof_path)
write_profile(prof_path, -1)
check("on_poll_error 鉴权错误触发登录", tw.on_poll_error(AUTH_ERR) is True and len(trig) == 1)
check("on_poll_error 鉴权错误置连接态 auth_expired",
      db2.get_state("dingtalk_conn") == "auth_expired")
check("on_poll_error 网络错误不触发", tw.on_poll_error(DNS_ERR) is False and len(trig) == 1)
check("on_poll_error 写 auth_error_detected 审计",
      db2.one("SELECT COUNT(*) c FROM audit_logs WHERE action='auth_error_detected'")["c"] == 1)

# ---------- 7. 看护：登录成功（profiles 恢复健康） ----------
db3 = DB(os.path.join(ws, "t3.sqlite"))
w3 = make_watch(db3)
notifier = Notifier(FakeCfg(), db3, ui=FakeUI())
notifier._sys_notify = lambda text: None  # 测试不弹真实系统通知
w3.notifier = notifier
w3.watch_interval = 0.01

# 模拟扫码完成：profiles 从过期更新为健康，登录进程仍挂着等回调也无妨
write_profile(prof_path, 29)
asyncio.run(asyncio.wait_for(w3._watch_login(FakeProc(rc=None), "test"), timeout=2))
check("看护检测到鉴权恢复写 dws_login_success",
      db3.one("SELECT COUNT(*) c FROM audit_logs WHERE action='dws_login_success'")["c"] >= 1)
check("看护恢复后连接态回 dws_polling", db3.get_state("dingtalk_conn") == "dws_polling")
check("看护恢复经 notifier.critical 提醒", any("登录成功" in t for t in notifier.ui.toasts))
check("critical 通知写审计",
      db3.one("SELECT COUNT(*) c FROM audit_logs WHERE action='critical_notice'")["c"] >= 1)

# ---------- 8. 看护：登录进程失败退出 ----------
db4 = DB(os.path.join(ws, "t4.sqlite"))
w4 = make_watch(db4)
w4.watch_interval = 0.01
write_profile(prof_path, -1)
asyncio.run(asyncio.wait_for(w4._watch_login(FakeProc(rc=2), "test"), timeout=2))
check("看护记录 dws_login_failed",
      db4.one("SELECT COUNT(*) c FROM audit_logs WHERE action='dws_login_failed'")["c"] == 1)

# ---------- 9. 看护：超时未扫码终止进程 ----------
db5 = DB(os.path.join(ws, "t5.sqlite"))
w5 = make_watch(db5, auth_login_timeout_minutes=0.02)
w5.watch_interval = 0.01
write_profile(prof_path, -1)
proc9 = FakeProc(rc=None)
asyncio.run(asyncio.wait_for(w5._watch_login(proc9, "test"), timeout=2))
check("看护超时终止登录进程", proc9.terminated)
check("看护超时写 dws_login_timeout",
      db5.one("SELECT COUNT(*) c FROM audit_logs WHERE action='dws_login_timeout'")["c"] == 1)

# ---------- 10. startup_check / _record_state ----------
db6 = DB(os.path.join(ws, "t6.sqlite"))
w6 = make_watch(db6)
w6._spawn = lambda argv: FakeProc(rc=None)
write_profile(prof_path, 2)  # expiring
st = w6.startup_check()
check("startup_check 识别 expiring 并触发登录", st == "expiring")
check("_record_state 写 dws_auth 状态", "expiring" in (db6.get_state("dws_auth") or ""))
check("例行 auth_checked 心跳不写审计（V33 口径：只留异常与登录动作）",
      db6.one("SELECT COUNT(*) c FROM audit_logs WHERE action='auth_checked'")["c"] == 0)
write_profile(prof_path, 20)
st2 = w6.startup_check()
check("startup_check 健康时不触发登录", st2 == "ok")

# ---------- 11. main/dingtalk 接线（源码断言） ----------
src_main = open(os.path.join(os.path.dirname(__file__), "..", "localagent", "main.py")).read()
src_ding = open(os.path.join(os.path.dirname(__file__), "..", "localagent", "dingtalk.py")).read()
check("main 启动接线 DwsAuthWatch + startup_check + periodic_loop",
      "DwsAuthWatch(" in src_main and "startup_check()" in src_main
      and "periodic_loop()" in src_main and "app.ding.auth_watch = auth_watch" in src_main)
check("main 热加载刷新 auth_watch.cfg",
      "APP.auth_watch.cfg = cfg" in src_main)
check("dingtalk 轮询失败联动 auth_watch",
      "self.auth_watch.on_poll_error" in src_ding and "self.auth_watch = None" in src_ding)
check("notify.critical 双通道方法存在", "def critical" in open(
    os.path.join(os.path.dirname(__file__), "..", "localagent", "notify.py")).read())

print(f"\nOK {len(PASS)} 项全部通过")
