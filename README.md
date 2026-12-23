<p align="center">
  <img src="bili_fansmedal_feeder_icon.png" width="160" height="160" alt="粉丝勋章小助手">
</p>

# B 站粉丝团任务助手

程序按主播读取粉丝团任务面板，尝试免费点亮灯牌，完成观看、点赞和弹幕任务。日志把任务轮次、储蓄余额和勋章等级分分开显示。

> **示例配置会公开发弹幕。** 仅在北京时间 02:00 至 06:00（不含 06:00），向未开播且灯牌已点亮的房间发送。请先检查账号和主播范围。只想观察数据时，运行 `check_medal_progress.py` 即可。

## 每位主播的每日任务

| 任务 | 每轮操作 | 面板奖励 | 助手每日最多 | 执行条件 |
| --- | --- | --- | --- | --- |
| 免费点亮 | 点赞 30 次 | 仅点亮 | 1 轮 | 开播、灯牌已熄灭且面板提供该任务 |
| 观看直播 | 15 分钟 | +1 | 2 轮 | 已点亮、开播 |
| 点赞 | 30 次 | +1 | 2 轮 | 已点亮、开播 |
| 发送弹幕 | 1 条颜文字 | +1 | 2 轮 | 已点亮、下播、在指定时间内 |

点亮后会重新取面板。若点赞奖励仍为零，当天还会尝试两轮点赞，连同点亮共计最多 90 次。面板上限因主播而异，实测出现过 2 轮和 10 轮。助手每项只做前两轮，已完成的轮次会跳过。储蓄已满时跳过奖励任务，程序不会消费、送礼或自动领取。

**按每项两轮计算，当天最多 6 点任务奖励，等级分可能保持不变。** 实测独立 Chrome 可以免费点亮灯牌，点亮本身不加储蓄。另一次在已点亮的直播间，后台程序完成两轮点赞，任务从 0/2 变为 2/2，储蓄从 2 增到 4，勋章总分仍为 13。观看也已实测增加储蓄。下播弹幕的实际计分仍待验证。

规则可能因账号或主播而异，请核对 [B 站直播帮助中心](https://link.bilibili.com/p/help/index#/audience-fans-medal) 和 App 内的粉丝团页面。其他项目也记录了[任务轮次、储蓄和领取条件](https://github.com/andywang425/BLTH/blob/master/src/library/help-info/index.ts#L117-L145)。

## 快速开始

在项目根目录使用 Python 3.12。Windows PowerShell 示例见下方，其他环境见[用户使用指南](用户使用指南.md)。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe logintool\login.py
if (!(Test-Path users.yaml)) { Copy-Item users.yaml.example users.yaml }
notepad users.yaml
```

填好 `access_key`，确认 `white_uid` 和 `banned_uid`。两者均为 0 时处理账号下全部符合条件的勋章。多个账号可分别配置。

从旧版升级时，将以下字段合并到 `users.yaml`，每项只保留一份。缺少的互动开关默认关闭。

```yaml
AUTO_LIGHT: 1
AUTO_LIKE: 1
LIKE_MODE: api
AUTO_DANMAKU: 1
WATCHINGLIVE: 32
WATCH_CONCURRENCY: 1
WATCH_CYCLE_MINUTES: 16
HEARTBEAT_INTERVAL_SECONDS: 20
```

**Windows 一键启动**　确认上面的配置和公开互动开关后，双击项目根目录的 `start.cmd`。它会在后台启动主程序和看板，用默认浏览器打开[本机看板](http://127.0.0.1:8765/)。重复打开会复用已就绪的服务。关闭网页后任务仍会运行。

如果要只读查询或在终端前台运行，可使用以下命令。

```powershell
# 只读查询，房间号可替换
.\.venv\Scripts\python.exe check_medal_progress.py 8578319
.\.venv\Scripts\python.exe check_medal_progress.py --balances

# 确认配置后启动常驻程序，按 Ctrl+C 停止
.\.venv\Scripts\python.exe main.py
```

- 开播扫描、直播互动、观看分别调度。每轮扫描结束 3 分钟后再扫描。先尝试点亮未亮的房间，再做点赞奖励，单账号一次只启动一个点赞浏览器。观看期间仍能发现新开播的主播。
- 观看优先分配给今天已用时长较少的主播，同等用时按权重和勋章等级排序。可用 `python generate_fansmedal_weight.py` 更新权重文件。每账号默认 `WATCH_CONCURRENCY: 1`，设为 2 可做双房间实验。三组实测均未确认两个房间同时获得奖励，建议保持 1。
- 凌晨弹幕独立检查。每位主播每次扫描最多一条，两轮随机选用不同颜文字。跳过轮播、状态未知、未点亮和要求发 10 条才能点亮的房间。错过时段当天不补发。
- 请保留 `interactions.sqlite3`。程序发送前先记录轮次，超时、进度未更新或重启时不会重复提交同一轮。观看结束时保存该账号和主播的本日累计用时，重启后继续核对服务端进度。强行终止时正在观看的一轮可能来不及保存。
- 单独关闭观看可设 `WATCHINGLIVE: 0`。单独关闭公开发言可设 `AUTO_DANMAKU: 0`。配置修改后重启生效。

## 选择点赞方式

默认的 `LIKE_MODE: api` 不需要浏览器。实测该方式可能收到 `-352`。也可单独选择网页模式，程序会按需启动一个独立、无界面的浏览器，核对登录账号、主播和房间后点击直播页的免费点赞按钮。只在点赞期间占用浏览器资源。网页模式需要项目扫码工具生成的同账号 `login_info.json`，不读取个人 Chrome 配置目录。

- Windows 已安装 Chrome 时，运行 `.\.venv\Scripts\python.exe -m pip install -r requirements-browser.txt` 并设置 `LIKE_MODE: chrome`。
- Linux 选择 `LIKE_MODE: chromium`。安装命令、资源要求和只读验证见[使用指南](用户使用指南.md#网页点赞)。

一次只使用指定的方式。网页实际上报的数量可能小于按钮点击数，程序会等待最后一笔上报，最长 20 秒，再用面板确认点亮和奖励。未确认的轮次不会重发。遇到 `-352` 等限制会暂停该账号当天的自动点赞和弹幕，修改模式、重启都不会重置暂停。

## 本地运行看板

在项目根目录另开终端运行 `python dashboard.py`，打开 [本机看板](http://127.0.0.1:8765/)。Windows 使用虚拟环境时可运行 `.\.venv\Scripts\python.exe dashboard.py`。按 Ctrl+C 关闭看板。

看板只读，单独启动不会运行 `main.py` 或发送互动。页面可见时每 5 秒检查主程序的本地状态和最近日志，每 3 分钟同步一次 `users.yaml` 所选账号的勋章墙，手动刷新至少间隔 30 秒。勋章墙包含名单筛选前的全部主播。任务轮次和储蓄合计只查询已点亮的灯牌。主程序在线状态依赖新版 `main.py` 写入同目录的 `.feeder-status.json`，旧程序或不同目录的实例无法识别。

「同时观看」显示正在执行的房间数和本账号的并发上限。「观看中」的房间在列表中置顶。请看观看轮次和储蓄的前后变化确认奖励。

## 验证与反馈

运行 `python -m unittest discover -s tests -p "*_test.py"` 执行离线测试。详细用法见[用户使用指南](用户使用指南.md)，包括 Linux、Docker、日志示例与异常排查。

提交 [Issue](https://github.com/brestain/bili_fansmedal_feeder/issues) 时请只提供脱敏后的错误码、任务轮次和必要日志片段。请勿上传登录凭据、完整配置或本地数据库。

参考项目 [fansMedalHelper](https://github.com/XiaoMiku01/fansMedalHelper) · [MIT 许可证](LICENSE)
