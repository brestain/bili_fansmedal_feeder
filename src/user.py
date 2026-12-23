from aiohttp import ClientSession, ClientTimeout
import sys
import os
import asyncio
import uuid
from loguru import logger
from datetime import datetime, timedelta
from time import monotonic
from typing import Dict, Any

import yaml

from .progress import BEIJING, compare, describe, read_progress, today

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 读取配置文件，根据 VERBOSE_LOG 设置日志级别
def _get_log_level_from_config():
    """从配置文件读取 VERBOSE_LOG，返回对应的日志级别"""
    # 获取程序基目录（配置文件所在目录）
    if getattr(sys, 'frozen', False):
        # PyInstaller 打包后的情况
        base_dir = os.path.dirname(sys.executable)
    else:
        # 开发环境
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    
    config_path = os.path.join(base_dir, "users.yaml")
    try:
        if os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                config = yaml.load(f, Loader=yaml.FullLoader) or {}
                verbose_log = config.get("VERBOSE_LOG", 1)
                return "DEBUG" if verbose_log else "INFO"
    except Exception:
        pass  # 如果读取失败，使用默认值
    # 默认返回 INFO，避免打印过多日志
    return "INFO"

logger.remove()
logger.add(
    sys.stdout,
    colorize=True,
    format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> <blue> {extra[user]} </blue> <level>{message}</level>",
    backtrace=True,
    diagnose=True,
    level=_get_log_level_from_config(),  # 根据 VERBOSE_LOG 配置动态设置
)


class BiliUser:
    def __init__(self, access_token: str, whiteUIDs: str = '', bannedUIDs: str = '', config: dict = {}):
        from .api import BiliApi
        from .interactions import Interactions

        self.mid, self.name = 0, ""
        self.isLogin = False
        self.access_key = access_token
        try:
            self.whiteList = list(map(lambda x: int(x if x else 0), str(whiteUIDs).split(',')))
            self.bannedList = list(map(lambda x: int(x if x else 0), str(bannedUIDs).split(',')))
        except ValueError:
            raise ValueError("白名单或黑名单格式错误")
        self.config = config
        self.medals = []
        self.medalsNeedDo = []
        self.watch_day = today()
        self.spent_seconds = {}
        self.active_watches = {}
        self.ended_watches = set()
        self.watch_concurrency = self._get_int_config("WATCH_CONCURRENCY", 1, 1, 2)
        self.daily_seconds = self._get_int_config("WATCHINGLIVE", 32, 0, 1440) * 60

        self.session = ClientSession(timeout=ClientTimeout(total=3), trust_env = True)
        self.api = BiliApi(self, self.session)
        self.interactions = Interactions(self)

        self.message = []
        self.errmsg = ["错误日志："]
        self.uuids = [str(uuid.uuid4()) for _ in range(2)]

        self.verbose_log = bool(config.get("VERBOSE_LOG", 1))
        self.watch_cycle_minutes = self._get_int_config(
            "WATCH_CYCLE_MINUTES", default=16, min_value=1, max_value=120
        )
        self.watch_cycle_seconds = self.watch_cycle_minutes * 60
        self.heartbeat_interval_seconds = self._get_int_config(
            "HEARTBEAT_INTERVAL_SECONDS", default=20, min_value=1, max_value=300
        )
        if self.heartbeat_interval_seconds > self.watch_cycle_seconds:
            logger.bind(user="配置").warning(
                "HEARTBEAT_INTERVAL_SECONDS 大于单周期总时长，已自动调整为单周期总秒数"
            )
            self.heartbeat_interval_seconds = self.watch_cycle_seconds
        self.fansmedal_weights: Dict[str, Any] = self._load_fansmedal_weights()

    def _get_int_config(self, key: str, default: int, min_value: int, max_value: int) -> int:
        value = self.config.get(key, default)
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            logger.bind(user="配置").warning(f"{key} 配置无效，使用默认值 {default}")
            return default
        if parsed < min_value or parsed > max_value:
            logger.bind(user="配置").warning(
                f"{key} 超出范围[{min_value}, {max_value}]，使用默认值 {default}"
            )
            return default
        return parsed

    def _load_fansmedal_weights(self) -> Dict[str, Any]:
        # 获取程序基目录（配置文件所在目录）
        if getattr(sys, 'frozen', False):
            # PyInstaller 打包后的情况
            base_dir = os.path.dirname(sys.executable)
        else:
            # 开发环境
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        
        # 优先读取用户特定的权重文件
        if hasattr(self, 'mid') and self.mid:
            user_weight_path = os.path.join(base_dir, f"fansmedal_weight_{self.mid}.yaml")
            if os.path.exists(user_weight_path):
                try:
                    with open(user_weight_path, "r", encoding="utf-8") as f:
                        data = yaml.load(f, Loader=yaml.FullLoader) or {}
                        if isinstance(data, dict):
                            return data
                except Exception as e:
                    # 读取失败时不影响主流程, 只打日志
                    logger.bind(user="粉丝牌权重").warning(f"读取 {user_weight_path} 失败: {e}")
        
        # 如果用户特定文件不存在，读取通用文件
        weight_path = os.path.join(base_dir, "fansmedal_weight.yaml")
        if not os.path.exists(weight_path):
            return {}
        try:
            with open(weight_path, "r", encoding="utf-8") as f:
                data = yaml.load(f, Loader=yaml.FullLoader) or {}
                if not isinstance(data, dict):
                    return {}
                return data
        except Exception as e:
            # 读取失败时不影响主流程, 只打日志
            logger.bind(user="粉丝牌权重").warning(f"读取 fansmedal_weight.yaml 失败: {e}")
            return {}

    def _get_medal_weight(self, medal: dict) -> int:
        medal_info = medal.get("medal", {}) or {}
        target_id = medal_info.get("target_id", 0) or 0
        key_str = str(target_id)
        cfg = self.fansmedal_weights.get(key_str) or {}
        try:
            weight = int(cfg.get("weight", 100))
        except (TypeError, ValueError):
            weight = 100
        return weight

    def _format_watch_time(self, total_seconds: int) -> str:
        minutes = total_seconds // 60
        seconds = total_seconds % 60
        return f"{minutes}分钟{seconds}秒"

    async def loginVerify(self) -> bool:
        loginInfo = await self.api.loginVerift()
        self.mid, self.name = loginInfo['mid'], loginInfo['name']
        self.log = logger.bind(user=self.name)
        if loginInfo['mid'] == 0:
            self.isLogin = False
            return False
        # 登录成功后重新加载权重（优先使用用户特定的权重文件）
        self.fansmedal_weights = self._load_fansmedal_weights()
        userInfo = await self.api.getUserInfo()
        if userInfo['medal']:
            medalInfo = await self.api.getMedalsInfoByUid(userInfo['medal']['target_id'])
            if medalInfo['has_fans_medal']:
                self.initialMedal = medalInfo['my_fans_medal']
        self.log.log("SUCCESS", str(loginInfo['mid']) + " 登录成功")
        self.isLogin = True
        return True


    def allowed(self, target):
        return (type(target) is int and target > 0 and target not in self.bannedList
                and (self.whiteList == [0] or target in self.whiteList))

    async def getMedals(self, verbose: bool = True, show_details: bool = True):
        self.medals.clear()
        self.medalsNeedDo.clear()
        
        if verbose and show_details:
            self.log.info("=" * 60)
            self.log.info("开始获取粉丝牌列表...")
        
        # 获取所有粉丝牌
        medal_count = 0
        skipped_blacklist = 0  # 黑名单跳过计数
        skipped_whitelist = 0  # 白名单跳过计数
        async for medal in self.api.getFansMedalandRoomID(verbose=verbose and show_details):
            medal_count += 1
            anchor_name = medal.get('anchor_info', {}).get('nick_name', '未知')
            medal_info = medal.get('medal', {})
            room_info = medal.get('room_info', {})
            
            level = medal_info.get('level', 0)
            today_feed = medal_info.get('today_feed', 0)
            target_id = medal_info.get('target_id', 0)
            room_id = room_info.get('room_id', 0)
            
            if verbose and show_details:
                self.log.info(f"[粉丝牌 #{medal_count}] {anchor_name}")
                self.log.info(f"  - 等级: {level}")
                self.log.info(f"  - 勋章墙今日入账: {today_feed}")
                self.log.info(f"  - 房间ID: {room_id}")
                self.log.info(f"  - 用户ID: {target_id}")
            
            if self.allowed(target_id):
                self.medals.append(medal)
            elif target_id in self.bannedList:
                skipped_blacklist += 1
            else:
                skipped_whitelist += 1

        if verbose and show_details:
            self.log.info(f"共获取到 {medal_count} 个粉丝牌，其中 {len(self.medals)} 个进入筛选流程")
            self.log.info("=" * 60)
            self.log.info("开始检查直播间开播状态...")
        
        # 勋章墙只提供候选房间。观看任务从详情接口按优先级逐个核对。
        checked_count = 0
        skipped_not_live = 0
        skipped_no_room = 0
        added_count = 0
        
        for medal in self.medals:
            checked_count += 1
            anchor_name = medal.get('anchor_info', {}).get('nick_name', '未知')
            medal_info = medal.get('medal', {})
            room_info = medal.get('room_info', {})
            
            level = medal_info.get('level', 0)
            today_feed = medal_info.get('today_feed', 0)
            target_id = medal_info.get('target_id', 0)
            room_id = room_info.get('room_id', 0)
            live_status = medal.get('live_status', 0)  # 直接使用新接口返回的 live_status
            
            if verbose and show_details:
                self.log.info(f"[检查 #{checked_count}/{len(self.medals)}] {anchor_name} (等级{level}, UID{target_id})")
                self.log.info(f"  - 勋章墙今日入账: {today_feed}")
                self.log.info(f"  - 开播状态: {live_status} (1=正在直播, 0=未开播, 2=轮播)")
                self.log.info(f"  - 房间ID: {room_id if room_id > 0 else '未获取'}")
            
            # 检查直播间是否正在开播（使用新接口返回的 live_status）
            if live_status != 1:
                skipped_not_live += 1
                if verbose and show_details:
                    self.log.warning(f"  - 结果: ✗ 未开播 (live_status={live_status})")
                continue
            
            # 如果 room_id 为 0，尝试通过 target_id 获取（备用方法）
            if room_id == 0:
                if verbose and show_details:
                    self.log.info(f"  - 房间ID为0，正在通过UID {target_id} 获取房间ID...")
                room_id = await self.api.getRoomIdByUid(target_id)
                if room_id > 0:
                    medal['room_info']['room_id'] = room_id
                    if verbose and show_details:
                        self.log.info(f"  - 成功获取房间ID: {room_id}")
                else:
                    skipped_no_room += 1
                    if verbose and show_details:
                        self.log.warning(f"  - 结果: 无法获取房间ID，跳过")
                    continue
            
            # 计算该粉丝牌权重（若未配置则为 100）
            weight = self._get_medal_weight(medal)
            medal["weight"] = weight

            # 所有条件满足，加入观看列表
            self.medalsNeedDo.append(medal)
            added_count += 1
            if verbose and show_details:
                self.log.success(
                    f"  - 结果: ✓ 正在开播，已加入观看列表 (房间ID: {room_id}, 权重: {weight})"
                )
        
        # 先按权重由高到低, 再按粉丝团等级由高到低排序
        self.medalsNeedDo.sort(
            key=lambda x: (x.get("weight", self._get_medal_weight(x)), x["medal"]["level"]),
            reverse=True,
        )
        
        if verbose:
            self.log.info("=" * 60)
            self.log.info("筛选结果统计:")
            self.log.info(f"  - 总粉丝牌数: {medal_count}")
            if skipped_blacklist > 0:
                self.log.info(f"  - 黑名单跳过: {skipped_blacklist}")
            if skipped_whitelist > 0:
                self.log.info(f"  - 白名单跳过: {skipped_whitelist}")
            self.log.info(f"  - 进入筛选: {len(self.medals)}")
            self.log.info(f"  - 未开播跳过: {skipped_not_live}")
            self.log.info(f"  - 无法获取房间ID跳过: {skipped_no_room}")
            self.log.info(f"  - 开播候选数量: {len(self.medalsNeedDo)}")
            self.log.info("=" * 60)
            
            if self.medalsNeedDo:
                self.log.info(f"共找到 {len(self.medalsNeedDo)} 个开播候选直播间:")
                for idx, medal in enumerate(self.medalsNeedDo, 1):
                    anchor_name = medal.get('anchor_info', {}).get('nick_name', '未知')
                    level = medal.get('medal', {}).get('level', 0)
                    today_feed = medal.get('medal', {}).get('today_feed', 0)
                    weight = medal.get("weight", self._get_medal_weight(medal))
                    self.log.info(
                        f"  {idx}. {anchor_name} (权重{weight}, 等级{level}, 亲密度{today_feed})"
                    )
            else:
                self.log.warning("未找到符合条件的直播间！")

    async def init(self):
        if not await self.loginVerify():
            self.log.log("ERROR", "登录失败 可能是 access_key 过期 , 请重新获取")
            self.errmsg.append("登录失败 可能是 access_key 过期 , 请重新获取")
            await self.session.close()

    async def start(self):
        if not self.isLogin:
            return
        jobs = []
        if self._likes_enabled() or self.config.get("AUTO_DANMAKU") == 1:
            self.interactions.restore_pause()
        if self.daily_seconds or self._likes_enabled():
            jobs.append(self.watchinglive())
        if self.config.get("AUTO_DANMAKU") == 1:
            self.log.info("已启用公开弹幕，仅北京时间 02:00 至 06:00 在未开播房间执行")
            jobs.append(self.interactions.night_loop())
        if jobs:
            await asyncio.gather(*jobs)
        else:
            self.log.info("观看与互动均已关闭。")

    def _likes_enabled(self):
        return self.config.get("AUTO_LIGHT") == 1 or self.config.get("AUTO_LIKE") == 1

    async def sendmsg(self):
        if not self.isLogin:
            await self.session.close()
            return self.message + self.errmsg
        
        self.message.append(f"【{self.name}】 观看已停止，实际亲密度变化请查看日志。")
        await self.session.close()
        return self.message + self.errmsg + ['---']

    async def _progress(self, medal):
        target = medal["medal"]["target_id"]
        try:
            return await read_progress(self.api, target)
        except Exception as exc:
            self.log.warning(f"无法核对主播 {target} 的勋章详情（{type(exc).__name__}）")
            return None

    def reset_watch_day(self):
        day = today()
        if self.watch_day != day:
            self.watch_day = day
            self.spent_seconds.clear()

    async def _next_room(self, interact=False, *, candidates=None):
        self.reset_watch_day()
        day = self.watch_day
        for medal in (self.medalsNeedDo if candidates is None else candidates):
            target = medal["medal"]["target_id"]
            name = medal["anchor_info"]["nick_name"]
            remaining = self.daily_seconds - self.spent_seconds.get(target, 0)
            if remaining <= 0 and not interact:
                continue
            before = await self._progress(medal)
            if before is None:
                continue
            if before["date"] != day:
                return None
            if interact:
                before = await self.interactions.run(medal, before)
                if before is None or remaining <= 0:
                    continue
            task = before["task"]
            if before["storage_full"] is None:
                self.log.warning(f"{name} 储蓄状态未知，本轮跳过")
                continue
            if before["storage_full"]:
                self.log.info(f"{name} 储蓄已满，跳过观看")
                continue
            if before["is_lighted"] != 1:
                self.log.info(f"{name} 灯牌未点亮，本轮跳过观看")
                continue
            if (task.get("done") is None or task.get("rounds") is None
                    or task.get("minutes") != 15):
                self.log.warning(f"{name} 观看任务状态未知，本轮跳过")
                continue
            self.log.info(f"{name} {describe(before)}")
            if task["done"] or task["rounds"] >= 2:
                continue
            return medal, before, min(remaining, self.watch_cycle_seconds)
        return None

    async def _watch_room_with_checks(self, medal, before, cycle_target_seconds):
        import time

        room_name = medal["anchor_info"]["nick_name"]
        target_id = medal["medal"]["target_id"]
        room_id = medal["room_info"]["room_id"]
        now = datetime.now(BEIJING)
        if now.date() != before["date"]:
            return
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        cycle_target_seconds = min(cycle_target_seconds, int((midnight - now).total_seconds()))
        if cycle_target_seconds <= 0:
            await asyncio.sleep(1)
            return
        self.log.info(f"开始观看 {room_name}，本轮最多 {self._format_watch_time(cycle_target_seconds)}")
        heart_num = 0
        has_entered_room = False  # 标记是否已进入房间
        heartbeat_interval = self.heartbeat_interval_seconds
        started = monotonic()
        room_start_time = int(time.time())
        last_heartbeat_time = None
        entry_timestamp = None
        try:
            while True:
                if target_id in self.ended_watches:
                    self.log.info(f"{room_name} 已下播或转为轮播，提前结束观看")
                    break
                heart_num += 1
                seq_id = heart_num
                
                try:
                    # 第一次心跳前，先进入房间
                    if not has_entered_room:
                        try:
                            entry_result = await self.api.entryRoom(room_id, target_id)
                            has_entered_room = True
                            self.log.info(f"{room_name} 已进入直播间")
                            if isinstance(entry_result, dict) and 'heartbeat_interval' in entry_result:
                                server_interval = entry_result.get('heartbeat_interval', 60)
                                try:
                                    server_interval = int(server_interval)
                                    heartbeat_interval = max(
                                        1, min(server_interval, self.heartbeat_interval_seconds)
                                    )
                                except (TypeError, ValueError):
                                    heartbeat_interval = self.heartbeat_interval_seconds
                                self.log.info(f"{room_name} 使用心跳间隔: {heartbeat_interval}秒")
                            # 保存 entryRoom 返回的时间戳，用于第一次心跳
                            if isinstance(entry_result, dict) and 'timestamp' in entry_result:
                                entry_timestamp = entry_result.get('timestamp')
                            # 进入房间后稍等一下再发送心跳
                            await asyncio.sleep(2)
                        except Exception as e:
                            self.log.warning(f"{room_name} 进入房间失败: {type(e).__name__}，继续尝试心跳")
                    
                    if today() != before["date"]:
                        break
                    current_time = int(time.time())
                    
                    if last_heartbeat_time is not None:
                        actual_elapsed = current_time - last_heartbeat_time
                        watch_time = max(1, min(heartbeat_interval, actual_elapsed))
                        timestamp = current_time - watch_time
                    elif entry_timestamp is not None:
                        actual_elapsed = current_time - entry_timestamp
                        watch_time = max(1, min(heartbeat_interval, actual_elapsed))
                        if actual_elapsed <= 1:
                            timestamp = current_time - watch_time
                        else:
                            timestamp = min(entry_timestamp, current_time - watch_time)
                    else:
                        watch_time = max(1, heartbeat_interval)
                        timestamp = current_time - watch_time
                    
                    heartbeat_result = await self.api.heartbeat(
                        room_id,
                        target_id,
                        watch_time=watch_time,
                        start_timestamp=timestamp,
                        seq_id=seq_id,
                    )
                    
                    # 心跳成功后，更新上次心跳时间
                    last_heartbeat_time = current_time
                    
                    # 尝试从心跳响应中更新heartbeat_interval
                    if isinstance(heartbeat_result, dict) and 'heartbeat_interval' in heartbeat_result:
                        server_interval = heartbeat_result.get('heartbeat_interval', 60)
                        # 使用服务器返回的间隔，但不超过配置上限
                        try:
                            server_interval = int(server_interval)
                            new_interval = max(
                                1, min(server_interval, self.heartbeat_interval_seconds)
                            )
                        except (TypeError, ValueError):
                            new_interval = self.heartbeat_interval_seconds
                        if new_interval != heartbeat_interval:
                            heartbeat_interval = new_interval
                            self.log.info(f"{room_name} 更新心跳间隔为: {heartbeat_interval}秒")
                    
                    cycle_watched_seconds = min(int(monotonic() - started), cycle_target_seconds)
                    cycle_watched_str = self._format_watch_time(cycle_watched_seconds)
                    self.log.info(
                        f"{room_name} 本周期本地计时 {cycle_watched_str}"
                    )
                except Exception as e:
                    # 记录详细上下文以便排查
                    current_time_on_error = int(time.time())
                    if last_heartbeat_time is not None:
                        drift = current_time_on_error - last_heartbeat_time
                    else:
                        drift = current_time_on_error - room_start_time
                    self.log.error(
                        f"{room_name} 心跳#{seq_id} 失败: {type(e).__name__} | "
                        f"room_id={room_id}, up_id={target_id}, "
                        f"timestamp={timestamp if 'timestamp' in locals() else 'N/A'}, "
                        f"watch_time={watch_time if 'watch_time' in locals() else 'N/A'}, "
                        f"now={current_time_on_error}, drift={drift}s"
                    )
                    return False
                
                elapsed_seconds = monotonic() - started
                if elapsed_seconds >= cycle_target_seconds:
                    break

                sleep_seconds = min(heartbeat_interval, cycle_target_seconds - elapsed_seconds)
                if sleep_seconds > 0:
                    await asyncio.sleep(sleep_seconds)

        finally:
            # 本地运行时间只作为上限，包括中途失败的周期，不代表服务端有效观看。
            elapsed = min(cycle_target_seconds, max(1, int(monotonic() - started)))
            if self.watch_day == before["date"]:
                self.spent_seconds[target_id] = self.spent_seconds.get(target_id, 0) + elapsed

        await asyncio.sleep(5)
        after = await self._progress(medal)
        if after is None:
            self.log.warning(f"{room_name} 本轮无法确认任务与亲密度变化")
        else:
            self.log.info(f"{room_name} {describe(after)} | {compare(before, after)}")
        if self.spent_seconds.get(target_id, 0) >= self.daily_seconds:
            self.log.info(f"{room_name} 已达到本地每日观看时长上限，今日停止尝试观看")
        return True

    async def watchinglive(self):
        from .scheduler import LiveScheduler
        await LiveScheduler(self).run()
