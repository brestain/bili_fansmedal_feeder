"""同一账号的直播调度。互动串行，观看按可用名额独立补位。"""

import asyncio
from contextlib import closing
import sqlite3
from time import monotonic

from .interactions import next_action
from .progress import today


class LiveScheduler:
    def __init__(self, user):
        self.user = user
        self.live = {}
        self.cooldown = {}
        self.changed = asyncio.Event()
        self.actions_due = asyncio.Event()
        self.likes_checked = set()
        self.first_scan = True

    def restore_usage(self):
        u = self.user
        with closing(sqlite3.connect(u.interactions.database, timeout=1)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS watch_usage (
                account INTEGER, day TEXT, target INTEGER, seconds INTEGER,
                PRIMARY KEY (account, day, target))""")
            day = today().isoformat()
            db.execute("DELETE FROM watch_usage WHERE day < ?", (day,))
            u.spent_seconds.update(db.execute(
                "SELECT target,seconds FROM watch_usage WHERE account=? AND day=?", (u.mid, day)))

    def save_usage(self, day, target):
        u = self.user
        if day != u.watch_day:
            return
        with closing(sqlite3.connect(u.interactions.database, timeout=1)) as db, db:
            db.execute("INSERT OR REPLACE INTO watch_usage VALUES (?,?,?,?)",
                       (u.mid, day.isoformat(), target, u.spent_seconds.get(target, 0)))

    async def scan(self):
        u = self.user
        await u.getMedals(verbose=u.verbose_log, show_details=self.first_scan)
        self.first_scan = False
        live = {}
        for medal in u.medalsNeedDo:
            target = medal["medal"]["target_id"]
            if u.allowed(target) and medal.get("live_status") == 1:
                live.setdefault(target, medal)
        self.live = live
        self.likes_checked.clear()
        self.changed.set()
        self.actions_due.set()
        # 榜单中暂时缺少房间不能证明下播，需再核实归属与直播状态。
        for target, room in list(u.active_watches.items()):
            if target in live:
                continue
            info = (await u.api.getRoomInfo(room) or {}).get("room_info") or {}
            if (info.get("room_id") == room and info.get("uid") == target
                    and info.get("live_status") in (0, 2) and u.active_watches.get(target) == room):
                u.ended_watches.add(target)

    async def interact(self):
        u = self.user
        live = self.live
        if not u._likes_enabled() or u.interactions.paused_day == today():
            return

        # 先点亮所有需要点亮的房间，再串行处理奖励。只开一个浏览器。
        rewards = []
        for medal in live.values():
            if live is not self.live or u.interactions.paused_day == today():
                return
            row = await u._progress(medal)
            action = next_action(row, False, u.config)
            if action and action[0] == "light":
                row = await u.interactions.run(medal, row, light_only=True)
                if row and row["is_lighted"] == 1:
                    self.changed.set()
                action = next_action(row, False, u.config)
            if action and action[0] == "like":
                rewards.append(medal)
        for medal in rewards:
            if live is not self.live or u.interactions.paused_day == today():
                return
            # 队列里其他房间可能已花费数分钟，重新获取轮次和储蓄。
            row = await u._progress(medal)
            action = next_action(row, False, u.config)
            if action and action[0] == "like":
                await u.interactions.run(medal, row)
            # 即使这一轮点赞没获确认，也不能阻塞该房间的观看。
            if live is self.live:
                self.likes_checked.add(medal["medal"]["target_id"])
                self.changed.set()

    async def interaction_loop(self):
        while True:
            await self.actions_due.wait()
            self.actions_due.clear()
            try:
                await self.interact()
            except Exception as exc:
                self.user.log.warning(f"直播互动检查中断（{type(exc).__name__}），等待下次扫描")

    async def scan_loop(self):
        while True:
            try:
                await self.scan()
            except Exception as exc:
                self.live = {}
                self.user.log.warning(f"开播扫描失败（{type(exc).__name__}），稍后重新检查")
            await asyncio.sleep(180)

    async def watch_one(self, medal, before, seconds):
        u = self.user
        target = medal["medal"]["target_id"]
        try:
            result = await u._watch_room_with_checks(medal, before, seconds)
            if result is False:
                self.cooldown[target] = monotonic() + u.watch_cycle_seconds
                u.log.warning(f"主播 {target} 心跳失败，暂缓一个周期，继续其他房间")
        except Exception as exc:
            self.cooldown[target] = monotonic() + u.watch_cycle_seconds
            u.log.warning(f"主播 {target} 观看中断（{type(exc).__name__}），继续其他房间")
        finally:
            u.active_watches.pop(target, None)
            u.ended_watches.discard(target)
            try:
                self.save_usage(before["date"], target)
            except sqlite3.Error:
                u.log.warning("本轮观看时长未写入数据库，进程内仍保留计时")
            self.changed.set()

    async def fill(self, group):
        u = self.user
        if not u.daily_seconds or len(u.active_watches) >= u.watch_concurrency:
            return
        # 相同用时沿用勋章墙的权重、等级顺序。未观看的主播优先拿到首轮。
        u.reset_watch_day()
        candidates = sorted(self.live.items(), key=lambda item: u.spent_seconds.get(item[0], 0))
        for target, medal in candidates:
            if len(u.active_watches) >= u.watch_concurrency:
                break
            if target in u.active_watches or self.cooldown.get(target, 0) > monotonic():
                continue
            room = medal["room_info"]["room_id"]
            if not room or room in u.active_watches.values():
                continue
            selected = await u._next_room(candidates=[medal])
            if not selected:
                continue
            # 避免同一主播的网页点赞和观看结算重叠，其他主播仍可补位。
            if (u._likes_enabled() and u.interactions.paused_day != today()
                    and target not in self.likes_checked
                    and next_action(selected[1], False, u.config)):
                continue
            if not await u.interactions.matches_room(target, room, 1):
                continue
            if self.live.get(target) is not medal or selected[1]["date"] != today():
                continue
            u.active_watches[target] = room
            group.create_task(self.watch_one(*selected))

    async def run(self):
        u = self.user
        if u.daily_seconds:
            try:
                self.restore_usage()
            except sqlite3.Error:
                u.log.warning("无法读取观看时长，为避免超出上限，暂停观看，互动仍可执行")
                u.daily_seconds = 0
        u.log.info(f"开始直播调度，每账号最多同时观看 {u.watch_concurrency} 间，互动串行")
        async with asyncio.TaskGroup() as group:
            group.create_task(self.scan_loop())
            if u._likes_enabled():
                group.create_task(self.interaction_loop())
            while True:
                await self.changed.wait()
                self.changed.clear()
                try:
                    await self.fill(group)
                except Exception as exc:
                    u.log.warning(f"本轮观看调度异常（{type(exc).__name__}），下次扫描重试")
