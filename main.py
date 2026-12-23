import json
import os
import sys
import time
from pathlib import Path
from contextlib import suppress
from loguru import logger
import warnings
import asyncio
import itertools
from src import BiliUser

log = logger.bind(user="B站粉丝勋章自动挂亲密度小助手")
__VERSION__ = "1.0.0"

warnings.filterwarnings(
    "ignore",
    message="The localize method is no longer necessary, as this time zone supports the fold attribute",
)


def _get_base_dir() -> str:
    """
    获取程序基目录（配置文件所在目录）.
    在 PyInstaller 打包后，返回 exe 文件所在目录；
    否则返回脚本所在目录。
    """
    if getattr(sys, 'frozen', False):
        # PyInstaller 打包后的情况
        return os.path.dirname(sys.executable)
    else:
        # 开发环境
        return os.path.dirname(os.path.abspath(__file__))


base_dir = _get_base_dir()
os.chdir(base_dir)

try:
    if os.environ.get("USERS"):
        users = json.loads(os.environ.get("USERS"))
    else:
        import yaml
        config_path = os.path.join(base_dir, "users.yaml")
        with open(config_path, "r", encoding="utf-8") as f:
            users = yaml.load(f, Loader=yaml.FullLoader)
    config = {
        "AUTO_LIGHT": users.get("AUTO_LIGHT", 0),
        "AUTO_LIKE": users.get("AUTO_LIKE", 0),
        "LIKE_MODE": users.get("LIKE_MODE", "api"),
        "AUTO_DANMAKU": users.get("AUTO_DANMAKU", 0),
        "VERBOSE_LOG": users.get("VERBOSE_LOG", 1),  # 默认1表示详细日志
        "WATCHINGLIVE": users.get("WATCHINGLIVE", 32),
        "WATCH_CONCURRENCY": users.get("WATCH_CONCURRENCY", 1),
        "WATCH_CYCLE_MINUTES": users.get("WATCH_CYCLE_MINUTES", 16),  # 单次观看周期时长（分钟）
        "HEARTBEAT_INTERVAL_SECONDS": users.get("HEARTBEAT_INTERVAL_SECONDS", 20),  # 心跳间隔（秒）
    }
    # 根据 VERBOSE_LOG 配置设置日志级别
    verbose_log = config.get("VERBOSE_LOG", 1)
    log_level = "DEBUG" if verbose_log else "INFO"
    # 重新配置 logger，使用配置的日志级别
    logger.remove()
    logger.add(
        sys.stdout,
        colorize=True,
        format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> <blue> {extra[user]} </blue> <level>{message}</level>",
        backtrace=True,
        diagnose=False,
        level=log_level,
    )
    log = logger.bind(user="B站粉丝勋章自动挂亲密度小助手")
except Exception as e:
    log.error(f"读取配置文件失败,请检查配置文件格式是否正确（{type(e).__name__}）")
    exit(1)


def _add_user_file_logger(user_id: int, user_name: str):
    """
    为指定用户添加文件日志处理器
    日志文件名为 {用户ID}.log，追加模式，每次运行前添加两行换行
    """
    log_file = os.path.join(base_dir, f"{user_id}.log")
    
    # 如果文件已存在，先添加两行换行
    if os.path.exists(log_file):
        with open(log_file, "a", encoding="utf-8") as f:
            f.write("\n\n")
    
    # 添加文件日志处理器，只记录该用户的日志（根据用户名过滤）
    logger.add(
        log_file,
        format="{time:YYYY-MM-DD HH:mm:ss} {extra[user]} {message}",
        level=log_level,
        encoding="utf-8",
        enqueue=True,  # 异步写入，避免阻塞
        filter=lambda record: record["extra"].get("user") == user_name,
    )


async def report_status(accounts):
    """供本地只读页面区分正常等待与过期日志，不写入登录凭据。"""
    path = Path(base_dir) / ".feeder-status.json"
    temp = path.with_suffix(f".{os.getpid()}.tmp")
    warned = False
    try:
        while True:
            state = {"updated": time.time(), "pid": os.getpid(),
                     "accounts": [u.mid for u in accounts if u.isLogin],
                     "watching": {str(u.mid): {"limit": u.watch_concurrency,
                                               "targets": list(u.active_watches)}
                                  for u in accounts if u.isLogin}}
            try:
                temp.write_text(json.dumps(state), encoding="utf-8")
                temp.replace(path)
            except OSError:
                if not warned:
                    log.warning("无法更新本地看板状态文件，任务继续执行")
                    warned = True
            await asyncio.sleep(5)
    finally:
        with suppress(OSError, ValueError, AttributeError):
            if json.loads(path.read_text(encoding="utf-8")).get("pid") == os.getpid():
                path.unlink()


@log.catch
async def main():
    messageList = []
    biliUsers = []  # 保存 BiliUser 对象引用
    initTasks = []
    startTasks = []
    catchMsg = []
    for user in users["USERS"]:
        if user["access_key"]:
            biliUser = BiliUser(
                user["access_key"],
                user.get("white_uid", ""),
                user.get("banned_uid", ""),
                {key: user.get(key, value) for key, value in config.items()},
            )
            biliUsers.append(biliUser)  # 保存引用
            initTasks.append(biliUser.init())
            startTasks.append(biliUser.start())
            catchMsg.append(biliUser.sendmsg())
    status_task = asyncio.create_task(report_status(biliUsers))
    try:
        # 先执行初始化任务
        await asyncio.gather(*initTasks)
        
        # 为每个成功登录的用户添加文件日志处理器
        for biliUser in biliUsers:
            if hasattr(biliUser, 'isLogin') and biliUser.isLogin and hasattr(biliUser, 'mid') and biliUser.mid and hasattr(biliUser, 'name') and biliUser.name:
                _add_user_file_logger(biliUser.mid, biliUser.name)
        
        await asyncio.gather(*startTasks)
    except Exception as e:
        log.exception(e)
        # messageList = messageList + list(itertools.chain.from_iterable(await asyncio.gather(*catchMsg)))
        messageList.append(f"任务执行失败: {e}")
    finally:
        status_task.cancel()
        with suppress(asyncio.CancelledError):
            await status_task
        messageList = messageList + list(
            itertools.chain.from_iterable(await asyncio.gather(*catchMsg))
        )
    [log.info(message) for message in messageList]


def run(*args, **kwargs):
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("已停止主程序。")


if __name__ == "__main__":
    if os.name == "nt":
        import msvcrt

        # 持有至进程退出，避免启动慢或状态文件过期时重复运行任务。
        instance_lock = open(".feeder.lock", "a+b")
        instance_lock.seek(0)
        try:
            msvcrt.locking(instance_lock.fileno(), msvcrt.LK_NBLCK, 1)
        except PermissionError:
            log.error("当前目录已有主程序运行。")
            sys.exit(1)
    log.info("启动守护模式，任务将持续运行。")
    run()
