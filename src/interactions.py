"""按北京时间和任务面板执行免费互动。"""

import asyncio
from contextlib import closing
from datetime import datetime, timedelta
import random
from pathlib import Path
import sqlite3

from .api import EMOTICONS
from .browser_likes import BrowserError, like_on_page
from .progress import BEIJING, compare, describe


def now():
    return datetime.now(BEIJING)


def in_window():
    return 2 <= now().hour < 6


def next_action(row, chat, config):
    """返回任务类型和本次轮次（从 1 开始）。只识别已核对过的面板。"""
    if not row or row["date"] != now().date():
        return None
    task = row["danmaku" if chat else "like"]
    if task.get("done") is not False:
        return None
    if chat:
        if config.get("AUTO_DANMAKU") != 1 or not in_window() or task["title"] != "发弹幕":
            return None
    else:
        if task["count"] != 30:
            return None
        if row["is_lighted"] == 0 and task["subtitle"] == "仅点亮":
            return ("light", 1) if config.get("AUTO_LIGHT") == 1 else None
        if config.get("AUTO_LIKE") != 1:
            return None
    if row["is_lighted"] != 1 or row["storage_full"] != 0:
        return None
    completed, limit = task["rounds"], task["limit"]
    if completed is None or limit is None or completed >= min(2, limit):
        return None
    return ("danmaku" if chat else "like", completed + 1)


class Interactions:
    def __init__(self, user, database="interactions.sqlite3"):
        self.user = user
        self.database = database
        self.paused_day = None

    def pause(self, code):
        """同一账号收到明确限制后，重启也不再向其他房间重复提交。"""
        self.paused_day = now().date()
        self.user.log.warning(f"平台返回 {code}，今日暂停本账号的点赞和弹幕，观看不受此开关影响")
        try:
            with closing(sqlite3.connect(self.database, timeout=1)) as db, db:
                db.execute("""CREATE TABLE IF NOT EXISTS pauses (
                    account INTEGER PRIMARY KEY, day TEXT, code INTEGER)""")
                db.execute("INSERT OR REPLACE INTO pauses VALUES (?, ?, ?)",
                           (self.user.mid, self.paused_day.isoformat(), code))
        except sqlite3.Error:
            self.user.log.warning("无法保存暂停记录，当前进程仍暂停互动")

    def restore_pause(self):
        if not Path(self.database).is_file():
            return
        day = now().date()
        try:
            with closing(sqlite3.connect(self.database, timeout=1)) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pauses'").fetchone():
                    return
                row = db.execute("SELECT code FROM pauses WHERE account=? AND day=?",
                                 (self.user.mid, day.isoformat())).fetchone()
            if row:
                self.paused_day = day
                self.user.log.warning(f"今日已收到平台限制 {row[0]}，继续暂停点赞和弹幕")
        except sqlite3.Error:
            self.paused_day = day
            self.user.log.warning("无法核实互动记录，暂停点赞和弹幕")

    def reserve(self, day, target, kind, number):
        """先提交记录再发请求。即使断网或进程退出，也不重放同一轮。"""
        key = (day.isoformat(), self.user.mid, target, kind)
        with closing(sqlite3.connect(self.database, timeout=1)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                day TEXT, account INTEGER, target INTEGER, kind TEXT, round INTEGER, message TEXT,
                PRIMARY KEY (day, account, target, kind, round))""")
            db.execute("DELETE FROM attempts WHERE day < ?", (key[0],))
            message = ""
            if kind == "danmaku":
                used = {r[0] for r in db.execute(
                    "SELECT message FROM attempts WHERE day=? AND account=? AND target=? AND kind=?", key
                )}
                message = random.choice([m for m in EMOTICONS if m not in used])
            result = db.execute("INSERT OR IGNORE INTO attempts VALUES (?, ?, ?, ?, ?, ?)",
                                (*key, number, message))
            return message if result.rowcount == 1 else None

    async def matches_room(self, target, room, status):
        result = await self.user.api.getRoomInfo(room)
        info = (result or {}).get("room_info") or {}
        return (info.get("uid") == target and info.get("room_id") == room
                and info.get("live_status") == status)

    async def run(self, medal, before, chat=False, *, light_only=False):
        user = self.user
        target = medal["medal"]["target_id"]
        room = medal["room_info"]["room_id"]
        status = 0 if chat else 1
        if not user.allowed(target) or not room or medal.get("live_status") != status:
            return before
        try:
            while self.paused_day != now().date():
                action = next_action(before, chat, user.config)
                if not action:
                    break
                kind, number = action
                if light_only and kind != "light":
                    break
                label = {"light": "点赞点亮", "like": "点赞", "danmaku": "弹幕"}[kind]
                if not await self.matches_room(target, room, status):
                    user.log.info(f"主播 {target} 房间或开播状态变化，跳过{label}")
                    return None
                if self.paused_day == before["date"] or (chat and not in_window()):
                    return None
                message = self.reserve(before["date"], target, kind, number)
                if message is None:
                    break
                # SQLite 等待写锁时可能越过截止时间。
                if before["date"] != now().date() or (chat and not in_window()):
                    return None
                if chat:
                    await user.api.sendDanmaku(room, message)
                elif user.config.get("LIKE_MODE", "api") != "api":
                    await like_on_page(user, target, room, before["date"], before["like"]["count"])
                else:
                    await user.api.likeInteractV3(room, target, user.mid, count=before["like"]["count"])
                await asyncio.sleep(5)
                after = await user._progress(medal)
                if not after or after["date"] != before["date"]:
                    user.log.warning(f"主播 {target} {label}第 {number} 轮无法确认，停止本轮")
                    return None
                user.log.info(f"主播 {target} {label}第 {number} 轮 | {describe(after)} | {compare(before, after)}")
                confirmed = (after["is_lighted"] == 1 if kind == "light" else
                             (after[kind].get("rounds") or 0) >= number)
                if not confirmed:
                    user.log.warning(f"主播 {target} {label}未确认进度，不重复提交该轮")
                    return after
                before = after
                if chat:  # 下一轮等待下次扫描，避免连续发送
                    break
        except BrowserError as exc:
            user.log.warning(f"主播 {target} 网页互动中止（{exc}），不重发")
        except Exception as exc:
            code = getattr(exc, "code", None)
            user.log.warning(f"主播 {target} 互动中断（{type(exc).__name__}，错误码 {code}），不重发")
            if code in (-352, -412, -101, 10030, 412, 429):
                self.pause(code)
        return before

    async def scan_offline(self):
        user = self.user
        if user.config.get("AUTO_DANMAKU") != 1 or not in_window() or self.paused_day == now().date():
            return
        rooms = await user.api.getLitMedalRoomIds()
        if not rooms:
            return
        seen = set()
        async for medal in user.api.getFansMedalandRoomID():
            if not in_window() or self.paused_day == now().date():
                break
            target = medal["medal"]["target_id"]
            if (target in seen or not user.allowed(target) or medal.get("live_status") != 0
                    or not rooms.get(target)):
                continue
            seen.add(target)
            medal["room_info"]["room_id"] = rooms[target]
            await asyncio.sleep(1)
            await self.run(medal, await user._progress(medal), chat=True)

    async def night_loop(self):
        while True:
            current = now()
            if not 2 <= current.hour < 6:
                start = current.replace(hour=2, minute=0, second=0, microsecond=0)
                if current >= start:
                    start += timedelta(days=1)
                await asyncio.sleep((start - current).total_seconds())
                continue
            try:
                await self.scan_offline()
            except Exception as exc:
                self.user.log.warning(f"本轮未能核对下播房间（{type(exc).__name__}）")
            await asyncio.sleep(600)
