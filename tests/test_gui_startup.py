"""GUI 启动的并发互斥与退出检测；使用短命子进程，不创建真实窗口。"""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from localagent.config import Config
from localagent.db import DB
from localagent.menubar import MenuBar
from localagent.pet import PetUI


class GUIStartupTests(unittest.TestCase):
    def test_exited_child_owned_by_background_is_not_alive(self):
        holder = subprocess.Popen([
            sys.executable, "-c",
            "import subprocess,sys,time; "
            "p=subprocess.Popen([sys.executable,'-c','raise SystemExit(1)']); "
            "time.sleep(.2); print(p.pid,flush=True); time.sleep(10)"],
            stdout=subprocess.PIPE, text=True)
        try:
            pid = holder.stdout.readline().strip()
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "child.pid")
                with open(path, "w") as f:
                    f.write(pid)
                self.assertFalse(MenuBar._pid_alive(path), "后台遗留的僵尸不能阻止补启")
        finally:
            holder.terminate()
            holder.wait()
            holder.stdout.close()

    def test_exited_child_is_not_alive(self):
        p = subprocess.Popen([sys.executable, "-c", "raise SystemExit(1)"])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "child.pid")
                with open(path, "w") as f:
                    f.write(str(p.pid))
                time.sleep(.2)
                self.assertFalse(MenuBar._pid_alive(path), "退出的子进程不能报告存活")
                self.assertFalse(PetUI._pid_alive(path))
        finally:
            p.wait()

    def test_simultaneous_start_creates_one_process_per_gui(self):
        with tempfile.TemporaryDirectory() as tmp:
            for d in ("data", "logs"):
                os.mkdir(os.path.join(tmp, d))
            cfg = Config(tmp)
            db = DB(os.path.join(tmp, "db.sqlite"))
            children = []
            real_popen = subprocess.Popen

            def fake_gui(*args, **kwargs):
                if args[0][0] == "/bin/ps":
                    return real_popen(*args, **kwargs)
                p = real_popen([sys.executable, "-c", "import time; time.sleep(10)"])
                children.append(p)
                time.sleep(.1)  # 放大检查 PID 与写 PID 之间的竞态窗口
                return p

            try:
                for ui, method, action in ((MenuBar(cfg, db), "start", "menubar_process_spawned"),
                                           (PetUI(cfg, db), "start_gui_process", "pet_process_spawned")):
                    barrier = threading.Barrier(2)

                    def start(_):
                        barrier.wait()
                        getattr(ui, method)()

                    with patch("subprocess.Popen", side_effect=fake_gui):
                        with ThreadPoolExecutor(max_workers=2) as pool:
                            list(pool.map(start, range(2)))
                    self.assertEqual(db.one("SELECT COUNT(*) FROM audit_logs WHERE action=?", action)[0], 1)
            finally:
                for p in children:
                    p.terminate()
                    p.wait()
                db.conn.close()


if __name__ == "__main__":
    unittest.main()
