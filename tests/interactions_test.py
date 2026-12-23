"""所有发送接口均使用替身，数据库存放在临时目录。"""

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

from src.api import BiliApi, BiliApiError, EMOTICONS
from src.interactions import Interactions, next_action
from src.progress import BEIJING, snapshot, today
from src.user import BiliUser


def panel(lit=True, likes=0, chat=0, full=False, watch=0):
    tasks = [
        {"jump_type": kind, "title": title, "is_done": False,
         "sub_title": f"每日上限 {done}/2" if lit else "仅点亮"}
        for kind, title, done in (
            ("like", "点赞30次", likes),
            ("sendDanmu", "发弹幕" if lit else "发弹幕10次", chat),
            ("watchLive", "观看直播满15分钟", watch),
        ) if lit or kind != "watchLive"
    ]
    active = dict(is_lighted=lit, reach_free_intimacy_limit=full, task_info=tasks)
    return snapshot(dict(has_fans_medal=True, my_fans_medal=dict(uid=1, target_id=10)), 1, 10, active)


def room(status=1):
    return dict(medal=dict(target_id=10), room_info=dict(room_id=100),
                anchor_info=dict(nick_name="主播"), live_status=status)


def info(status=0, target=10, room_id=100):
    return dict(room_info=dict(uid=target, live_status=status, room_id=room_id))


class InteractionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "test.sqlite3"
        self.clock = self.enterContext(patch("src.interactions.now"))
        self.clock.return_value = datetime.combine(today(), datetime.min.time(), BEIJING).replace(hour=2)
        self.enterContext(patch("src.interactions.asyncio.sleep", AsyncMock()))
        config = dict(AUTO_LIGHT=1, AUTO_LIKE=1, AUTO_DANMAKU=1)
        with patch.object(BiliUser, "_load_fansmedal_weights", return_value={}):
            self.u = BiliUser("mock", config=config)
        self.addAsyncCleanup(self.u.session.close)
        self.u.mid = 1
        self.u.log = Mock()
        self.u._progress = AsyncMock()
        self.u.interactions = self.jobs = Interactions(self.u, self.db)
        self.u.api = self.api = AsyncMock()
        self.api.getRoomInfo.return_value = info()
        self.api.getLitMedalRoomIds.return_value = {10: 100}
        self.u.medalsNeedDo = [room()]

        async def wall():
            for status in (1, 2, None, 0, 0):
                yield room(status)

        self.api.getFansMedalandRoomID = wall

    async def test_light_then_two_likes_and_watch(self):
        self.api.getRoomInfo.return_value = info(1)
        self.u._progress.side_effect = [panel(False), panel(), panel(likes=1), panel(likes=2)]
        _, before, seconds = await self.u._next_room(interact=True)
        self.assertEqual(self.api.likeInteractV3.await_args_list, [call(100, 10, 1, count=30)] * 3)
        self.assertTrue(before["like"]["done"])
        self.assertEqual(seconds, 960)
        self.api.sendDanmaku.assert_not_called()

    async def test_partial_likes_even_after_watch_budget(self):
        self.api.getRoomInfo.return_value = info(1)
        self.u.daily_seconds = 0
        self.u._progress.side_effect = [panel(likes=1), panel(likes=2)]
        self.assertIsNone(await self.u._next_room(interact=True))
        self.api.likeInteractV3.assert_awaited_once_with(100, 10, 1, count=30)

    async def test_browser_mode_stops_at_two_with_higher_limit(self):
        self.u.config["LIKE_MODE"] = "chrome"
        self.api.getRoomInfo.return_value = info(1)
        rows = [panel(likes=n) for n in range(3)]
        for row in rows:
            row["like"].update(done=False, limit=10)
        self.u._progress.side_effect = rows
        with patch("src.interactions.like_on_page", AsyncMock()) as submit:
            result = await self.jobs.run(room(), panel(False))
        self.assertEqual(submit.await_count, 3)
        self.assertEqual(result["like"]["rounds"], 2)
        self.api.likeInteractV3.assert_not_called()

    async def test_no_browser_fallback_or_retry_after_limit(self):
        self.api.getRoomInfo.return_value = info(1)
        self.api.likeInteractV3.side_effect = BiliApiError(-352, "blocked")
        with patch("src.interactions.like_on_page", AsyncMock()) as submit:
            await self.jobs.run(room(), panel(False))
            self.u.config["LIKE_MODE"] = "chrome"
            self.jobs.restore_pause()
            await self.jobs.run(room(), panel())
        submit.assert_not_called()

    async def test_no_credit_no_replay(self):
        self.api.getRoomInfo.return_value = info(1)
        self.u._progress.return_value = panel(False)
        for _ in range(2):
            self.assertIsNone(await self.u._next_room(interact=True))
        self.api.likeInteractV3.assert_awaited_once()
        self.api.sendDanmaku.assert_not_called()

    async def test_unchanged_like_does_not_prevent_watching(self):
        self.api.getRoomInfo.return_value = info(1)
        self.u._progress.return_value = panel()
        self.assertIsNotNone(await self.u._next_room(interact=True))
        self.api.likeInteractV3.assert_awaited_once()

    async def test_restriction_stops_interactions(self):
        self.api.getRoomInfo.return_value = info(1)
        self.api.likeInteractV3.side_effect = BiliApiError(-352, "rejected")
        await self.jobs.run(room(), panel())
        await self.jobs.scan_offline()
        self.api.getLitMedalRoomIds.assert_not_called()

    async def test_restart_keeps_pause_only_for_this_account_today(self):
        self.jobs.pause(-352)
        restored = Interactions(self.u, self.db)
        restored.restore_pause()
        self.assertEqual(restored.paused_day, today())
        await restored.run(room(0), panel(), chat=True)
        self.api.sendDanmaku.assert_not_called()
        self.u.mid = 2
        other = Interactions(self.u, self.db)
        other.restore_pause()
        self.assertIsNone(other.paused_day)
        self.u.mid = 1
        self.clock.return_value += timedelta(days=1)
        tomorrow = Interactions(self.u, self.db)
        tomorrow.restore_pause()
        self.assertIsNone(tomorrow.paused_day)

    async def test_distinct_emoticons_across_restart_and_two_rounds(self):
        self.u._progress.side_effect = [panel(), panel(chat=1), panel(chat=1), panel(chat=2), panel(chat=2)]
        await self.jobs.scan_offline()
        self.api.sendDanmaku.assert_awaited_once()
        await Interactions(self.u, self.db).scan_offline()
        await self.jobs.scan_offline()
        messages = [c.args[1] for c in self.api.sendDanmaku.await_args_list]
        self.assertEqual(len(messages), 2)
        self.assertEqual(len(set(messages)), 2)
        self.assertTrue(set(messages) <= set(EMOTICONS))
        self.api.likeInteractV3.assert_not_called()

    async def test_timeout_does_not_resend_after_restart(self):
        self.u._progress.return_value = panel()
        self.api.sendDanmaku.side_effect = TimeoutError()
        await self.jobs.scan_offline()
        await Interactions(self.u, self.db).scan_offline()
        self.api.sendDanmaku.assert_awaited_once()

    async def test_only_offline_and_matching_owner(self):
        for value in (info(1), info(2), info(None), info(target=11), info(room_id=101), None):
            self.api.getRoomInfo.return_value = value
            await self.jobs.run(room(0), panel(), chat=True)
        self.api.sendDanmaku.assert_not_called()
        self.assertFalse(self.db.exists())

    async def test_window_and_status_recheck(self):
        for hour, minute in [(1, 59), (6, 0), (22, 15)]:
            self.clock.return_value = self.clock.return_value.replace(hour=hour, minute=minute)
            await self.jobs.scan_offline()
        self.api.getLitMedalRoomIds.assert_not_called()
        self.clock.return_value = self.clock.return_value.replace(hour=5, minute=59)

        async def delayed(room_id):
            self.clock.return_value += timedelta(minutes=1)
            return info()

        self.api.getRoomInfo.side_effect = delayed
        await self.jobs.run(room(0), panel(), chat=True)
        self.api.getRoomInfo.assert_awaited_once()
        self.api.sendDanmaku.assert_not_called()

    async def test_filters_and_missing_mapping(self):
        self.u.whiteList = [20]
        await self.jobs.scan_offline()
        self.u.whiteList = [10]
        self.u.bannedList = [10]
        await self.jobs.scan_offline()
        self.u.bannedList = [0]
        self.api.getLitMedalRoomIds.return_value = {}
        await self.jobs.scan_offline()
        self.u._progress.assert_not_called()

    async def test_skip_ineligible_actions(self):
        for row in [panel(False), panel(full=True), panel(chat=2), dict(panel(), danmaku={}),
                    dict(panel(), date=today() - timedelta(days=1)), dict(panel(), is_lighted=None)]:
            self.assertIsNone(next_action(row, True, self.u.config))
        for chat in (False, True):
            self.assertIsNone(next_action(panel(), chat, {}))
        self.assertIsNone(next_action(panel(False), False, {"AUTO_LIKE": 1}))
        self.assertIsNone(next_action(panel(), False, {"AUTO_LIGHT": 1}))
        self.assertIsNone(next_action(panel(likes=2), False, self.u.config))

    async def test_night_only_start_does_not_watch(self):
        self.u.config.update(AUTO_LIGHT=0, AUTO_LIKE=0)
        self.u.daily_seconds = 0
        self.u.isLogin = True
        self.u.watchinglive = AsyncMock()
        self.jobs.night_loop = AsyncMock()
        await self.u.start()
        self.jobs.night_loop.assert_awaited_once()
        self.u.watchinglive.assert_not_called()

    async def test_room_goes_live_between_messages(self):
        self.api.getRoomInfo.side_effect = [info(), info(1)]
        self.u._progress.side_effect = [panel(), panel(chat=1), panel(chat=1)]
        await self.jobs.scan_offline()
        await self.jobs.scan_offline()
        self.api.sendDanmaku.assert_awaited_once()

    async def test_no_chat_if_confirmation_delayed(self):
        self.u._progress.return_value = panel()
        await self.jobs.scan_offline()
        await self.jobs.scan_offline()
        self.api.sendDanmaku.assert_awaited_once()

    async def test_lighting_counts_toward_like_or_fills_storage(self):
        self.api.getRoomInfo.return_value = info(1)
        self.u._progress.side_effect = [panel(likes=1), panel(likes=2, full=True)]
        after = await self.jobs.run(room(), panel(False))
        self.assertTrue(after["storage_full"])
        self.assertEqual(self.api.likeInteractV3.await_count, 2)

    async def test_database_isolated_by_account_target_and_day(self):
        first = self.jobs.reserve(today(), 10, "danmaku", 1)
        self.assertIn(first, EMOTICONS)
        self.assertIsNone(self.jobs.reserve(today(), 10, "danmaku", 1))
        self.assertIn(self.jobs.reserve(today(), 11, "danmaku", 1), EMOTICONS)
        self.u.mid = 2
        self.assertIn(self.jobs.reserve(today(), 10, "danmaku", 1), EMOTICONS)
        self.assertIn(self.jobs.reserve(today() + timedelta(days=1), 10, "danmaku", 1), EMOTICONS)

    async def test_http_limit_without_json_stops_other_rooms(self):
        for status in (412, 429):
            with self.subTest(status=status):
                session = MagicMock()
                response = session.post.return_value.__aenter__.return_value
                response.status = status
                response.json = AsyncMock(side_effect=ValueError("not JSON"))
                self.u.api = BiliApi(self.u, session)
                db = self.db.with_name(f"status-{status}.sqlite3")
                jobs = Interactions(self.u, db)
                jobs.matches_room = AsyncMock(return_value=True)
                await jobs.run(room(), panel(False))
                session.post.assert_called_once()
                response.json.assert_not_called()
                restored = Interactions(self.u, db)
                restored.restore_pause()
                self.assertEqual(restored.paused_day, today())
                restored.matches_room = AsyncMock(return_value=True)
                await restored.run(room(0), panel(), chat=True)
                restored.matches_room.assert_not_called()

    async def test_public_posts_once_no_transport_retry(self):
        session = MagicMock()
        api = BiliApi(self.u, session)
        response = session.post.return_value.__aenter__.return_value
        response.json = AsyncMock(side_effect=[TimeoutError(), {"code": 0, "data": {}}])
        with self.assertRaises(TimeoutError):
            await api.sendDanmaku(100, EMOTICONS[2])
        session.post.assert_called_once()
        self.assertEqual(session.post.call_args.kwargs["data"]["msg"], EMOTICONS[2])
        await api.likeInteractV3(100, 10, 1, count=30)
        self.assertEqual(session.post.call_args.kwargs["data"]["click_time"], 30)

    async def test_lit_panel_pagination(self):
        api = BiliApi(self.u, Mock())

        def item(uid, lit=1):
            return dict(medal=dict(uid=1, target_id=uid, is_lighted=lit), room_info=dict(room_id=uid+100))

        pages = [dict(special_list=[item(10)], list=[item(11, 0)], page_info=dict(total_page=2)),
                 dict(list=[item(12)], page_info=dict(total_page=2, has_more=True))]
        with patch.object(api, "_BiliApi__get", AsyncMock(side_effect=pages)):
            self.assertEqual(await api.getLitMedalRoomIds(), {10: 110, 12: 112})
