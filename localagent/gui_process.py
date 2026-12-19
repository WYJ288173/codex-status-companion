"""跨后台进程与应用启动器共享的 GUI 进程守卫。"""
import fcntl
import os
import subprocess
import sys


def pid_alive(pidfile):
    try:
        with open(pidfile) as f:
            pid = int(f.read().strip())
        if pid <= 0:
            return False
        try:
            exited, _ = os.waitpid(pid, os.WNOHANG)
            if exited:
                return False
        except ChildProcessError:
            pass  # 由后台或另一个启动器创建的进程
        os.kill(pid, 0)
        # kill(0) 也会接受其他父进程尚未回收的僵尸，必须检查进程状态。
        state = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "stat="],
                               capture_output=True, text=True, timeout=3)
        return state.returncode == 0 and bool(state.stdout.strip()) and not state.stdout.strip().startswith("Z")
    except (FileNotFoundError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True


def spawn_once(cfg, db, mode):
    pidfile = os.path.join(cfg.workspace, "data", mode + ".pid")
    # 启动与 PID 写入需要跨进程互斥；GUI 生命周期不持有此锁。
    with open(pidfile + ".lock", "a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if pid_alive(pidfile):
            db.audit("ui", mode + "_already_running")
            return
        py = os.path.join(sys.prefix, "bin", "python")
        if not os.path.exists(py):
            py = sys.executable
        try:
            with open(os.path.join(cfg.workspace, "logs", "gui_" + mode + ".log"), "a") as log:
                child = subprocess.Popen([py, "-m", "localagent.gui", mode],
                                         start_new_session=True, stdout=log, stderr=log)
            with open(pidfile, "w") as f:
                f.write(str(child.pid))
            db.audit("ui", mode + "_process_spawned", "", str(child.pid))
        except Exception as e:
            db.audit("ui", mode + "_spawn_failed", "", str(e)[:120])
