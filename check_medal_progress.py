"""只读核对勋章任务、储蓄和等级数据。示例：python check_medal_progress.py 8578319 --minutes 16"""

import argparse
import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import yaml
from loguru import logger

from src.api import BiliApi, BiliApiError
from src.browser_likes import BrowserError, open_button
from src.progress import BEIJING, compare, describe, read_progress


class CheckError(Exception):
    """只包含可安全展示的诊断信息。"""


async def get_room(session, room_id):
    async with session.get(
        "https://api.live.bilibili.com/room/v1/Room/get_info",
        params={"room_id": room_id},
        headers={"Referer": f"https://live.bilibili.com/{room_id}", "User-Agent": "Mozilla/5.0"},
    ) as response:
        response.raise_for_status()
        result = await response.json()
    if result.get("code") != 0:
        raise CheckError(f"直播间查询失败，错误码 {result.get('code')}")
    return result["data"]


async def balances(api):
    """逐枚查询，避免把缺失数据或请求失败当作零余额。"""
    targets = {m["medal"]["target_id"] async for m in api.getFansMedalandRoomID()}
    targets.discard(0)
    if not targets:
        raise CheckError("勋章墙为空或获取失败。")
    saved = []
    unknown = 0
    for target in sorted(targets):
        await asyncio.sleep(0.5)
        try:
            data = await api.getActivatedMedalInfo(target)
        except (BiliApiError, aiohttp.ClientError, asyncio.TimeoutError):
            unknown += 1
            continue
        amount = data.get("free_intimacy") if isinstance(data, dict) else None
        if type(amount) is not int or amount < 0:
            unknown += 1
        elif amount:
            saved.append((amount, data.get("name") or str(target), bool(data.get("reach_free_intimacy_limit"))))
    for amount, name, full in sorted(saved, reverse=True):
        print(f"{name} 储蓄 {amount}" + ("（已满）" if full else ""))
    print(f"共 {len(targets)} 枚，有储蓄 {len(saved)} 枚，余额未知 {unknown} 枚。各主播的储蓄独立。")


async def sample(api, room_id, expected_uid, require_live=True):
    room = await get_room(api.session, room_id)
    uid = room["uid"]
    if expected_uid is not None and uid != expected_uid:
        raise CheckError("直播间主播已变化，停止对比。")
    try:
        medal = await read_progress(api, uid)
    except ValueError as exc:
        raise CheckError(str(exc)) from None
    now = datetime.now(BEIJING)
    live = {0: "未开播", 1: "直播中", 2: "轮播"}.get(room.get("live_status"), "状态未知")
    print(f"{now:%H:%M:%S} {medal['target_name']} {live} {describe(medal)}", flush=True)
    if require_live and room.get("live_status") != 1:
        raise CheckError("未确认正在直播，停止观看对照。")
    return medal


async def check_browser(api, room_id, mode):
    """只检查网页登录、房间和按钮可操作性，不调用互动接口。"""
    if mode not in ("chrome", "chromium"):
        raise CheckError("请先在 users.yaml 中选择 LIKE_MODE: chrome 或 chromium。")
    info = await get_room(api.session, room_id)
    if info.get("live_status") != 1:
        raise CheckError("请选择正在直播的房间进行网页检查。")
    user = api.u
    user.api = api
    user.config = {"LIKE_MODE": mode}
    try:
        async with open_button(user, info["uid"], info["room_id"]):
            print(f"{mode} 检查通过。账号、主播和房间匹配，点赞按钮可用，未点赞。")
    except BrowserError as exc:
        raise CheckError(str(exc)) from None
    except BiliApiError:
        raise
    except Exception as exc:
        raise CheckError(f"检查网页失败（{type(exc).__name__}），请检查浏览器、网络与页面状态。") from None


async def check(args):
    config = yaml.safe_load(Path(__file__).with_name("users.yaml").read_text(encoding="utf-8"))
    accounts = config["USERS"]
    if not 1 <= args.account <= len(accounts):
        raise CheckError("账号序号超出 users.yaml 中 USERS 的范围。")
    token = accounts[args.account - 1].get("access_key")
    if not token:
        raise CheckError("此账号未设置 access_key。")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), trust_env=True) as session:
        user = SimpleNamespace(access_key=token, name="诊断")
        api = BiliApi(user, session)
        login = await api.loginVerift()
        user.mid = login["mid"]
        if not user.mid:
            raise CheckError("登录无效，请更新 users.yaml。")
        if args.balances:
            await balances(api)
            return
        if args.check_browser:
            account = accounts[args.account - 1]
            mode = account.get("LIKE_MODE", config.get("LIKE_MODE", "api"))
            print("将短暂进入官方直播网页检查按钮，不点赞、不发言。")
            await check_browser(api, args.room, mode)
            return
        print(f"账号 {login['name']}，房间 {args.room}。仅读取数据，不发送观看心跳。")
        start = await sample(api, args.room, None, require_live=args.minutes > 0)
        loop = asyncio.get_running_loop()
        begin = loop.time()
        for minute in range(1, args.minutes + 1):
            await asyncio.sleep(max(0, begin + minute * 60 - loop.time()))
            current = await sample(api, args.room, start["target_id"])
            print(compare(start, current), flush=True)
            if current["date"] != start["date"]:
                start = current


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("room", nargs="?", type=int, help="直播间房间号")
    parser.add_argument("--balances", action="store_true", help="只读列出勋章墙中有储蓄的主播")
    parser.add_argument("--check-browser", action="store_true", help="进入直播网页验证登录和按钮，不执行点赞")
    parser.add_argument("--account", type=int, default=1, help="users.yaml 账号序号，从 1 开始")
    parser.add_argument("--minutes", type=int, default=0, help="每分钟查询一次，默认只查当前值")
    args = parser.parse_args()
    if args.check_browser and (args.balances or args.minutes):
        parser.error("--check-browser 不能与余额查询或观看对照同时使用。")
    if args.balances and (args.room is not None or args.minutes):
        parser.error("--balances 不与房间号或计时参数同时使用。")
    if not args.balances and (not args.room or args.room <= 0 or args.minutes < 0):
        parser.error("房间号必须大于 0，分钟数不能为负。")
    # 底层重试日志可能包含带登录凭据的 URL。
    logger.remove()
    try:
        asyncio.run(check(args))
    except CheckError as exc:
        raise SystemExit(str(exc)) from None
    except BiliApiError as exc:
        raise SystemExit(f"B 站接口错误码 {exc.code}，未完成检查。") from None
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, yaml.YAMLError,
            KeyError, TypeError, ValueError, AttributeError) as exc:
        raise SystemExit(f"检查中断（{type(exc).__name__}），请检查配置、网络或接口字段。") from None
