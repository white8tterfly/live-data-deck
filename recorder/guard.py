"""B 站大航海（GUARD_BUY）消息解析。

大航海和礼物走的是不同消息：礼物在 SEND_GIFT / SEND_GIFT_V2 里，大航海是独立的
GUARD_BUY。价格单位同样是金瓜子（1 元 = 1000 金瓜子），但消息偶尔缺 price，
这里按舰长等级标价兜底；个别版本给的是人民币价，按标准金额识别后换算成千瓜。
解析失败返回 None，由调用方按无事件跳过，不影响主链路。
"""
from __future__ import annotations

GUARD_NAMES = {1: "总督", 2: "提督", 3: "舰长"}

# 各等级标准月费（金瓜子）。消息没带 price 或价格非正数时兜底。
GUARD_PRICES = {1: 19980000, 2: 1998000, 3: 198000}


def decode_guard_data(data) -> dict | None:
    """解析 GUARD_BUY 的 data，返回规范化的单笔大航海记录。

    返回字段：uid / uname / guard_level / guard_name / num / price / total_coin。
    guard_level 不在 1–3 或 data 不是对象时返回 None；price 缺失按等级标价，
    total_coin = price × num。
    """
    if not isinstance(data, dict):
        return None
    try:
        level = int(data.get("guard_level") or 0)
    except (TypeError, ValueError):
        level = 0
    if level not in GUARD_NAMES:
        return None

    try:
        price = int(float(data.get("price") or 0))
    except (TypeError, ValueError):
        price = 0
    if price <= 0:
        price = GUARD_PRICES[level]
    elif price == GUARD_PRICES[level] // 1000:
        # 少数消息把 price 当人民币下发（198 / 1998 / 19998），统一换算成千瓜
        price *= 1000

    try:
        num = int(float(data.get("num") or 1))
    except (TypeError, ValueError):
        num = 1
    num = max(num, 1)

    try:
        uid = int(data.get("uid") or 0)
    except (TypeError, ValueError):
        uid = 0

    name = str(data.get("gift_name") or "").strip() or GUARD_NAMES[level]
    uname = str(data.get("username") or data.get("uname") or "").strip()
    return {
        "uid": uid,
        "uname": uname,
        "guard_level": level,
        "guard_name": name,
        "num": num,
        "price": price,
        "total_coin": price * num,
    }
