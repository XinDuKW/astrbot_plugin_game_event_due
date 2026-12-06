"""月卡提醒的投递行为：只走私聊、同档位一天一次、失败留到下一轮。"""

from __future__ import annotations

import asyncio
import functools
from datetime import datetime, timedelta

from astrbot_plugin_game_event_due.services.message_formatter import MessageSettings
from astrbot_plugin_game_event_due.services.monthly_card_service import (
    MonthlyCard,
    MonthlyCardSettings,
    end_of_day,
)
from astrbot_plugin_game_event_due.services.polling_service import (
    ActivityPollingService,
    CycleReport,
    PollingSettings,
)
from astrbot_plugin_game_event_due.services.reminder_service import ReminderPolicy
from astrbot_plugin_game_event_due.services.subscription_service import SubscriptionService
from astrbot_plugin_game_event_due.sources.base import GAME_TIMEZONE


def _sync(fn):
    """把 async 用例包成同步函数：这个仓库没有 pytest-asyncio 插件。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


PRIVATE = "qq_official:FriendMessage:10001"
GROUP = "qq_official:GroupMessage:20002"


class FakeDelivery:
    """只记录发了什么，不去碰 AstrBot 的消息组件。"""

    def __init__(self, *, ok: bool = True, button: bool = True) -> None:
        self.ok = ok
        self.button = button
        self.sent: list[tuple[str, str]] = []

    def supports_button(self, umo: str) -> bool:
        return self.button

    def build_monthly_card_rows(self, entries):
        return [("rows", tuple(label for label, _ in entries))]

    async def send_parts(self, umo, parts, settings=None, **kwargs):
        self.sent.append((umo, parts[0].value))
        return self.ok


class FakeRegistry:
    def __init__(self, games: dict[str, object]) -> None:
        self.games = games

    def get(self, game_id: str):
        return self.games.get(game_id)


class FakeGame:
    def __init__(self, game_id: str, name: str) -> None:
        self.game_id = game_id
        self.name = name


def build_service(delivery: FakeDelivery) -> ActivityPollingService:
    store: dict[str, object] = {}

    async def get_kv(key, default):
        return store.get(key, default)

    async def put_kv(key, value):
        store[key] = value

    subscriptions = SubscriptionService(get_kv, put_kv)
    return ActivityPollingService(
        registry=FakeRegistry({"genshin": FakeGame("genshin", "原神")}),
        subscriptions=subscriptions,
        delivery=delivery,
        settings=PollingSettings(
            monthly_card=MonthlyCardSettings(enabled=True, tiers=(3, 1, 0), days=30)
        ),
        default_policy=ReminderPolicy(),
        message_settings=MessageSettings(),
    )


async def seed(service: ActivityPollingService, umo: str, remaining: int) -> MonthlyCard:
    now = datetime.now(GAME_TIMEZONE)
    card = MonthlyCard(
        game_id="genshin",
        name="原神",
        expire=end_of_day(now.date() + timedelta(days=remaining)),
    )
    data = await service.subscriptions.get_monthly_cards()
    service.subscriptions.put_monthly_card(data, umo, card)
    await service.subscriptions.save_monthly_cards(data)
    return card


@_sync
async def test_private_card_in_tier_is_delivered_and_marked():
    delivery = FakeDelivery()
    service = build_service(delivery)
    await seed(service, PRIVATE, 3)

    report = CycleReport()
    await service._check_monthly_cards(report)

    assert report.monthly_cards == 1
    assert len(delivery.sent) == 1
    assert delivery.sent[0][0] == PRIVATE
    assert "还剩 3 天" in delivery.sent[0][1]

    data = await service.subscriptions.get_monthly_cards()
    card = data[PRIVATE]["genshin"]
    assert card.sent == {"3": datetime.now(GAME_TIMEZONE).date().isoformat()}


@_sync
async def test_same_tier_is_not_repeated_on_the_same_day():
    delivery = FakeDelivery()
    service = build_service(delivery)
    await seed(service, PRIVATE, 3)

    await service._check_monthly_cards(CycleReport())
    await service._check_monthly_cards(CycleReport())

    assert len(delivery.sent) == 1


@_sync
async def test_group_sessions_never_get_card_notices():
    delivery = FakeDelivery()
    service = build_service(delivery)
    await seed(service, GROUP, 3)

    report = CycleReport()
    await service._check_monthly_cards(report)

    assert delivery.sent == []
    assert report.monthly_cards == 0


@_sync
async def test_far_from_expiry_is_silent():
    delivery = FakeDelivery()
    service = build_service(delivery)
    await seed(service, PRIVATE, 9)

    await service._check_monthly_cards(CycleReport())

    assert delivery.sent == []


@_sync
async def test_expired_card_is_not_nagged():
    delivery = FakeDelivery()
    service = build_service(delivery)
    await seed(service, PRIVATE, -2)

    await service._check_monthly_cards(CycleReport())

    assert delivery.sent == []


@_sync
async def test_failed_send_is_retried_next_round():
    delivery = FakeDelivery(ok=False)
    service = build_service(delivery)
    await seed(service, PRIVATE, 1)

    await service._check_monthly_cards(CycleReport())
    data = await service.subscriptions.get_monthly_cards()
    assert data[PRIVATE]["genshin"].sent == {}

    delivery.ok = True
    report = CycleReport()
    await service._check_monthly_cards(report)
    assert report.monthly_cards == 1
    assert len(delivery.sent) == 2


@_sync
async def test_disabled_setting_sends_nothing():
    delivery = FakeDelivery()
    service = build_service(delivery)
    service.settings = PollingSettings(
        monthly_card=MonthlyCardSettings(enabled=False),
    )
    await seed(service, PRIVATE, 1)

    await service._check_monthly_cards(CycleReport())

    assert delivery.sent == []


@_sync
async def test_renewal_clears_sent_tiers():
    delivery = FakeDelivery()
    service = build_service(delivery)
    card = await seed(service, PRIVATE, 3)
    await service._check_monthly_cards(CycleReport())

    data = await service.subscriptions.get_monthly_cards()
    stored = data[PRIVATE]["genshin"]
    assert stored.sent

    from astrbot_plugin_game_event_due.services.monthly_card_service import extend

    renewed = MonthlyCard(
        game_id=stored.game_id,
        name=stored.name,
        expire=extend(stored.expire, datetime.now(GAME_TIMEZONE), 30, 1),
        sent={},
    )
    service.subscriptions.put_monthly_card(data, PRIVATE, renewed)
    await service.subscriptions.save_monthly_cards(data)

    again = await service.subscriptions.get_monthly_cards()
    assert again[PRIVATE]["genshin"].sent == {}
    assert card.game_id == renewed.game_id