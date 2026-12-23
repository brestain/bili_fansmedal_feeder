"""网页测试使用本地替身，不读取真实登录文件或点击真实页面。"""

from contextlib import asynccontextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.api import BiliApiError
from src.browser_likes import BrowserError, check_room, like_on_page, login_cookies
from src.progress import today


ROOM = dict(room_id=100, short_id=7, uid=10, live_status=1)


class BrowserLikesTest(unittest.IsolatedAsyncioTestCase):
    def test_allow_real_room_and_its_short_id(self):
        for suffix in ("100", "7", "7/?from=test"):
            check_room("https://live.bilibili.com/" + suffix, ROOM, 10, 100)
        for url in ("https://example.com/7", "https://live.bilibili.com/70",
                    "http://live.bilibili.com/7", "https://live.bilibili.com/7/8"):
            with self.assertRaises(BrowserError):
                check_room(url, ROOM, 10, 100)
        for change in (dict(uid=11), dict(room_id=101), dict(live_status=0), dict(short_id=0)):
            with self.assertRaises(BrowserError):
                check_room("https://live.bilibili.com/7", {**ROOM, **change}, 10, 100)

    def test_login_file_must_match_viewer(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            data = dict(mid=1, cookie_info=dict(cookies=[dict(name="SESSDATA", value="sample")]))
            (root / "login_info.json").write_text(json.dumps(dict(data=data)))
            cookies = login_cookies(1, root)
            self.assertTrue(cookies[0]["secure"])
            self.assertEqual(cookies[0]["domain"], ".bilibili.com")
            with self.assertRaises(BrowserError):
                login_cookies(2, root)
            (root / "login_info_1.json").write_text("invalid")
            with self.assertRaises(BrowserError):
                login_cookies(1, root)

    def setUp(self):
        self.page = Mock(url="https://live.bilibili.com/7")
        self.button = AsyncMock()
        self.user = Mock()
        self.user.interactions.paused_day = None

        @asynccontextmanager
        async def button(*args):
            yield self.page, self.button, ROOM

        self.enterContext(patch("src.browser_likes.open_button", button))
        self.sleep = self.enterContext(patch("src.browser_likes.asyncio.sleep", AsyncMock()))

    def report(self, count, code=0):
        url = f"https://api.live.bilibili.com/x/like/likeReportV3?click_time={count}"
        response = SimpleNamespace(status=200, url=url, json=AsyncMock(return_value={"code": code}))
        self.page.on.call_args.args[1](response)

    async def test_split_counts_do_not_trigger_more_clicks(self):
        async def clicked(**kwargs):
            if self.button.click.await_count in (12, 30):
                self.report(4)

        self.button.click.side_effect = clicked
        await like_on_page(self.user, 10, 100, today(), 30)
        self.assertEqual(self.button.click.await_count, 30)
        self.assertIn("已确认上报 8 赞", self.user.log.info.call_args.args[0])

    async def test_delayed_final_report_is_counted_without_extra_clicks(self):
        elapsed = 0

        async def delay(seconds):
            nonlocal elapsed
            if self.button.click.await_count == 30:
                elapsed += seconds
                if elapsed == 0.5:
                    self.report(27)
                elif elapsed == 12:
                    self.report(3)

        self.sleep.side_effect = delay
        await like_on_page(self.user, 10, 100, today(), 30)
        self.assertEqual(self.button.click.await_count, 30)
        self.assertEqual(elapsed, 12)
        self.assertIn("已确认上报 30 赞", self.user.log.info.call_args.args[0])

    async def test_no_report_times_out_without_resending(self):
        await like_on_page(self.user, 10, 100, today(), 30)
        self.assertEqual(self.button.click.await_count, 30)
        self.assertIn("已确认上报 0 赞", self.user.log.info.call_args.args[0])

    async def test_stop_on_rejected_click(self):
        self.button.click.side_effect = lambda **kwargs: self.report(1, -352)
        with self.assertRaises(BiliApiError) as exc:
            await like_on_page(self.user, 10, 100, today(), 30)
        self.assertEqual(exc.exception.code, -352)
        self.button.click.assert_awaited_once()

    async def test_stop_on_redirect(self):
        async def redirected(**kwargs):
            self.page.url = "https://live.bilibili.com/8"

        self.button.click.side_effect = redirected
        with self.assertRaises(BrowserError):
            await like_on_page(self.user, 10, 100, today(), 30)
        self.button.click.assert_awaited_once()

    async def test_no_click_if_paused(self):
        self.user.interactions.paused_day = today()
        with self.assertRaises(BrowserError):
            await like_on_page(self.user, 10, 100, today(), 30)
        self.button.click.assert_not_awaited()
