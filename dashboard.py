"""本机只读看板。运行 python dashboard.py 后访问 http://127.0.0.1:8765/。"""

import argparse
import asyncio
from contextlib import closing
import json
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from aiohttp import ClientSession, ClientTimeout, web
from loguru import logger
import yaml

from src.api import BiliApi, BiliApiError
from src.progress import BEIJING, read_progress

ROOT = Path(__file__).resolve().parent


def interaction_notice(mid):
    path = ROOT / "interactions.sqlite3"
    if not mid or not path.is_file():
        return ""
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pauses'").fetchone():
                return ""
            row = db.execute("SELECT code FROM pauses WHERE account=? AND day=?",
                             (mid, datetime.now(BEIJING).date().isoformat())).fetchone()
        if row:
            return f"平台返回 {row[0]}，今天已暂停此账号的自动点赞与弹幕。观看仍可执行。"
    except sqlite3.Error:
        return "暂时无法核实互动暂停状态。"
    return ""


def runtime(mid):
    try:
        state = json.loads((ROOT / ".feeder-status.json").read_text(encoding="utf-8"))
        if 0 <= time.time() - state["updated"] < 18 and mid in state["accounts"]:
            watch = state.get("watching", {}).get(str(mid), {})
            return True, watch.get("limit"), watch.get("targets", [])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return False, None, []


def running(mid):
    return runtime(mid)[0]


def recent(mid):
    """只显示已知事件，避免把原始日志交给浏览器。"""
    if not isinstance(mid, int) or mid <= 0:
        return []
    try:
        with (ROOT / f"{mid}.log").open("rb") as file:
            file.seek(max(0, file.seek(0, 2) - 65536))
            lines = file.read().decode("utf-8", "ignore").splitlines()
    except OSError:
        return []
    events = []
    for line in reversed(lines):
        if not re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ", line):
            continue
        msg = None
        watch = re.search(r" (\S{1,40}) 本周期(?:已观看|本地计时) (\d+分钟\d+秒)$", line)
        action = re.search(r"主播 (\d+) (点赞点亮|点赞|弹幕)第 (\d+) 轮 \|", line)
        if watch:
            msg = f"观看 {watch[1]} · 本轮计时 {watch[2]}"
        elif action:
            msg = f"主播 {action[1]} · {action[2]}第 {action[3]} 轮，已查进度"
        elif "暂无可执行的观看任务" in line:
            msg = "等待下一轮检查"
        elif "网页点击" in line and (counts := re.search(r"网页点击 (\d+) 次，已确认上报 (\d+) 赞", line)):
            msg = f"网页点击 {counts[1]} 次 · 已确认上报 {counts[2]} 赞，等待面板"
        elif any(s in line for s in ("心跳失败", "互动中断", "网页互动中止", "未确认进度")):
            msg = "任务异常，请查看账号日志"
        elif "储蓄亲密度 +" in line:
            msg = "检测到储蓄增加"
        elif "开始获取粉丝牌列表" in line:
            msg = "正在检查勋章列表"
        if msg:
            events.append([line[:19], msg])
            if len(events) == 12:
                break
    return events


async def fetch_account(account):
    user = SimpleNamespace(name="本地看板", access_key=account["access_key"])
    async with ClientSession(timeout=ClientTimeout(total=7), trust_env=True) as session:
        api = BiliApi(user, session)
        login = await api.loginVerift()
        user.mid = int(login["mid"])
        if not user.mid:
            raise ValueError()
        wall = [m async for m in api.getFansMedalandRoomID()]
        if not wall:
            raise ValueError()
        lit = await api.getLitMedalRoomIds()
        rows = []
        errors = 0
        for item in wall:
            medal = item["medal"]
            target = medal["target_id"]
            row = dict(name=item["anchor_info"]["nick_name"], level=medal["level"],
                       uid=target, live=item["live_status"], lit=target in lit,
                       medal=medal["medal_name"], feed=medal.get("today_feed"),
                       tasks=[None] * 3, saved=None)
            if target in lit:
                try:
                    await asyncio.sleep(0.4)
                    progress = await read_progress(api, target)
                    tasks = [progress[k] for k in ("task", "like", "danmaku")]
                    row.update(tasks=[task.get("rounds") for task in tasks],
                               limits=[task.get("limit") for task in tasks], saved=progress["free_intimacy"],
                               feed=progress.get("today_feed"), lit=progress["is_lighted"] == 1)
                except Exception:
                    errors += 1
            rows.append(row)
        rows.sort(key=lambda r: (r["live"] == 1, r["lit"], r["level"]), reverse=True)
        return dict(mid=user.mid, name=login["name"], rows=rows, errors=errors,
                    updated=datetime.now(BEIJING).strftime("%m-%d %H:%M:%S"))


class Monitor:
    def __init__(self):
        self.cache = {}
        self.lock = asyncio.Lock()

    async def status(self, request):
        try:
            config = yaml.safe_load((ROOT / "users.yaml").read_text(encoding="utf-8"))
            accounts = config["USERS"]
            index = int(request.query.get("account", "0"))
            if not 0 <= index < len(accounts) or not accounts[index]["access_key"]:
                raise ValueError()
            account = accounts[index]
            version = (ROOT / "users.yaml").stat().st_mtime_ns
        except (OSError, yaml.YAMLError, ValueError, KeyError, IndexError, TypeError):
            return web.json_response({"error": "无法读取账号，请检查 users.yaml"})
        interval = 30 if request.query.get("refresh") == "1" else 180
        async with self.lock:
            old, checked, data = self.cache.get(index, (None, 0, {}))
            if old != version or time.monotonic() - checked >= interval:
                try:
                    data = await fetch_account(account)
                except Exception as exc:
                    data = data.copy() if old == version else {}
                    hint = f"（接口码 {exc.code}）" if isinstance(exc, BiliApiError) else ""
                    data["error"] = f"账号数据查询失败{hint}，请检查登录和网络。"
                self.cache[index] = (version, time.monotonic(), data)
        mid = data.get("mid")
        mode = account.get("LIKE_MODE", config.get("LIKE_MODE", "api"))
        mode = {"api": "接口", "chrome": "Chrome 网页", "chromium": "Chromium 网页"}.get(str(mode), "配置异常")
        active, limit, targets = runtime(mid)
        return web.json_response(dict(data, count=len(accounts), running=active, likeMode=mode,
                                      watchLimit=limit, watching=targets,
                                      interactionNotice=interaction_notice(mid),
                                      events=recent(mid)))


def create_app(port):
    @web.middleware
    async def local(request, handler):
        if request.host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            raise web.HTTPForbidden()
        if request.headers.get("Sec-Fetch-Site") == "cross-site" and request.path != "/":
            raise web.HTTPForbidden()
        response = await handler(request)
        response.headers.update({
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; "
                                       "script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
            "X-Content-Type-Options": "nosniff",
        })
        return response

    async def page(request):
        return web.Response(text=(ROOT / "dashboard.html").read_text(encoding="utf-8"),
                            content_type="text/html")

    app = web.Application(middlewares=[local])
    app.router.add_get("/", page)
    app.router.add_get("/api/status", Monitor().status)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    port = parser.parse_args().port
    logger.remove()
    web.run_app(create_app(port), host="127.0.0.1", port=port, access_log=None)
