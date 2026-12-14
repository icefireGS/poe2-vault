#!/usr/bin/env python3
"""
PoE2 Vault (P2V 瓦尔克拉斯鉴宝阁) 静默单实例启动器（无黑框）
- 若 8766 端口已在运行，直接打开浏览器并唤起/不重复拉起
- 若未运行，以 CREATE_NO_WINDOW 后台拉起 vault_server.py，等待端口就绪后打开浏览器
- 可选同时启动游戏内悬浮窗桥接（GameOverlay.ps1）
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

VAULT_ROOT = Path(__file__).resolve().parent
URL = "http://127.0.0.1:8766/"
PING_URL = "http://127.0.0.1:8766/api/ping"
LOG_PATH = VAULT_ROOT / "vault_server.log"


def is_alive() -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(PING_URL, timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def main() -> None:
    no_browser = "--no-browser" in sys.argv
    if not is_alive():
        py_exe = Path(sys.executable)
        if py_exe.name.lower() == "pythonw.exe":
            cand = py_exe.with_name("python.exe")
            if cand.exists():
                py_exe = cand
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        flags = 0x08000000 | 0x00000008  # CREATE_NO_WINDOW | DETACHED_PROCESS
        with LOG_PATH.open("a", encoding="utf-8") as lf:
            subprocess.Popen(
                [str(py_exe), "-u", str(VAULT_ROOT / "vault_server.py"), "--no-browser"],
                cwd=str(VAULT_ROOT),
                env=env,
                stdout=lf,
                stderr=lf,
                creationflags=flags,
                close_fds=True,
            )
        for _ in range(30):
            if is_alive():
                break
            time.sleep(0.25)

    if not no_browser:
        webbrowser.open(URL)


if __name__ == "__main__":
    main()
