"""月卡逻辑的单元测试：登记、续期、到期档位与文案。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from astrbot_plugin_game_event_due.services.monthly_card_service import (
    DEFAULT_CARD_DAYS,
    DEFAULT_CARD_TIERS,
    MAX_CARD_COUNT,
    MonthlyCard,
    build_card_notice,
    build_renew_reply,
    card_entries,
    custom_game_id,
    describe_list,
    end_of_day,
    extend,
    is_custom_game,
    normalize_tiers,
    parse_count,
    parse_days,
    parse_quantity,
    remaining_days,
    set_remaining,
    split_card_args,
    tier_for,
)
from astrbot_plugin_game_event_due.sources.base import GAME_TIMEZONE


NOW = datetime(2027, 3, 1, 9, 30, tzinfo=GAME_TIMEZONE)


def make_card(days: int = 30, sent: dict[str, str] | None = None) -> MonthlyCard:
    return MonthlyCard(
        game_id="genshin",
        name="原神",
        expire=end_of_day(NOW.date() + timedelta(days=days)),
        sent=dict(sent or {}),
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [("2", 2), ("2张", 2), (" 3 ", 3), ("3个月", 3), ("1", 1), ("6", 6)],
)
def test_parse_count_accepts_common_forms(text, expected):
    assert parse_count(text) == expected


@pytest.mark.parametrize("text", ["", "0", "7", "25", "abc", "两", "-1"])
def test_parse_count_rejects_bad_input(text):
    assert parse_count(text) is None


def test_parse_count_caps_at_max():
    assert parse_count(str(MAX_CARD_COUNT)) == MAX_CARD_COUNT
    assert parse_count(str(MAX_CARD_COUNT + 1)) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [("12", 12), ("12天", 12), ("0", 0), ("180", 180), ("181", None)],
)
def test_parse_days_accepts_common_forms(text, expected):
    assert parse_days(text) == expected


@pytest.mark.parametrize("text", ["", "401", "abc", "-2"])
def test_parse_days_rejects_bad_input(text):
    assert parse_days(text) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1", (1, "day")),
        ("12", (12, "day")),
        ("0", (0, "day")),
        ("12天", (12, "day")),
        ("3日", (3, "day")),
        ("1张", (1, "card")),
        ("2张卡", (2, "card")),
        ("1个月", (1, "card")),
        ("3月", (3, "card")),
    ],
)
def test_parse_quantity_reads_unit(text, expected):
    assert parse_quantity(text) == expected


@pytest.mark.parametrize("text", ["", "abc", "1.5", "-1", "25张", "401天"])
def test_parse_quantity_rejects_bad_input(text):
    assert parse_quantity(text) is None


def test_parse_quantity_without_unit_is_days_not_cards():
    """`/月卡 原神 1` 是 1 天，不是 1 张 —— 首次登记不该逼人算 30 天。"""

    assert parse_quantity("1") == (1, "day")
    assert parse_quantity("1张") == (1, "card")


def test_remaining_days_counts_calendar_days():
    expire = end_of_day(NOW.date() + timedelta(days=3))
    assert remaining_days(expire, NOW) == 3
    # 当天到期算 0，不因为还没到 23:59 就算 1
    same_day = end_of_day(NOW.date())
    assert remaining_days(same_day, NOW) == 0


def test_extend_keeps_unexpired_expiry():
    base = end_of_day(NOW.date() + timedelta(days=10))
    card = extend(base, NOW, DEFAULT_CARD_DAYS, 1)
    assert card == end_of_day(NOW.date() + timedelta(days=40))


def test_extend_restarts_from_today_when_expired():
    stale = end_of_day(NOW.date() - timedelta(days=5))
    card = extend(stale, NOW, DEFAULT_CARD_DAYS, 2)
    assert card == end_of_day(NOW.date() + timedelta(days=60))


def test_extend_multiplies_count():
    card = extend(None, NOW, DEFAULT_CARD_DAYS, 3)
    assert remaining_days(card, NOW) == 90


def test_set_remaining_pins_expiry():
    card = set_remaining(NOW, 12)
    assert remaining_days(card, NOW) == 12


@pytest.mark.parametrize(
    ("remaining", "expected"),
    [
        (30, None),
        (9, None),
        (4, None),
        (3, 3),
        (2, 3),
        (1, 1),
        (0, 0),
    ],
)
def test_tier_for_picks_nearest_reached_tier(remaining, expected):
    assert tier_for(remaining, DEFAULT_CARD_TIERS) == expected


def test_tier_for_without_tiers_returns_none():
    assert tier_for(3, ()) is None


@pytest.mark.parametrize(("remaining", "expected"), [(3, 3), (1, 1), (0, None), (-1, None)])
def test_tier_for_without_zero_skips_expiry_day(remaining, expected):
    # 配 3,1 不配 0，就是不想在到期当天再被提醒一次
    assert tier_for(remaining, (3, 1)) == expected

@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, DEFAULT_CARD_TIERS),
        ("", DEFAULT_CARD_TIERS),
        ("3,1,0", (0, 1, 3)),
        ("7,3,1,0", (0, 1, 3, 7)),
        ("7，3", (3, 7)),
        ([7, 3, 3], (3, 7)),
        ("abc", DEFAULT_CARD_TIERS),
        ("400", DEFAULT_CARD_TIERS),
    ],
)
def test_normalize_tiers(value, expected):
    assert normalize_tiers(value) == expected


def test_card_roundtrip_through_dict():
    card = make_card(5, {"7": "2027-03-01"})
    restored = MonthlyCard.from_dict("genshin", card.to_dict())
    assert restored is not None
    assert restored.game_id == "genshin"
    assert restored.name == "原神"
    assert restored.expire == card.expire
    assert restored.sent == {"7": "2027-03-01"}


def test_card_from_dict_tolerates_broken_payload():
    assert MonthlyCard.from_dict("genshin", None) is None
    assert MonthlyCard.from_dict("genshin", {}) is None
    assert MonthlyCard.from_dict("genshin", {"expire": "not-a-date"}) is None


def test_card_from_dict_assumes_game_timezone_when_naive():
    card = MonthlyCard.from_dict("genshin", {"expire": "2027-03-05T23:59:59"})
    assert card is not None
    assert card.expire.tzinfo is not None
    assert card.expire.utcoffset() == timedelta(hours=8)


def test_build_card_notice_shows_days_and_date():
    text = build_card_notice(make_card(3), NOW)
    assert "原神" in text
    assert "还剩 3 天" in text
    assert "03-04" in text


def test_build_card_notice_when_due_today():
    text = build_card_notice(make_card(0), NOW)
    assert "今天就到期了" in text


def test_build_renew_reply_reports_new_expiry():
    card = make_card(32)
    text = build_renew_reply(card, NOW, 1, DEFAULT_CARD_DAYS)
    assert "已续 1 张（30 天）" in text
    assert "当前剩余 32 天" in text
    assert "到期日" in text


def test_card_entries_are_the_two_buttons():
    entries = card_entries(make_card(), DEFAULT_CARD_DAYS)
    assert [label for label, _ in entries] == ["已续1张（30天）", "自定义张数"]
    assert entries[0][1] == {"mc": "renew", "g": "genshin", "n": 1}
    assert entries[1][1] == {"mc": "more", "g": "genshin"}


def test_describe_list_when_empty_gives_usage():
    text = describe_list([], NOW)
    assert "/月卡 原神 1" in text


def test_describe_list_shows_every_card_sorted_by_expiry():
    soon = make_card(2)
    late = MonthlyCard(
        game_id="starrail",
        name="崩坏：星穹铁道",
        expire=end_of_day(NOW.date() + timedelta(days=40)),
    )
    text = describe_list([late, soon], NOW)
    assert text.index("原神") < text.index("崩坏：星穹铁道")
    assert "还剩 2 天" in text
    assert "还剩 40 天" in text


def test_describe_list_marks_expired_card():
    card = make_card(-3)
    text = describe_list([card], NOW)
    assert "已过期" in text


def test_custom_game_id_is_stable_and_namespaced():
    # 崩坏3 这类不在内置列表里的游戏，同一个名字必须永远落到同一条记录
    assert custom_game_id("崩坏3") == custom_game_id("  崩坏 3  ")
    assert custom_game_id("崩坏3").startswith("custom:")
    assert is_custom_game(custom_game_id("崩坏3"))


def test_custom_game_id_keeps_different_names_apart():
    assert custom_game_id("崩坏3") != custom_game_id("崩坏学园2")
    assert custom_game_id("") == "custom:"


def test_is_custom_game_rejects_builtin_ids():
    assert not is_custom_game("genshin")
    assert not is_custom_game(None)


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        # 名字自己带空格时，只有尾巴上的数字才是数量
        (["崩坏", "3", "12"], ("崩坏 3", "12")),
        (["崩坏", "3", "1张"], ("崩坏 3", "1张")),
        (["崩坏", "3", "剩12天"], ("崩坏 3", "剩12天")),
        (["崩坏", "3", "删"], ("崩坏 3", "删")),
        (["原神", "12"], ("原神", "12")),
        (["原神"], ("原神", "")),
        ([], ("", "")),
        # 名字末尾本来就是数字时没法区分，按「数字=天数」处理
        (["崩坏", "3"], ("崩坏", "3")),
    ],
)
def test_split_card_args(tokens, expected):
    assert split_card_args(tokens) == expected
