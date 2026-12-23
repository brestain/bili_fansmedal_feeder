"""可选的官方直播网页点赞。仅使用项目扫码生成的登录信息和页面上的免费按钮。"""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .api import BiliApiError
from .progress import today


class BrowserError(Exception):
    """只写入不含 URL、页面内容或凭据的固定提示。"""


def login_cookies(mid, root=Path(".")):
    path = root / f"login_info_{mid}.json"
    if not path.exists():
        path = root / "login_info.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))["data"]
        if not mid or data["mid"] != mid:
            raise BrowserError("网页登录账号与配置不一致")
        cookies = [
            dict(name=c["name"], value=c["value"], domain=".bilibili.com", path="/",
                 secure=True, httpOnly=bool(c.get("http_only")))
            for c in data["cookie_info"]["cookies"] if c.get("name") and c.get("value")
        ]
        if not any(c["name"] == "SESSDATA" for c in cookies):
            raise BrowserError("扫码文件缺少网页登录信息")
        return cookies
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        raise BrowserError("请用项目登录工具为此账号扫码并保存 login_info.json") from None


def check_room(url, info, target, room):
    parsed = urlsplit(url)
    ids = {str(room)}
    if info.get("short_id"):
        ids.add(str(info["short_id"]))
    if (parsed.scheme != "https" or parsed.netloc != "live.bilibili.com"
            or parsed.path.rstrip("/") not in {f"/{i}" for i in ids}
            or info.get("room_id") != room or info.get("uid") != target
            or info.get("live_status") != 1):
        raise BrowserError("网页房间、主播或开播状态不匹配")


async def check_response(response):
    if response.status != 200:
        raise BiliApiError(response.status, "网页请求失败")
    result = await response.json()
    if result.get("code") != 0:
        raise BiliApiError(result.get("code"), "网页未接受请求")
    return result.get("data") or {}


@asynccontextmanager
async def open_button(user, target, room):
    mode = user.config.get("LIKE_MODE")
    if mode not in ("chrome", "chromium"):
        raise BrowserError("LIKE_MODE 只能设置为 api、chrome 或 chromium")
    cookies = login_cookies(user.mid)
    try:
        from playwright.async_api import async_playwright, Error
    except ImportError:
        raise BrowserError("网页模式需安装 Playwright") from None

    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(
                channel="chrome" if mode == "chrome" else None, headless=True)
        except Error:
            raise BrowserError("浏览器启动失败，请检查 LIKE_MODE 和浏览器安装情况") from None
        try:
            context = await browser.new_context(viewport={"width": 1440, "height": 900})
            await context.add_cookies(cookies)
            page = await context.new_page()
            page.set_default_timeout(15000)
            async with page.expect_response("https://api.bilibili.com/x/web-interface/nav*") as nav:
                response = await page.goto(f"https://live.bilibili.com/{room}", wait_until="domcontentloaded")
                if not response or response.status != 200:
                    raise BiliApiError(response.status if response else -1, "直播页面不可用")
            profile = await check_response(await nav.value)
            if not profile.get("isLogin") or profile.get("mid") != user.mid:
                raise BrowserError("网页未登录或登录账号不匹配")
            button = page.locator(".chat-main-row .icon-right-part .like-btn")
            await button.click(trial=True)
            info = (await user.api.getRoomInfo(room) or {}).get("room_info") or {}
            check_room(page.url, info, target, room)
            yield page, button, info
        finally:
            await browser.close()


async def like_on_page(user, target, room, day, count):
    if count != 30:
        raise BrowserError("未识别的点赞任务数量")
    async with open_button(user, target, room) as (page, button, info):
        reports = asyncio.Queue()

        def record(response):
            url = urlsplit(response.url)
            if url.hostname == "api.live.bilibili.com" and url.path.endswith("/like/likeReportV3"):
                reports.put_nowait(response)

        page.on("response", record)
        reported = 0

        async def read_reports():
            nonlocal reported
            while not reports.empty():
                response = reports.get_nowait()
                await check_response(response)
                query = parse_qs(urlsplit(response.url).query)
                value = query.get("click_time", [""])[0]
                if not value.isdecimal():
                    raise BrowserError("网页未提供可核对的点赞数")
                reported += int(value)

        for _ in range(count):
            await read_reports()
            if day != today() or user.interactions.paused_day == day:
                raise BrowserError("日期或互动状态变化，停止网页点赞")
            check_room(page.url, info, target, room)
            await button.click(timeout=2500)
            # 分开单击，避免被浏览器合并成双击。绝不按差额继续补点。
            await asyncio.sleep(0.5)
        # 页面会合并一段时间内的点击，最后一笔可能在停止点击后才上报。
        for _ in range(40):
            await read_reports()
            if reported >= count:
                break
            await asyncio.sleep(0.5)
        await read_reports()
        user.log.info(f"主播 {target} 网页点击 {count} 次，已确认上报 {reported} 赞，等待任务面板")
