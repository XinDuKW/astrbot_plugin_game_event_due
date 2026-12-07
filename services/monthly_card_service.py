"""月卡到期提醒的纯逻辑：登记、续期、到期档位判定。

月卡没法自动读——插件拿不到游戏账号信息，只能由用户自己登记天数（或照着游戏里
显示的剩余天数校准），所以这里的全部状态都是用户手输的数字，不需要联网。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from ..sources.base import GAME_TIMEZONE

# 每张月卡对应的天数；二次元手游基本都是 30 天
DEFAULT_CARD_DAYS = 30
# 剩余天数命中这几档时提醒一次（0 = 当天到期）
DEFAULT_CARD_TIERS: tuple[int, ...] = (3, 1, 0)
# 一次最多续几张：米哈游 / 库洛这帮人的月卡上限都是 6 张（180 天），再多也存不进去
MAX_CARD_COUNT = 6
MIN_CARD_DAYS = 1
# 剩 180 天就是存满 6 张，再往上没有意义
MAX_CARD_DAYS = 180

# 自定义游戏的 id 前缀：插件支持的游戏走 registry，其余（比如崩坏3）按名字自己登记
CUSTOM_GAME_PREFIX = "custom:"
# 指令尾部可以跟的删除词，用来把「崩坏 3 删」拆成（崩坏 3, 删）
DELETE_TOKENS: tuple[str, ...] = ("删", "删除", "删掉", "remove")

_END_OF_DAY = time(23, 59, 59)


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def split_card_args(tokens: list[str] | tuple[str, ...]) -> tuple[str, str]:
    """把 ``/月卡 崩坏 3 12`` 的参数拆成（游戏名, 数量）。

    游戏名可能自己带空格（「崩坏 3」和「崩坏3」是同一个游戏），所以只有**最后一段**
    能解析成数量时才算数量，其余全部并回游戏名。整段本身命中已有记录的情况由调用方
    先判断 —— ``/月卡 崩坏 3``（不带数量）会命中已经登记过的「崩坏 3」。
    """

    parts = [str(token).strip() for token in tokens if str(token).strip()]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    last = parts[-1]
    if (
        last in DELETE_TOKENS
        or parse_quantity(last) is not None
        or (last.startswith("剩") and parse_days(last[1:]) is not None)
    ):
        return " ".join(parts[:-1]), last
    return " ".join(parts), ""


def custom_game_id(name: object) -> str:
    """自定义游戏的稳定 id：同一个名字永远落到同一条记录。"""

    # 空白全去掉，「崩坏3」和「崩坏 3」算同一个游戏
    cleaned = "".join(str(name or "").split())
    return CUSTOM_GAME_PREFIX + cleaned


def is_custom_game(game_id: object) -> bool:
    """这条月卡是不是用户自己起名登记的游戏。"""

    return str(game_id or "").startswith(CUSTOM_GAME_PREFIX)


def parse_count(text: object) -> int | None:
    """把「3」「3张」「3 张」解析成张数；非法或越界返回 None。"""

    raw = str(text or "").strip()
    for suffix in ("张", "张卡", "个月", "月"):
        if raw.endswith(suffix):
            raw = raw[: -len(suffix)].strip()
            break
    if not raw:
        return None
    try:
        count = int(raw)
    except ValueError:
        return None
    if count < 1 or count > MAX_CARD_COUNT:
        return None
    return count


def parse_days(text: object) -> int | None:
    """解析「剩 12 天」里的天数，用于按游戏内显示校准到期日。"""

    raw = str(text or "").strip()
    for suffix in ("天", "日"):
        if raw.endswith(suffix):
            raw = raw[: -len(suffix)].strip()
            break
    if not raw:
        return None
    try:
        days = int(raw)
    except ValueError:
        return None
    if days < 0 or days > MAX_CARD_DAYS:
        return None
    return days


def parse_quantity(text: object) -> tuple[int, str] | None:
    """解析 ``/月卡 原神 <数量>`` 的数量，返回 ``(数值, 单位)``。

    不带单位按**天**算：``/月卡 原神 1`` 是「还剩 1 天」，直接登记最快，
    不用先算 30 天。写「张」「个月」才按整张月卡算：``/月卡 原神 1张``
    就是加 ``DEFAULT_CARD_DAYS`` 天。
    """

    raw = str(text or "").strip()
    if not raw:
        return None
    unit = "day"
    for suffix in ("张", "张卡", "个月", "月"):
        if raw.endswith(suffix):
            raw = raw[: -len(suffix)].strip()
            unit = "card"
            break
    else:
        for suffix in ("天", "日"):
            if raw.endswith(suffix):
                raw = raw[: -len(suffix)].strip()
                break
    if not raw or not raw.isdigit():
        return None
    value = int(raw)
    if unit == "card":
        if value < 1 or value > MAX_CARD_COUNT:
            return None
        return value, "card"
    if value < 0 or value > MAX_CARD_DAYS:
        return None
    return value, "day"

def end_of_day(day: date) -> datetime:
    return datetime.combine(day, _END_OF_DAY, tzinfo=GAME_TIMEZONE)


def remaining_days(expire: datetime, now: datetime) -> int:
    """还剩几天（按自然日算，到期当天是 0）。"""

    return (expire.astimezone(GAME_TIMEZONE).date() - now.astimezone(GAME_TIMEZONE).date()).days


def extend(expire: datetime | None, now: datetime, days: int, count: int) -> datetime:
    """在当前到期日上顺延；已经过期就从今天重新起算。"""

    base = expire if expire is not None and expire > now else now
    target = base.astimezone(GAME_TIMEZONE).date() + timedelta(days=days * count)
    return end_of_day(target)


def set_remaining(now: datetime, days: int) -> datetime:
    """按「游戏里显示还剩 N 天」直接定到期日。"""

    return end_of_day(now.astimezone(GAME_TIMEZONE).date() + timedelta(days=days))


def tier_for(remaining: int, tiers: Any = DEFAULT_CARD_TIERS) -> int | None:
    """剩余天数命中的最小档位；离得还远时返回 None。"""

    usable = sorted({int(item) for item in tiers if int(item) >= 0})
    if not usable:
        return None
    if remaining <= 0:
        # 到期当天（或已过期）只有 `0` 才算一个档位；没配 0 就说明用户不想在这一天被提醒，
        # 不能回落到最小档位，否则剩 1 天响过之后到期当天还会以同一个档位再响一次。
        return 0 if 0 in usable else None
    for tier in usable:
        if remaining <= tier:
            return tier
    return None


def normalize_tiers(value: Any) -> tuple[int, ...]:
    """把 ``7,3,1,0`` 或 ``[7, 3]`` 解析成去重升序的档位列表。"""

    if value is None or value == "":
        return DEFAULT_CARD_TIERS
    tokens: list[Any]
    if isinstance(value, str):
        tokens = [part for part in value.replace("，", ",").split(",") if part.strip()]
    elif isinstance(value, (list, tuple, set)):
        tokens = list(value)
    else:
        tokens = [value]
    tiers: set[int] = set()
    for token in tokens:
        try:
            number = int(str(token).strip())
        except (TypeError, ValueError):
            continue
        if 0 <= number <= 365:
            tiers.add(number)
    return tuple(sorted(tiers)) if tiers else DEFAULT_CARD_TIERS


@dataclass(frozen=True, slots=True)
class MonthlyCardSettings:
    """月卡提醒的开关与节奏。"""

    enabled: bool = True
    tiers: tuple[int, ...] = DEFAULT_CARD_TIERS
    days: int = DEFAULT_CARD_DAYS


@dataclass(frozen=True, slots=True)
class MonthlyCard:
    """一张已经买了的月卡。"""

    game_id: str
    name: str
    expire: datetime
    days: int = DEFAULT_CARD_DAYS
    sent: dict[str, str] = field(default_factory=dict)

    def remaining(self, now: datetime) -> int:
        return remaining_days(self.expire, now)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "expire": self.expire.astimezone(GAME_TIMEZONE).isoformat(),
            "days": int(self.days),
        }
        if self.sent:
            payload["sent"] = dict(self.sent)
        return payload

    @classmethod
    def from_dict(cls, game_id: str, raw: Any) -> "MonthlyCard | None":
        if not isinstance(raw, dict):
            return None
        text = str(raw.get("expire") or "").strip()
        if not text:
            return None
        try:
            expire = datetime.fromisoformat(text)
        except ValueError:
            return None
        if expire.tzinfo is None:
            expire = expire.replace(tzinfo=GAME_TIMEZONE)
        try:
            days = int(raw.get("days") or DEFAULT_CARD_DAYS)
        except (TypeError, ValueError):
            days = DEFAULT_CARD_DAYS
        days = min(max(days, MIN_CARD_DAYS), MAX_CARD_DAYS)
        sent_raw = raw.get("sent")
        sent: dict[str, str] = {}
        if isinstance(sent_raw, dict):
            for key, value in sent_raw.items():
                stamp = str(value or "").strip()
                if stamp:
                    sent[str(key)] = stamp
        return cls(
            game_id=str(game_id),
            name=str(raw.get("name") or ""),
            expire=expire.astimezone(GAME_TIMEZONE),
            days=days,
            sent=sent,
        )


def build_card_notice(card: MonthlyCard, now: datetime) -> str:
    """一条月卡提醒的正文（不含按钮）。"""

    days = card.remaining(now)
    when = card.expire.astimezone(GAME_TIMEZONE).strftime("%m-%d")
    if days <= 0:
        head = f"🗓 {card.name} 月卡今天就到期了"
    else:
        head = f"🗓 {card.name} 月卡还剩 {days} 天"
    return "\n".join([
        head,
        f"到期日：{when}",
        "",
        "点下面的按钮直接续，不用回消息。",
    ])


def build_renew_reply(card: MonthlyCard, now: datetime, count: int, days: int) -> str:
    """续期成功后的回执。"""

    left = card.remaining(now)
    when = card.expire.astimezone(GAME_TIMEZONE).strftime("%Y-%m-%d")
    return "\n".join([
        f"✅ {card.name} 已续 {count} 张（{days * count} 天）",
        f"当前剩余 {left} 天，到期日 {when}",
    ])


def card_entries(card: MonthlyCard, days: int) -> list[tuple[str, Any]]:
    """提醒消息底部的两个按钮：(文字, 回调数据)。"""

    return [
        (f"已续1张（{days}天）", {"mc": "renew", "g": card.game_id, "n": 1}),
        ("自定义张数", {"mc": "more", "g": card.game_id}),
    ]


def describe_list(cards: list[MonthlyCard], now: datetime) -> str:
    """``/月卡`` 的列表文案。"""

    if not cards:
        return "\n".join([
            "还没有登记月卡。",
            "",
            "发「/月卡 原神 1」登记还剩 1 天；写「/月卡 原神 1张」就是加 30 天。",
        ])
    lines = ["🗓 已经登记的月卡："]
    for card in sorted(cards, key=lambda item: item.expire):
        days = card.remaining(now)
        when = card.expire.astimezone(GAME_TIMEZONE).strftime("%Y-%m-%d")
        tail = "已过期" if days < 0 else ("今天到期" if days == 0 else f"还剩 {days} 天")
        lines.append(f"· {card.name}：{when}（{tail}）")
    lines.append("")
    lines.append(
        "续期：/月卡 原神 2张（续 2 张）；校准：/月卡 原神 12；删除：/调整月卡 原神 删"
    )
    return "\n".join(lines)