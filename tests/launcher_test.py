import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import launcher


@unittest.skipUnless(os.name == "nt", "Windows 启动入口")
class LauncherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(launcher, "ROOT", self.root))
        self.enterContext(patch.object(launcher, "PYTHON", Path(sys._base_executable)))
        self.browser = self.enterContext(patch.object(os, "startfile"))

    def test_missing_config(self):
        with self.assertRaises(launcher.LaunchError):
            launcher.launch()
        self.browser.assert_not_called()

    def test_stale_or_exited_process(self):
        status = self.root / ".feeder-status.json"
        state = dict(updated=time.time() - 60, accounts=[1], pid=os.getpid())
        status.write_text(json.dumps(state))
        self.assertFalse(launcher.main_ready())
        with subprocess.Popen([str(launcher.PYTHON), "-c", "pass"]) as child:
            child.wait(timeout=5)
        state.update(updated=time.time(), pid=child.pid)
        status.write_text(json.dumps(state))
        self.assertFalse(launcher.main_ready())

    def test_unrelated_server_is_rejected(self):
        with patch.object(launcher, "HTTPConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b"<title>Other</title>"
            with self.assertRaises(launcher.LaunchError):
                launcher.dashboard_ready()

    def test_cold_start_and_reuse(self):
        # 在临时目录启动两个独立进程，只使用回环地址和模拟状态文件。
        with socket.socket() as sock:
            sock.bind((launcher.HOST, 0))
            port = sock.getsockname()[1]
        url = f"http://{launcher.HOST}:{port}/"
        self.enterContext(patch.multiple(launcher, PORT=port, URL=url))
        (self.root / "users.yaml").touch()
        (self.root / "main.py").write_text("""
import json, os, time
from pathlib import Path
Path(".feeder-status.json").write_text(json.dumps(
    dict(updated=time.time(), pid=os.getpid(), accounts=[1])))
time.sleep(60)
""", encoding="utf-8")
        (self.root / "dashboard.py").write_text(f"""
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write("<title>运行概览 · 粉丝团助手</title>".encode())
HTTPServer(("127.0.0.1", {port}), Handler).serve_forever()
""", encoding="utf-8")
        popen = subprocess.Popen

        def spawn(*args, **kwargs):
            proc = popen(*args, **kwargs)
            self.addCleanup(proc.wait, timeout=5)
            self.addCleanup(proc.terminate)
            return proc

        with patch.object(subprocess, "Popen", side_effect=spawn) as start:
            launcher.launch()
            self.assertEqual(start.call_count, 2)
            self.browser.assert_called_once_with(url)
            launcher.launch()
            self.assertEqual(start.call_count, 2)
            self.assertEqual(self.browser.call_count, 2)
