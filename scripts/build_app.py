#!/usr/bin/env python3
"""构建本机 macOS 应用入口；安装时复制生成的 LocalAgent.app 到应用程序。"""
import argparse
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import tempfile


def build(output):
    root = Path(__file__).resolve().parent.parent
    contents = output / "Contents"
    resources = contents / "Resources"
    executables = contents / "MacOS"
    resources.mkdir(parents=True, exist_ok=True)
    executables.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "LocalAgent.iconset"
        iconset.mkdir()
        for size in (16, 32, 128, 256, 512):
            for scale in (1, 2):
                pixels = size * scale
                name = f"icon_{size}x{size}" + ("@2x" if scale == 2 else "") + ".png"
                subprocess.run(["/usr/bin/sips", "-z", str(pixels), str(pixels),
                                str(root / "workspace/assets/app_icon.png"),
                                "--out", str(iconset / name)], check=True,
                               stdout=subprocess.DEVNULL)
        subprocess.run(["/usr/bin/iconutil", "-c", "icns", str(iconset),
                        "-o", str(resources / "LocalAgent.icns")], check=True)
    info = {
        "CFBundleName": "LocalAgent", "CFBundleDisplayName": "LocalAgent",
        "CFBundleIdentifier": "com.huayang.localagent.launcher",
        "CFBundleExecutable": "LocalAgent", "CFBundlePackageType": "APPL",
        "CFBundleIconFile": "LocalAgent.icns", "CFBundleVersion": "1",
        "CFBundleShortVersionString": "1.0", "NSHighResolutionCapable": True,
        "LSApplicationCategoryType": "public.app-category.productivity",
    }
    with (contents / "Info.plist").open("wb") as f:
        plistlib.dump(info, f)
    launcher = executables / "LocalAgent"
    launcher.write_text(f'''#!/bin/bash
set -euo pipefail
project_dir={shlex.quote(str(root))}
mkdir -p "$project_dir/workspace/logs"
if ! /bin/bash "$project_dir/scripts/start.sh" >>"$project_dir/workspace/logs/app-launcher.log" 2>&1; then
  /usr/bin/osascript -e 'display alert "LocalAgent 启动失败" message "请查看项目 workspace/logs/app-launcher.log。"'
  exit 1
fi
''', encoding="utf-8")
    os.chmod(launcher, 0o755)
    print(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path,
                        default=Path(__file__).resolve().parent.parent / "tmp/LocalAgent.app")
    build(parser.parse_args().output.resolve())
