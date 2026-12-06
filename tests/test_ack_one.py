"""按活动粒度的「别再催这个」按钮：一个活动一颗按钮，点下去只停那一个。"""

from __future__ import annotations

from datetime import datetime, timedelta

from astrbot.api.message_components import ActionRow

from astrbot_plugin_game_event_due.services.delivery_service import (
    ACK_GAME_BUTTON_ID,
    ACK_GAME_LABEL_SUFFIX,
    ACK_ONE_BUTTON_ID,
    ACK_ONE_LABEL_MAX,
    ACK_ONE_MAX,
    ACK_ONE_PER_ROW,
    ActivityDeliveryService,
)
from astrbot_plugin_game_event_due.services.subscription_service import (
    SubscriptionService,
)
from astrbot_plugin_game_event_due.services.urgent_dm_service import (
    UrgentDmSettings,
    UrgentTargetState,
    mark_sent,
    should_notify_now,
)
from astrbot_plugin_game_event_due.sources.base import Activity, GAME_TIMEZONE

NOW = datetime(2026, 9, 10, 12, 0, tzinfo=GAME_TIMEZONE)
UMO = "qq_official:FriendMessage:openid-abc"


def make_activity(
    name: str,
    *,
    hours: float = 6,
    activity_id: str | None = None,
    game_id: str = "sr",
) -> Activity:
    return Activity(
        game_id=game_id,
        activity_id=activity_id or f"{game_id}-{name}",
        name=name,
        start_time=NOW - timedelta(days=2),
        end_time=NOW + timedelta(hours=hours),
    )


def settings(**kwargs) -> UrgentDmSettings:
    base = {"enabled": True}
    base.update(kwargs)
    return UrgentDmSettings(**base)


def record(
    data: dict,
    *activities: Activity,
    umo: str = UMO,
) -> None:
    for activity in activities:
        SubscriptionService.record_urgent_state(
            data, umo, activity, mark_sent(UrgentTargetState(), NOW)
        )


# ---- 按钮拼装 ----


def test_ack_one_rows_are_empty_without_entries():
    assert ActivityDeliveryService.build_ack_one_rows([]) == []


def test_ack_one_row_puts_one_button_per_activity():
    rows = ActivityDeliveryService.build_ack_one_rows(
        [("无音消除", {"ack_uid": "sr|a"}), ("签到奖励", {"ack_uid": "ww|b"})]
    )
    assert len(rows) == 1
    assert isinstance(rows[0], ActionRow)
    buttons = rows[0].buttons
    assert [button.label for button in buttons] == ["无音消除", "签到奖励"]
    assert [button.action.data for button in buttons] == [
        {"ack_uid": "sr|a"},
        {"ack_uid": "ww|b"},
    ]


def test_ack_one_labels_are_truncated():
    rows = ActivityDeliveryService.build_ack_one_rows([("很长" * 12, {"ack_uid": "sr|a"})])
    assert len(rows[0].buttons[0].label) == ACK_ONE_LABEL_MAX


def test_ack_one_blank_label_falls_back():
    rows = ActivityDeliveryService.build_ack_one_rows([("", {"ack_uid": "sr|a"})])
    assert rows[0].buttons[0].label == "活动"


def test_ack_one_rows_wrap_by_row_size():
    entries = [(f"活动{i}", {"ack_uid": f"sr|{i}"}) for i in range(7)]
    rows = ActivityDeliveryService.build_ack_one_rows(entries)
    assert [len(row.buttons) for row in rows] == [ACK_ONE_PER_ROW, 2]


def test_ack_one_truncates_and_keeps_game_button_last():
    entries = [(f"活动{i}", {"ack_uid": f"sr|{i}"}) for i in range(ACK_ONE_MAX + 5)]
    rows = ActivityDeliveryService.build_ack_one_rows(
        entries, game_entry=("原神都别催了", {"ack_game": "sr"}),
    )
    buttons = [button for row in rows for button in row.buttons]
    # 活动按钮封顶在 ACK_ONE_MAX，游戏级按钮永远留最后一格
    assert len(buttons) == ACK_ONE_MAX + 1
    assert buttons[-1].label == "原神都别催了"
    assert buttons[-1].action.data == {"ack_game": "sr"}


def test_ack_one_button_ids_are_unique():
    # QQ 适配器的 _parse_keyboard 遇到重复 id 会整条消息抛错，必须全键盘唯一
    entries = [(f"活动{i}", {"ack_uid": f"sr|{i}"}) for i in range(12)]
    rows = ActivityDeliveryService.build_ack_one_rows(
        entries, game_entry=("铁都别催了", {"ack_game": "sr"})
    )
    ids = [button.id for row in rows for button in row.buttons]
    assert len(ids) == len(set(ids))
    assert all(item.startswith(ACK_ONE_BUTTON_ID) for item in ids[:-1])
    assert ids[-1].startswith(ACK_GAME_BUTTON_ID)


def test_game_button_uses_its_own_id_prefix():
    rows = ActivityDeliveryService.build_ack_one_rows(
        [("活动", {"ack_uid": "sr|a"})],
        game_entry=("铁" + ACK_GAME_LABEL_SUFFIX, {"ack_game": "sr"}),
    )
    assert rows[0].buttons[-1].id.startswith(ACK_GAME_BUTTON_ID)


# ---- 点下去只停那一个 ----


def test_ack_by_uid_stops_only_that_activity():
    data: dict = {}
    first = make_activity("无音消除", hours=5)
    second = make_activity("限时挑战", hours=9)
    record(data, first, second)

    acked = SubscriptionService.ack_urgent_uids(data, UMO, NOW, [first.uid])
    assert acked == ["无音消除"]
    bucket = data[UMO]["activities"]
    assert bucket[first.uid]["acked"] is True
    assert "acked" not in bucket[second.uid]
    # 名字与结束时间要留着，管理页和回执都靠它
    assert bucket[first.uid]["name"] == "无音消除"
    assert bucket[first.uid]["end"]


def test_ack_by_uid_is_idempotent():
    data: dict = {}
    activity = make_activity("无音消除")
    record(data, activity)
    assert SubscriptionService.ack_urgent_uids(data, UMO, NOW, [activity.uid]) == ["无音消除"]
    assert SubscriptionService.ack_urgent_uids(data, UMO, NOW, [activity.uid]) == []


def test_ack_by_uid_ignores_unknown_and_blank():
    data: dict = {}
    record(data, make_activity("无音消除"))
    assert SubscriptionService.ack_urgent_uids(data, UMO, NOW, ["sr|不存在"]) == []
    assert SubscriptionService.ack_urgent_uids(data, UMO, NOW, []) == []
    assert SubscriptionService.ack_urgent_uids({}, UMO, NOW, ["sr|a"]) == []


def test_ack_by_game_stops_all_activities_of_that_game():
    data: dict = {}
    first = make_activity("无音消除", game_id="sr")
    second = make_activity("限时挑战", game_id="sr")
    other = make_activity("签到奖励", game_id="ww")
    record(data, first, second, other)

    acked = SubscriptionService.ack_urgent_games(data, UMO, NOW, ["sr"])
    assert sorted(acked) == ["无音消除", "限时挑战"]
    bucket = data[UMO]["activities"]
    assert bucket[first.uid]["acked"] is True
    assert bucket[second.uid]["acked"] is True
    assert "acked" not in bucket[other.uid]


def test_ack_by_game_skips_already_acked():
    data: dict = {}
    activity = make_activity("无音消除")
    record(data, activity)
    SubscriptionService.ack_urgent_uids(data, UMO, NOW, [activity.uid])
    assert SubscriptionService.ack_urgent_games(data, UMO, NOW, ["sr"]) == []


def test_acked_activity_stops_notifying():
    data: dict = {}
    activity = make_activity("无音消除", hours=3)
    record(data, activity)
    state = data[UMO]["activities"][activity.uid]
    assert should_notify_now(activity, state, NOW, settings(repeat_minutes=1)) is False

    SubscriptionService.ack_urgent_uids(data, UMO, NOW, [activity.uid])
    state = data[UMO]["activities"][activity.uid]
    assert should_notify_now(activity, state, NOW, settings(repeat_minutes=1)) is False


def test_acked_one_keeps_the_other_notifying():
    """点一个按钮之后，同批里没点的那条还得继续催。"""
    data: dict = {}
    stopped = make_activity("无音消除", hours=3)
    still = make_activity("限时挑战", hours=3)
    record(data, stopped, still)

    SubscriptionService.ack_urgent_uids(data, UMO, NOW, [stopped.uid])
    later = NOW + timedelta(minutes=90)
    bucket = data[UMO]["activities"]
    assert not should_notify_now(
        stopped, bucket[stopped.uid], later, settings(repeat_minutes=60)
    )
    assert should_notify_now(
        still, bucket[still.uid], later, settings(repeat_minutes=60)
    )
