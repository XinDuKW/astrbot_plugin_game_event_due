"""整条消息渲染成一张图：版式函数与服务层降级路径。"""

from __future__ import annotations

import asyncio

import pytest

from astrbot_plugin_game_event_due.services import card_render_service
from astrbot_plugin_game_event_due.services.delivery_service import (
    SEND_IMAGE,
    SEND_TEXT,
    ActivityDeliveryService,
    SendItem,
)
from astrbot_plugin_game_event_due.services.message_formatter import (
    MessagePart,
    MessageSettings,
)
from astrbot_plugin_game_event_due.services import delivery_service as delivery_module

pytestmark = pytest.mark.skipif(
    not card_render_service.pillow_available(), reason="本环境没有 Pillow"
)

UMO = "qq_official:FriendMessage:123456"


class FakeMeta:
    def __init__(self, platform_id: str, name: str) -> None:
        self.id = platform_id
        self.name = name


class FakePlatform:
    def __init__(self, platform_id: str, name: str) -> None:
        self._meta = FakeMeta(platform_id, name)

    def meta(self) -> FakeMeta:
        return self._meta


class FakePlatformManager:
    def __init__(self, *platforms: FakePlatform) -> None:
        self._insts = list(platforms)

    def get_insts(self) -> list[FakePlatform]:
        return self._insts


class FakeContext:
    def __init__(self, *platforms: tuple[str, str]) -> None:
        self.sent: list[tuple[str, object]] = []
        self.platform_manager = (
            FakePlatformManager(*(FakePlatform(*item) for item in platforms))
            if platforms
            else None
        )

    async def send_message(self, umo: str, chain: object) -> None:
        self.sent.append((umo, chain))


def sample_items():
    return [
        ("text", "🚨 2 个活动马上就要结束了！", None),
        ("text", "🟥 【剩余不足24小时】无音消除（剩余 5小时）\n开始：10-22 10:00", None),
        ("text", "🟩 【剩余不足7天】式的破晓（剩余 6天）", None),
    ]


def test_render_card_returns_png():
    data = card_render_service.render_card(sample_items())
    assert data.startswith(b"\x89PNG")
    assert len(data) > 1000


def test_render_card_width_and_growth():
    from PIL import Image
    from io import BytesIO

    short = Image.open(BytesIO(card_render_service.render_card(sample_items()[:1])))
    long = Image.open(
        BytesIO(card_render_service.render_card(sample_items()))
    )
    assert short.size[0] == card_render_service.CARD_WIDTH
    assert long.size[0] == card_render_service.CARD_WIDTH
    assert long.size[1] > short.size[1]


def test_render_card_accepts_image_bytes():
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (200, 100), (30, 90, 200)).save(buffer, format="PNG")
    items = [("text", "带封面的活动", None), ("image", "", buffer.getvalue())]
    data = card_render_service.render_card(items)
    assert data.startswith(b"\x89PNG")


def test_render_card_rejects_empty_input():
    with pytest.raises(ValueError):
        card_render_service.render_card([])


def test_items_of_collapses_to_one_image_when_card_mode():
    service = ActivityDeliveryService(FakeContext(), MessageSettings(), resolver=None)
    parts = [MessagePart("text", "第一段"), MessagePart("text", "第二段")]
    items = asyncio.run(
        service.items_of(parts, MessageSettings(render_as_card=True))
    )
    assert len(items) == 1
    assert items[0].kind == SEND_IMAGE
    assert items[0].data and items[0].data.startswith(b"\x89PNG")


def test_items_of_keeps_text_when_card_mode_off():
    service = ActivityDeliveryService(FakeContext(), MessageSettings(), resolver=None)
    parts = [MessagePart("text", "第一段"), MessagePart("text", "第二段")]
    items = asyncio.run(
        service.items_of(parts, MessageSettings(render_as_card=False))
    )
    assert [item.kind for item in items] == [SEND_TEXT, SEND_TEXT]


def test_items_of_falls_back_when_renderer_fails(monkeypatch):
    def boom(items):
        raise RuntimeError("画不出来")

    monkeypatch.setattr(delivery_module, "render_card", boom)
    service = ActivityDeliveryService(FakeContext(), MessageSettings(), resolver=None)
    parts = [MessagePart("text", "第一段"), MessagePart("text", "第二段")]
    items = asyncio.run(
        service.items_of(parts, MessageSettings(render_as_card=True))
    )
    assert [item.kind for item in items] == [SEND_TEXT, SEND_TEXT]


def test_card_mode_disables_markdown_and_forward():
    service = ActivityDeliveryService(
        FakeContext(("aiocqhttp", "aiocqhttp")), MessageSettings(), resolver=None
    )
    # split 分支才会真的画卡片；markdown 分支在能发 markdown 的平台上会降级成 markdown
    settings = MessageSettings(
        render_as_card=True, use_forward_node=True, card_button_mode="split"
    )
    assert service.message_style(UMO, settings) == "plain"
    assert service._can_forward(UMO, settings) is False


def test_card_budget_raises_small_cover_budget():
    relaxed = ActivityDeliveryService._card_budget(
        MessageSettings(render_as_card=True, cover_max_total_mb=1)
    )
    assert relaxed.cover_max_total_mb == delivery_module.CARD_COVER_BUDGET_MB
    unlimited = ActivityDeliveryService._card_budget(
        MessageSettings(render_as_card=True, cover_max_total_mb=0)
    )
    assert unlimited.cover_max_total_mb == 0


def test_send_items_keep_single_image_chain():
    service = ActivityDeliveryService(FakeContext(), MessageSettings(), resolver=None)
    chain = service.build_chain([SendItem(SEND_IMAGE, data=b"\x89PNG\r\n\x1a\n")])
    assert len(chain) == 1


def test_send_parts_drops_card_when_buttons_attached():
    # 卡片是「只有图片」的消息，AstrBot 会把按钮文字拼成正文；带按钮时不能画卡片
    context = FakeContext(("qq_official", "qq_official"))
    service = ActivityDeliveryService(context, MessageSettings(), resolver=None)
    row = object()
    settings = MessageSettings(render_as_card=True, use_forward_node=True)
    ok = asyncio.run(
        service.send_parts(
            UMO,
            [MessagePart("text", "🎴 原神 · 月卡")],
            settings,
            extra_rows=[row],
        )
    )
    assert ok is True
    chain = context.sent[-1][1].chain
    # 正文保住了，按钮也还在
    assert any(getattr(part, "text", "") == "🎴 原神 · 月卡" for part in chain)
    assert row in chain


def test_send_parts_keeps_card_when_platform_has_no_buttons():
    # OneBot 没有按钮，卡片照画，不因为 extra_rows 退化成文字
    context = FakeContext(("aiocqhttp", "aiocqhttp"))
    service = ActivityDeliveryService(context, MessageSettings(), resolver=None)
    settings = MessageSettings(render_as_card=True)
    ok = asyncio.run(
        service.send_parts(
            "aiocqhttp:FriendMessage:1",
            [MessagePart("text", "🎴 原神 · 月卡")],
            settings,
            extra_rows=[object()],
        )
    )
    assert ok is True
    chain = context.sent[-1][1].chain
    assert len(chain) == 1


def test_card_split_mode_sends_button_in_followup():
    # split 模式：卡片照画，按钮另发一条（QQ 的图片消息不渲染键盘）
    context = FakeContext(("qq_official", "qq_official"))
    service = ActivityDeliveryService(context, MessageSettings(), resolver=None)
    row = object()
    settings = MessageSettings(render_as_card=True, card_button_mode="split")
    ok = asyncio.run(
        service.send_parts(
            UMO,
            [MessagePart("text", "🎴 原神 · 月卡\n还剩 3 天（03-04 23:59 到期）")],
            settings,
            extra_rows=[row],
        )
    )
    assert ok is True
    # 两条消息：第一条只有那张图，第二条是标题 + 按钮
    assert len(context.sent) == 2
    first = context.sent[0][1].chain
    assert len(first) == 1
    assert getattr(first[0], "data", None)
    second = context.sent[1][1].chain
    assert getattr(second[0], "text", "") == "🎴 原神 · 月卡"
    assert row in second


def test_card_caption_uses_first_non_empty_line():
    parts = [
        MessagePart("text", "  \n  🎴 原神 · 月卡\n还剩 3 天"),
        MessagePart("image", "https://example.com/a.png"),
    ]
    assert ActivityDeliveryService._card_caption(parts) == "🎴 原神 · 月卡"
    assert ActivityDeliveryService._card_caption([MessagePart("image", "x")]) == ""


def test_card_markdown_mode_falls_back_to_markdown_message():
    # markdown 分支：能发 markdown 的平台不画卡片，按钮跟着同一条消息
    context = FakeContext(("qq_official", "qq_official"))
    service = ActivityDeliveryService(context, MessageSettings(), resolver=None)
    row = object()
    settings = MessageSettings(render_as_card=True, card_button_mode="markdown")
    ok = asyncio.run(
        service.send_parts(
            UMO,
            [MessagePart("text", "🎴 原神 · 月卡\n还剩 3 天")],
            settings,
            extra_rows=[row],
        )
    )
    assert ok is True
    # 只有一条消息，里面是文字 + 按钮，没有图片
    assert len(context.sent) == 1
    chain = context.sent[0][1].chain
    assert getattr(chain[0], "text", "").startswith("🎴 原神")
    assert row in chain
    assert not any(getattr(item, "data", None) for item in chain)


def test_card_markdown_mode_keeps_card_when_platform_has_no_markdown():
    # OneBot 既没有 markdown 也没有按钮：分支不该把卡片也一起关掉
    context = FakeContext(("aiocqhttp", "aiocqhttp"))
    service = ActivityDeliveryService(context, MessageSettings(), resolver=None)
    settings = MessageSettings(render_as_card=True, card_button_mode="markdown")
    assert service.card_enabled("aiocqhttp:FriendMessage:1", settings) is True
    assert service.card_enabled(UMO, settings) is False


def test_card_survives_forced_markdown_on_platform_without_markdown():
    # 强制 Markdown 只在能发 Markdown 的平台上有意义；OneBot 上不能因此丢掉卡片
    context = FakeContext(("aiocqhttp", "aiocqhttp"))
    service = ActivityDeliveryService(context, MessageSettings(), resolver=None)
    settings = MessageSettings(
        render_as_card=True,
        card_button_mode="markdown",
        markdown_mode="on",
    )
    assert service.card_enabled("aiocqhttp:FriendMessage:1", settings) is True
    assert service.card_enabled(UMO, settings) is False


def test_card_split_mode_cards_everywhere():
    context = FakeContext(("aiocqhttp", "aiocqhttp"))
    service = ActivityDeliveryService(context, MessageSettings(), resolver=None)
    settings = MessageSettings(render_as_card=True, card_button_mode="split")
    assert service.card_enabled("aiocqhttp:FriendMessage:1", settings) is True
    assert service.card_enabled(UMO, settings) is True