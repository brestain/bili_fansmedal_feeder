"""仅使用内存中的接口示例。运行 python -m unittest discover -s tests -p '*_test.py'。"""

import unittest
from contextlib import redirect_stdout
from io import StringIO
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

from src.progress import BEIJING, compare, describe, snapshot, today, watch_task
from src.user import BiliUser
from check_medal_progress import balances


def detail(uid=10, *, lit=False, done=False, feed=0):
    return {
        "has_fans_medal": True,
        "my_fans_medal": {
            "uid": 1, "target_id": uid, "is_lighted": int(lit),
            "today_feed": feed, "level": 2, "intimacy": 3, "next_intimacy": 5,
        },
        "user_task": {"task_list": [
            {"tag": "pay_task", "done": True},
            {"tag": "watch", "title": "观看25分钟" if lit else "观看15分钟",
             "desc": "+1500亲密度" if lit else "仅点亮", "done": done,
             "cur_progress": 1500 if done else 0},
        ]},
    }


def active(done=False, saved=0, full=False, lit=True, quota="0/2"):
    return {
        "is_lighted": lit, "free_intimacy": saved, "reach_free_intimacy_limit": full,
        "task_info": [{"jump_type": "watchLive", "title": "观看直播满15分钟",
                       "sub_title": f"每日上限 {quota}", "add_text": "亲密度+1",
                       "is_done": done}] if lit else [{"jump_type": "like"}],
    }


def room(uid):
    return {
        "medal": {"target_id": uid, "today_feed": 0, "level": 2},
        "room_info": {"room_id": uid + 100},
        "anchor_info": {"nick_name": str(uid)}, "live_status": 1,
    }


class ProgressTest(unittest.TestCase):
    def test_old_units_do_not_imply_credit(self):
        before = snapshot(detail(), 1, 10, active())
        after = snapshot(detail(lit=True, done=True), 1, 10, active(done=True))
        self.assertIn("观看直播满15分钟", describe(before))
        self.assertIn("已完成", describe(after))
        self.assertNotIn("+1500亲密度", describe(after))
        self.assertIn("未观察到", compare(before, after))

    def test_level_up_and_day_change(self):
        before = snapshot(detail(), 1, 10, active())
        after = dict(before, level=3, intimacy=1, today_feed=6)
        self.assertIn("增加 6", compare(before, after))
        self.assertIn("跨", compare(after, dict(before, date=today() + timedelta(days=1))))
        self.assertIn("无法确认", compare(before, dict(after, today_feed=None)))

    def test_unknown_task(self):
        for rows in (None, [], [None], [{"tag": "pay_task"}],
                     [{"jump_type": "watchLive", "is_done": "false"}], [{"jump_type": "watchLive"}] * 2):
            self.assertIsNone(watch_task({"task_info": rows}).get("done"))

    def test_legacy_complete_but_new_task_still_available(self):
        row = snapshot(detail(done=True), 1, 10, active(quota="1/2"))
        self.assertFalse(row["task"]["done"])
        self.assertIn("1/2", describe(row))
        self.assertEqual(row["task"]["minutes"], 15)
        self.assertTrue(watch_task(active(quota="2/2"))["done"])

    def test_storage_is_not_level_credit(self):
        data = dict(detail(), uinfo_medal={"ruid": 10, "score": 13})
        start = snapshot(data, 1, 10, active())
        end = snapshot(data, 1, 10, active(saved=1, quota="1/2"))
        message = compare(start, end)
        self.assertIn("观看任务完成 1 轮", message)
        self.assertIn("储蓄亲密度 +1", message)
        self.assertIn("勋章总分未变", message)
        self.assertNotIn("今日亲密度增加", message)
        self.assertIn("勋章总分 +6", compare(end, dict(end, free_intimacy=0, score=19, today_feed=6)))

    def test_wrong_identity(self):
        for account, target in [(2, 10), (1, 11)]:
            with self.assertRaises(ValueError):
                snapshot(detail(), account, target, active())


class ScheduleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.object(BiliUser, "_load_fansmedal_weights", return_value={}):
            self.user = BiliUser("mock", config={"WATCH_CYCLE_MINUTES": 7, "WATCHINGLIVE": 25})
        self.addAsyncCleanup(self.user.session.close)
        self.user.log = Mock()
        self.user.mid = 1
        self.user.api = AsyncMock()
        self.user.api.u = self.user
        self.user.api.getActivatedMedalInfo.return_value = active()
        self.user.medalsNeedDo = [room(10), room(20)]

    async def test_skip_done_without_credit_and_accept_pending_with_other_income(self):
        self.user.api.getActivatedMedalInfo.side_effect = [active(done=True), active()]
        self.user.api.getMedalsInfoByUid.side_effect = [
            detail(lit=True, done=True), detail(20, feed=45),
        ]

        async def medals(**kwargs):
            for m in [room(10), dict(room(20), medal={"target_id": 20, "level": 2, "today_feed": 45}),
                      dict(room(30), live_status=2)]:
                yield m

        self.user.api.getFansMedalandRoomID = medals
        await self.user.getMedals(False, False)
        self.assertEqual(len(self.user.medalsNeedDo), 2)
        selected, before, seconds = await self.user._next_room()
        self.assertEqual((selected["medal"]["target_id"], seconds), (20, 420))
        self.assertFalse(before["task"]["done"])

    async def test_skip_unlit_and_full(self):
        self.user.api.getMedalsInfoByUid.side_effect = [detail(), detail(20)]
        self.user.api.getActivatedMedalInfo.side_effect = [active(lit=False), active(full=True)]
        self.assertIsNone(await self.user._next_room())
        self.user.api.entryRoom.assert_not_called()

    async def test_unknown_and_error_skip(self):
        self.user.api.getActivatedMedalInfo.return_value = {"task_info": []}
        self.user.api.getMedalsInfoByUid.side_effect = [TimeoutError(), dict(detail(20), user_task=None)]
        self.assertIsNone(await self.user._next_room())
        self.user.api.entryRoom.assert_not_called()

    async def test_balances(self):
        async def medals():
            for uid in (10, 10, 20, 30, 40):
                yield room(uid)

        self.user.api.getFansMedalandRoomID = medals
        self.user.api.getActivatedMedalInfo.side_effect = [
            dict(active(saved=3), name="主播A"), active(), {}, TimeoutError()
        ]
        out = StringIO()
        with patch("check_medal_progress.asyncio.sleep", AsyncMock()), redirect_stdout(out):
            await balances(self.user.api)
        self.assertIn("主播A 储蓄 3", out.getvalue())
        self.assertIn("共 4 枚，有储蓄 1 枚，余额未知 2 枚", out.getvalue())

    async def test_new_panel_and_config(self):
        self.user.daily_seconds = 32 * 60
        self.user.watch_cycle_seconds = 16 * 60
        self.user.api.getMedalsInfoByUid.return_value = detail(lit=True, done=True)
        self.user.api.getActivatedMedalInfo.side_effect = [
            active(), active(saved=1, quota="1/2"), active(saved=2, quota="2/2")
        ]
        self.user.medalsNeedDo = [room(10)]
        self.assertEqual((await self.user._next_room())[2], 960)
        self.user.spent_seconds[10] = 960
        self.assertEqual((await self.user._next_room())[2], 960)
        self.assertIsNone(await self.user._next_room())

    async def test_zero_disables(self):
        self.user.daily_seconds = 0
        self.user.isLogin = True
        self.user.watchinglive = AsyncMock()
        await self.user.start()
        self.user.watchinglive.assert_not_called()

    async def test_cap_and_reset(self):
        self.user.api.getMedalsInfoByUid.return_value = detail()
        self.user.spent_seconds = {10: 1260, 20: 1500}
        self.assertEqual((await self.user._next_room())[2], 240)
        self.user.spent_seconds[10] = 1500
        self.assertIsNone(await self.user._next_room())
        self.user.watch_day -= timedelta(days=1)
        self.assertEqual((await self.user._next_room())[2], 420)

    async def test_next_phase_and_delayed_completion(self):
        self.user.medalsNeedDo = [room(10)]
        self.user.api.getMedalsInfoByUid.side_effect = [
            detail(), detail(lit=True), detail(lit=True, done=True),
        ]
        self.user.api.getActivatedMedalInfo.side_effect = [active(lit=False), active(), active(done=True)]
        self.assertIsNone(await self.user._next_room())
        self.assertIsNotNone(await self.user._next_room())
        self.assertIsNone(await self.user._next_room())

    async def test_day_changed_before_entry(self):
        before = snapshot(detail(), 1, 10, active())
        before["date"] -= timedelta(days=1)
        await self.user._watch_room_with_checks(room(10), before, 420)
        self.user.api.entryRoom.assert_not_called()
        self.assertEqual(self.user.spent_seconds, {})

    async def test_failure_counts_time_without_asserting_credit(self):
        before = snapshot(detail(), 1, 10, active())
        self.user.api.entryRoom.return_value = {}
        self.user.api.heartbeat.side_effect = TimeoutError()
        with patch("src.user.asyncio.sleep", AsyncMock()), patch("src.user.monotonic", side_effect=[0, 12]), \
                patch("src.user.datetime") as dt:
            dt.now.return_value = datetime.combine(today(), datetime.min.time(), tzinfo=BEIJING)
            self.assertFalse(await self.user._watch_room_with_checks(room(10), before, 420))
        self.assertEqual(self.user.spent_seconds[10], 12)
        self.user.api.getMedalsInfoByUid.assert_not_called()

    async def test_no_growth_bounds_attempts_without_liking(self):
        self.user.medalsNeedDo = [room(10)]
        self.user.api.getMedalsInfoByUid.return_value = detail()
        self.user.api.entryRoom.return_value = {}
        self.user.api.heartbeat.return_value = {}
        clock = 0

        async def sleep(seconds):
            nonlocal clock
            clock += seconds

        with patch("src.user.monotonic", lambda: clock), patch("src.user.asyncio.sleep", sleep), \
                patch("src.user.datetime") as dt:
            dt.now.return_value = datetime.combine(today(), datetime.min.time(), tzinfo=BEIJING)
            for duration in (420, 420, 420, 240):
                args = await self.user._next_room()
                self.assertEqual(args[2], duration)
                self.assertTrue(await self.user._watch_room_with_checks(*args))
            self.assertIsNone(await self.user._next_room())
        self.user.api.likeInteractV3.assert_not_called()
        self.assertEqual(self.user.spent_seconds[10], 1500)


if __name__ == "__main__":
    unittest.main()
