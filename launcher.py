"""Windows 一键启动。仅使用本项目的虚拟环境，不改动用户配置。"""

import ctypes
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parent
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
HOST, PORT = "127.0.0.1", 8765
URL = f"http://{HOST}:{PORT}/"


class LaunchError(Exception):
    pass


def dashboard_ready():
    # Windows 在本机端口未监听时可能需要两秒以上才返回连接被拒绝。
    conn = HTTPConnection(HOST, PORT, timeout=4)
    try:
        conn.request("GET", "/")
        response = conn.getresponse()
        if response.status == 200 and "<title>运行概览 · 粉丝团助手</title>".encode() in response.read(1024):
            return True
    except ConnectionRefusedError:
        return False
    except (HTTPException, OSError):
        pass
    finally:
        conn.close()
    raise LaunchError(f"端口 {PORT} 已占用或看板无响应。请检查后重试。")


def main_ready():
    import _winapi

    try:
        state = json.loads((ROOT / ".feeder-status.json").read_text(encoding="utf-8"))
        if not (0 <= time.time() - state["updated"] < 18 and state["accounts"]):
            return False
        # 强制结束后可能还留着新鲜的状态文件。只申请等待权限，确认进程仍在运行。
        handle = _winapi.OpenProcess(0x00100000, False, state["pid"])
        try:
            return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
        finally:
            _winapi.CloseHandle(handle)
    except (OSError, KeyError, ValueError, TypeError, OverflowError):
        return False


def ensure_service(script, ready):
    if ready():
        return
    proc = subprocess.Popen(
        [str(PYTHON), "-B", "-u", str(ROOT / script)],
        cwd=ROOT, env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    deadline = time.monotonic() + 40
    while proc.poll() is None and time.monotonic() < deadline:
        if ready():
            return
        time.sleep(0.5)
    raise LaunchError(f"{script} 未能就绪。请检查依赖和 users.yaml，或在终端单独运行该脚本查看错误。")


def launch():
    import msvcrt

    if not PYTHON.is_file() or not (ROOT / "users.yaml").is_file():
        raise LaunchError("缺少 .venv 或 users.yaml。请先按 README 完成安装和账号配置。")
    # 同时双击时仅一个启动器负责检查和启动，退出时系统释放文件锁。
    with (ROOT / ".launcher.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except PermissionError:
            return
        ensure_service("dashboard.py", dashboard_ready)
        ensure_service("main.py", main_ready)
        os.startfile(URL)


if __name__ == "__main__":
    try:
        launch()
    except (OSError, LaunchError) as exc:
        if sys.stderr is None:
            ctypes.windll.user32.MessageBoxW(None, str(exc), "B站粉丝团助手", 0x10)
        else:
            print(exc, file=sys.stderr)
        sys.exit(1)
