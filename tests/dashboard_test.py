import asyncio
import json
import sqlite3
from contextlib import closing
from src.progress import today
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import dashboard


class DashboardTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.enterContext(patch.object(dashboard, "ROOT", self.root))

    def test_log_is_not_raw(self):
        (self.root / "10.log").write_text(
            "2026-05-25 19:45:17 user 主播 本周期本地计时 5分钟4秒\n"
            "2026-05-25 19:45:19 user secret access_key=example\n", encoding="utf-8")
        self.assertEqual(dashboard.recent(10), [["2026-05-25 19:45:17", "观看 主播 · 本轮计时 5分钟4秒"]])
        self.assertEqual(dashboard.recent(20), [])

    def test_old_state_expires(self):
        (self.root / ".feeder-status.json").write_text(json.dumps(dict(updated=1, accounts=[10])))
        self.assertFalse(dashboard.running(10))

    def test_watch_slots_belong_to_the_active_account_only(self):
        path = self.root / ".feeder-status.json"
        path.write_text(json.dumps(dict(updated=100, accounts=[10],
                                        watching={"10": dict(limit=2, targets=[1, 2])})))
        with patch("dashboard.time.time", return_value=104):
            self.assertEqual(dashboard.runtime(10), (True, 2, [1, 2]))
            self.assertEqual(dashboard.runtime(20), (False, None, []))
        with patch("dashboard.time.time", return_value=120):
            self.assertEqual(dashboard.runtime(10), (False, None, []))

    def test_pause_only_for_current_account_and_day(self):
        self.assertEqual(dashboard.interaction_notice(10), "")
        with closing(sqlite3.connect(self.root / "interactions.sqlite3")) as db, db:
            db.execute("CREATE TABLE pauses (account INTEGER, day TEXT, code INTEGER)")
            db.execute("INSERT INTO pauses VALUES (10,?, -352)", (today().isoformat(),))
            db.execute("INSERT INTO pauses VALUES (20,'2020-01-01', -352)")
        self.assertIn("-352", dashboard.interaction_notice(10))
        self.assertEqual(dashboard.interaction_notice(20), "")

    async def test_poll_uses_cached_account_data(self):
        (self.root / "users.yaml").write_text("USERS:\n  - access_key: mock_secret\n")
        fetch = AsyncMock(return_value=dict(mid=10, rows=[]))
        with patch.object(dashboard, "fetch_account", fetch):
            monitor = dashboard.Monitor()
            for _ in range(2):
                res = await monitor.status(SimpleNamespace(query={}))
                self.assertNotIn("mock_secret", res.text)
                self.assertFalse(json.loads(res.text)["running"])
            fetch.assert_awaited_once()
