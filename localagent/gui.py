"""GUI 子进程入口：macOS AppKit 要求窗口/菜单栏在进程主线程创建，
守护进程主线程被 asyncio 占用，故 pet / menubar 各跑一个独立进程。

用法：python -m localagent.gui pet|menubar|ensure
"""
import os
import sys


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "pet"
    from .config import Config
    from .db import DB
    cfg = Config()
    db = DB(os.path.join(cfg.workspace, "data", "localagent.sqlite"))
    if mode == "ensure":
        import time
        from .menubar import MenuBar
        from .pet import PetUI
        # 显式启动时恢复小窗；正常后台启动仍尊重隐藏设置。
        db.set_state("pet_hidden", "0")
        menubar, pet = MenuBar(cfg, db), PetUI(cfg, db)
        menubar.start()
        pet.start_gui_process()
        time.sleep(1)
        for name, ui in (("menubar", menubar), ("pet", pet)):
            if not ui._pid_alive(os.path.join(cfg.workspace, "data", name + ".pid")):
                raise SystemExit(f"{name} 启动失败，请查看 {cfg.workspace}/logs/gui_{name}.log")
        print("菜单栏和桌面小窗进程已运行。")
    elif mode == "menubar":
        from .menubar import MenuBar
        MenuBar(cfg, db).run_foreground()
    else:
        from .pet import PetUI
        PetUI(cfg, db).start_foreground()


if __name__ == "__main__":
    main()
