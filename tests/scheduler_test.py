"""用独立事件控制两个房间的结算顺序，不连接真实直播间。"""

import asyncio
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from src.interactions import Interactions
from src.progress import today
from src.scheduler import LiveScheduler
from src.user import BiliUser


def medal(target):
    return {"medal": {"target_id": target}, "room_info": {"room_id": target + 100},
            "anchor_info": {"nick_name": str(target)}, "live_status": 1}


def progress(lit=True, rounds=0, likes=0):
    return {"date": today(), "is_lighted": lit, "storage_full": 0,
            "task": {"done": False, "title": "观看", "subtitle": "", "reward": "",
                     "rounds": rounds, "minutes": 15, "limit": 10},
            "like": {"count": 30, "done": False, "rounds": likes, "limit": 10,
                     "title": "点赞", "reward": "", "subtitle": "" if lit else "仅点亮"}}


class SchedulerTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch.object(BiliUser, "_load_fansmedal_weights", return_value={}):
            self.u = u = BiliUser("mock", config={"WATCH_CONCURRENCY": 2})
        self.addAsyncCleanup(u.session.close)
        u.mid = 1
        u.log = Mock()
        u.api = AsyncMock()
        u.api.getRoomInfo.return_value = None
        u.interactions = Interactions(u, Path(temp.name) / "db")
        u.interactions.matches_room = AsyncMock(return_value=True)
        u.getMedals = AsyncMock()
        u.medalsNeedDo = [medal(1), medal(2), medal(3)]
        u._progress = AsyncMock(return_value=progress())
        self.s = LiveScheduler(u)
        self.s.restore_usage()
        await self.s.scan()

    async def test_concurrent_fill_dedup_and_replace_only_finished(self):
        u, s = self.u, self.s
        done = {t: asyncio.Event() for t in s.live}
        entered = []

        async def run(m, before, seconds):
            t = m["medal"]["target_id"]
            entered.append(t)
            await done[t].wait()
            u.spent_seconds[t] = seconds
            return True

        u._watch_room_with_checks = run
        async with asyncio.TaskGroup() as group:
            await s.fill(group)
            await s.fill(group)
            await asyncio.sleep(0)
            self.assertEqual(entered, [1, 2])
            self.assertEqual(u.active_watches, {1: 101, 2: 102})
            s.changed.clear()
            done[2].set()
            await asyncio.wait_for(s.changed.wait(), timeout=1)
            await s.fill(group)
            await asyncio.sleep(0)
            self.assertEqual(entered, [1, 2, 3])
            self.assertEqual(set(u.active_watches), {1, 3})
            for event in done.values():
                event.set()
        self.assertFalse(u.active_watches)

    async def test_serial_limit_and_failure_cooldown(self):
        u, s = self.u, self.s
        u.watch_concurrency = 1
        u._watch_room_with_checks = AsyncMock(side_effect=[TimeoutError(), True])
        async with asyncio.TaskGroup() as group:
            await s.fill(group)
        self.assertIn(1, s.cooldown)
        async with asyncio.TaskGroup() as group:
            await s.fill(group)
            self.assertEqual(set(u.active_watches), {2})

    async def test_confirm_replay_before_releasing_room(self):
        u, s = self.u, self.s
        u.active_watches[5] = 105
        for info in (None, {"room_info": {"uid": 6, "room_id": 105, "live_status": 2}}):
            u.api.getRoomInfo.return_value = info
            await s.scan()
            self.assertFalse(u.ended_watches)
        u.api.getRoomInfo.return_value = {"room_info": {"uid": 5, "room_id": 105, "live_status": 2}}
        await s.scan()
        self.assertEqual(u.ended_watches, {5})
        with patch("src.user.asyncio.sleep", AsyncMock()):
            await s.watch_one(medal(5), progress(), 960)
        u.api.entryRoom.assert_not_called()
        self.assertFalse(u.active_watches)
        self.assertFalse(u.ended_watches)

    async def test_same_room_not_twice_and_recheck_live(self):
        u, s = self.u, self.s
        s.live[2]["room_info"]["room_id"] = 101
        u.interactions.matches_room.side_effect = [True, False]
        u._watch_room_with_checks = AsyncMock(return_value=True)
        async with asyncio.TaskGroup() as group:
            await s.fill(group)
            self.assertEqual(set(u.active_watches), {1})
        u._watch_room_with_checks.assert_awaited_once()

    async def test_all_lights_before_rewards_even_when_watch_slots_busy(self):
        u, s = self.u, self.s
        u.config.update(AUTO_LIGHT=1, AUTO_LIKE=1)
        u.active_watches.update({4: 104, 5: 105})
        u.medalsNeedDo.append(medal(1))
        lit = {1}
        actions = []

        async def read(m):
            return progress(lit=m["medal"]["target_id"] in lit)

        async def act(m, row, *, light_only=False):
            t = m["medal"]["target_id"]
            actions.append((t, light_only))
            if light_only:
                lit.add(t)
            return progress()

        u._progress = read
        u.interactions.run = act
        await s.scan()
        await s.interact()
        self.assertEqual(actions, [(2, True), (3, True), (1, False), (2, False), (3, False)])

    async def test_scan_continues_during_interaction_and_discards_stale_queue(self):
        u, s = self.u, self.s
        u.config.update(AUTO_LIGHT=1, AUTO_LIKE=1)
        u._progress.return_value = progress(lit=False)
        started = asyncio.Event()
        release = asyncio.Event()

        async def act(*args, **kwargs):
            started.set()
            await release.wait()
            return progress()

        u.interactions.run = AsyncMock(side_effect=act)
        task = asyncio.create_task(s.interact())
        await asyncio.wait_for(started.wait(), timeout=1)
        u.medalsNeedDo = [medal(6)]
        await s.scan()
        release.set()
        await task
        u.interactions.run.assert_awaited_once()
        self.assertEqual(list(s.live), [6])
        self.assertTrue(s.actions_due.is_set())

    async def test_paused_interaction_does_not_stop_watching(self):
        u, s = self.u, self.s
        u.config.update(AUTO_LIGHT=1, AUTO_LIKE=1)
        u.interactions.paused_day = today()
        u.interactions.run = AsyncMock()
        u._watch_room_with_checks = AsyncMock(return_value=True)
        await s.interact()
        u.interactions.run.assert_not_awaited()
        async with asyncio.TaskGroup() as group:
            await s.fill(group)
        self.assertEqual(u._watch_room_with_checks.await_count, 2)

    async def test_no_watches_if_disabled(self):
        u, s = self.u, self.s
        u.daily_seconds = 0
        async with asyncio.TaskGroup() as group:
            await s.fill(group)
        self.assertFalse(u.active_watches)
        u.api.entryRoom.assert_not_called()

    async def test_pending_likes_defer_only_the_same_room(self):
        u, s = self.u, self.s
        u.config.update(AUTO_LIKE=1)
        u._watch_room_with_checks = AsyncMock(return_value=True)
        u.interactions.run = AsyncMock(return_value=progress())
        u._progress.side_effect = lambda m: progress(likes=0 if m["medal"]["target_id"] == 1 else 2)
        async with asyncio.TaskGroup() as group:
            await s.fill(group)
            self.assertEqual(set(u.active_watches), {2, 3})
        await s.interact()
        u.interactions.run.assert_awaited_once()
        async with asyncio.TaskGroup() as group:
            await s.fill(group)
            self.assertIn(1, u.active_watches)

    async def test_completed_daily_usage_survives_restart_and_resets(self):
        u, s = self.u, self.s
        u.spent_seconds[1] = u.daily_seconds
        s.save_usage(today(), 1)
        u.spent_seconds.clear()
        LiveScheduler(u).restore_usage()
        self.assertEqual(u.spent_seconds, {1: 1920})
        self.assertIsNone(await u._next_room(candidates=[medal(1)]))
        u.watch_day -= timedelta(days=1)
        u.reset_watch_day()
        self.assertFalse(u.spent_seconds)
        u.mid = 2
        s.restore_usage()
        self.assertFalse(u.spent_seconds)

    async def test_cancellation_cleans_up_workers(self):
        u, s = self.u, self.s
        started = asyncio.Event()

        async def watch(*args):
            started.set()
            await asyncio.Event().wait()

        u._watch_room_with_checks = watch
        main = asyncio.create_task(s.run())
        await asyncio.wait_for(started.wait(), timeout=1)
        main.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await main
        self.assertFalse(u.active_watches)
