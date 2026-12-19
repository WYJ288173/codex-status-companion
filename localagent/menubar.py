import os
import threading
import webbrowser


class MenuBar:
    """macOS 菜单栏（rumps）：状态/控制台/最近报告/暂停任务/写操作紧急开关/退出。
    无 rumps 时降级为 no-op。"""

    def __init__(self, cfg, db):
        self.cfg = cfg
        self.db = db
        self.port = cfg.web.get("port", 8765)

    def start(self):
        """在独立主线程进程运行菜单栏；与后台/其他启动器互斥补启。"""
        from .gui_process import spawn_once
        spawn_once(self.cfg, self.db, "menubar")

    @staticmethod
    def _pid_alive(pidfile):
        from .gui_process import pid_alive
        return pid_alive(pidfile)

    def run_foreground(self):
        try:
            import rumps  # noqa
        except ImportError:
            self.db.audit("ui", "menubar_skipped", "", "rumps not installed")
            return
        self._run()

    def _run(self):
        import rumps
        try:
            from AppKit import NSApplication, NSApplicationActivationPolicyAccessory
            NSApplication.sharedApplication().setActivationPolicy_(
                NSApplicationActivationPolicyAccessory)
        except Exception:
            pass

        db, cfg, port = self.db, self.cfg, self.port

        class App(rumps.App):
            def __init__(self):
                icon = os.path.join(cfg.workspace, "assets", "menubar_icon.png")
                if os.path.exists(icon):
                    super().__init__("LocalAgent", icon=icon, template=True, quit_button=None)
                else:
                    super().__init__("LocalAgent", quit_button=None)
                self.status_item = rumps.MenuItem("状态：加载中")
                self.pause_item = rumps.MenuItem("暂停所有任务", callback=self.toggle_pause)
                self.writes_item = rumps.MenuItem("紧急开关：禁用所有写操作", callback=self.toggle_writes)
                self.menu = [self.status_item, None,
                             rumps.MenuItem("打开控制台", callback=self.open_console),
                             rumps.MenuItem("打开最近报告", callback=self.open_report),
                             rumps.MenuItem("权限设置", callback=self.open_authlist),
                             rumps.MenuItem("显示桌面小窗", callback=self.show_pet),
                             self.pause_item, self.writes_item, None,
                             rumps.MenuItem("退出", callback=rumps.quit_application)]
                self.timer = rumps.Timer(self.refresh, 5)
                self.timer.start()
                self.refresh(None)

            def refresh(self, _):
                from .config import Config
                pending = db.q("SELECT COUNT(*) c FROM alerts a LEFT JOIN runs r ON a.run_id=r.run_id "
                               "WHERE a.status='pending' AND "
                               "(r.trigger_type IS NULL OR r.trigger_type != 'simulate')")[0]["c"]
                conn = db.get_state("dingtalk_conn", "unknown")
                paused = db.get_state("tasks_paused") == "1"
                wd = bool(Config().agent.get("writes_disabled", False))
                last = db.one("SELECT source, status, started_at FROM runs WHERE "
                              "(trigger_type IS NULL OR trigger_type != 'simulate') "
                              "ORDER BY started_at DESC LIMIT 1")
                last_s = f"{last['source']} {last['status']} {last['started_at'][:16]}" if last else "无"
                self.title = f"LA{' ⚠' + str(pending) if pending else ' ✓'}"
                self.status_item.title = (f"待确认 {pending} | 钉钉 {conn} | 最近任务 {last_s}"
                                          + (" | 已暂停" if paused else "")
                                          + (" | 写已禁用" if wd else ""))
                self.pause_item.title = "恢复所有任务" if paused else "暂停所有任务"
                self.writes_item.title = "恢复写操作" if wd else "紧急开关：禁用所有写操作"

            def open_console(self, _):
                webbrowser.open(f"http://127.0.0.1:{port}/")

            def open_report(self, _):
                p = db.get_state("last_report")
                if p:
                    webbrowser.open(f"http://127.0.0.1:{port}/reports/by-path?p={p}")
                else:
                    self.open_console(None)

            def open_authlist(self, _):
                webbrowser.open(f"http://127.0.0.1:{port}/authlist")

            def show_pet(self, _):
                db.set_state("pet_hidden", "0")
                from .pet import PetUI
                PetUI(cfg, db).start_gui_process()

            def toggle_pause(self, _):
                cur = db.get_state("tasks_paused") == "1"
                db.set_state("tasks_paused", "0" if cur else "1")
                db.audit("task", "tasks_pause_toggled", "", str(not cur), None)
                self.refresh(None)

            def toggle_writes(self, _):
                import yaml
                import os
                p = os.path.join(cfg.workspace, "config", "agent.yaml")
                with open(p, encoding="utf-8") as f:
                    agent = yaml.safe_load(f)
                v = not bool(agent.get("writes_disabled", False))
                agent["writes_disabled"] = v
                with open(p, "w", encoding="utf-8") as f:
                    yaml.safe_dump(agent, f, allow_unicode=True, sort_keys=False)
                db.audit("auth", "writes_switch_toggled", "", f"writes_disabled={v} (menubar)", None)
                self.refresh(None)

        App().run()
