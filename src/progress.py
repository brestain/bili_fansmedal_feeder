"""勋章详情里的观看任务、点亮状态与亲密度分别结算。"""

import re
from datetime import datetime, timedelta, timezone


BEIJING = timezone(timedelta(hours=8))


def today():
    return datetime.now(BEIJING).date()


def panel_task(active, kind):
    """按 jump_type 唯一匹配任务，不依赖面板顺序。"""
    rows = active.get("task_info")
    if not isinstance(rows, list):
        return {}
    matches = [r for r in rows if isinstance(r, dict) and r.get("jump_type") == kind]
    if len(matches) != 1:
        return {}
    task = matches[0]
    title = str(task.get("title") or kind)
    subtitle = str(task.get("sub_title") or "")
    duration = re.search(r"(\d+)\s*分钟", title)
    count = re.search(r"(\d+)\s*[次条]", title)
    quota = re.search(r"(\d+)\s*/\s*(\d+)", subtitle)
    done = task.get("is_done")
    if quota and int(quota[1]) >= int(quota[2]):
        done = True
    return {
        "title": title,
        "subtitle": subtitle,
        "reward": str(task.get("add_text") or ""),
        "rounds": int(quota[1]) if quota else None,
        "limit": int(quota[2]) if quota else None,
        "count": int(count[1]) if count else None,
        "minutes": int(duration[1]) if duration else None,
        "done": bool(done) if done in (0, 1) else None,
    }


def watch_task(active):
    return panel_task(active, "watchLive")


def watch_status(task):
    if not task:
        return "未找到可核对的观看任务"
    status = {True: "已完成", False: "未完成", None: "状态未知"}[task["done"]]
    return "，".join(filter(None, (task["title"], task["subtitle"], task["reward"], status)))


def snapshot(data, uid, target_id, active):
    medal = data.get("my_fans_medal")
    if not data.get("has_fans_medal") or not isinstance(medal, dict):
        raise ValueError("缺少勋章详情")
    if medal.get("uid") != uid or medal.get("target_id") != target_id:
        raise ValueError("账号或主播不匹配")
    if not isinstance(active, dict) or not active:
        raise ValueError("当前任务面板不可用")
    if active.get("medal_name") and medal.get("medal_name") != active["medal_name"]:
        raise ValueError("两份数据的勋章名称不一致")
    info = data.get("uinfo_medal") or {}
    return dict(
        medal, date=today(), task=watch_task(active),
        like=panel_task(active, "like"), danmaku=panel_task(active, "sendDanmu"),
        score=info.get("score") if info.get("ruid") == target_id else None,
        is_lighted=active.get("is_lighted"),
        free_intimacy=active.get("free_intimacy"),
        storage_full=active.get("reach_free_intimacy_limit"),
    )


async def read_progress(api, target_id):
    day = today()
    data = await api.getMedalsInfoByUid(target_id)
    active = await api.getActivatedMedalInfo(target_id)
    row = snapshot(data, api.u.mid, target_id, active)
    if day != row["date"]:
        raise ValueError("两次查询跨日，请重新获取")
    return row


def describe(row):
    light = {0: "未点亮", 1: "已点亮"}.get(row.get("is_lighted"), "点亮状态未知")
    balance = row.get("free_intimacy")
    storage = str(balance) if balance is not None else "未知"
    if row.get("storage_full"):
        storage += "（已满）"
    score = row.get("score")
    total = f"总分 {score} " if score is not None else ""
    actions = [watch_status(row["task"])]
    for key in ("like", "danmaku"):
        if row.get(key):
            actions.append(watch_status(row[key]))
    return (
        f"{light} 等级 {row.get('level', '?')} "
        f"进度 {row.get('intimacy', '?')}/{row.get('next_intimacy', '?')} "
        f"{total}今日入账 {row.get('today_feed', '?')} 储蓄 {storage} | " + " | ".join(actions)
    )


def _delta(start, end, field):
    a, b = start.get(field), end.get(field)
    if all(type(n) is int and n >= 0 for n in (a, b)):
        return b - a
    return None


def compare(start, end):
    """储蓄和正式积分分别对比，领取时不能将两者相加。"""
    if start["date"] != end["date"]:
        return "已跨北京时间零点，重新建立基线。"
    feed = _delta(start, end, "today_feed")
    score = _delta(start, end, "score")
    saved = _delta(start, end, "free_intimacy")
    changes = []
    if start.get("is_lighted") == 0 and end.get("is_lighted") == 1:
        changes.append("勋章已点亮")
    for key, name in (("task", "观看"), ("like", "点赞"), ("danmaku", "弹幕")):
        completed = _delta(start.get(key, {}), end.get(key, {}), "rounds")
        if completed and completed > 0:
            changes.append(f"{name}任务完成 {completed} 轮")
    if saved:
        changes.append(f"储蓄亲密度 {saved:+d}")
    if score is not None:
        changes.append(f"勋章总分 {score:+d}" if score else "勋章总分未变")
    if feed is None:
        changes.append("今日亲密度数据不完整，无法确认增量")
    elif feed > 0:
        changes.append(f"今日亲密度增加 {feed}，可能包含其他互动")
    elif feed < 0 or score or any(start.get(k) != end.get(k) for k in ("level", "intimacy")):
        changes.append("今日亲密度与等级进度变化不一致，建议稍后复查")
    else:
        changes.append("未观察到等级亲密度增长")
    return "，".join(changes) + "。"
