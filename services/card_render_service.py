"""把一条提醒消息的全部内容（文字 + 封面）画成一张图。

为什么不用 AstrBot 的 t2i：自定义模板必须走网络端点（本地策略直接
NotImplementedError），纯文本渲染又不下载远程图片，封面会变成一行 markdown
原文。自己用 Pillow 画，封面、颜色方块、剩余时间全在手里，也不依赖第三方端点。

本模块是纯渲染函数，不 import astrbot；Pillow 缺失时 ``render_card`` 抛
``RuntimeError``，由调用方降级回原来的「文字 + 多图」发送。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from typing import Iterable, Mapping, Sequence

try:  # pragma: no cover - 取决于运行环境是否装了 Pillow
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]


# ---- 版式参数 ----

CARD_WIDTH = 720
CARD_PADDING = 28
CARD_CONTENT_WIDTH = CARD_WIDTH - CARD_PADDING * 2
CARD_BG = (255, 255, 255)
CARD_INK = (31, 35, 40)
CARD_INK_SOFT = (90, 96, 105)
CARD_RULE = (226, 230, 235)
CARD_IMAGE_RADIUS = 10
# 封面统一裁成这个高度的横幅：各游戏高度一致，长图不会失控
CARD_IMAGE_HEIGHT = 280
CARD_BODY_SIZE = 22
CARD_HEAD_SIZE = 30
CARD_SECTION_SIZE = 26
CARD_ACTIVITY_SIZE = 24
CARD_ACTIVITY_GAP = 14
CARD_RULE_THICKNESS = 3
CARD_RULE_GAP = 20

# 颜色方块：UI 上认 emoji，字库里却不一定有对应字形（微软雅黑就没有），
# 所以这里自己画圆角矩形，颜色固定，跨平台一致。
MARKER_COLORS: dict[str, tuple[int, int, int]] = {
    "🟥": (222, 62, 62),
    "🟧": (243, 124, 31),
    "🟨": (232, 194, 30),
    "🟩": (46, 160, 75),
    "🟦": (47, 111, 208),
    "🟪": (139, 92, 214),
    "🟫": (139, 94, 60),
    "⬜": (210, 214, 220),
    "⬛": (43, 47, 54),
}

_CJK_FONT_CANDIDATES = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
)

_BOLD_FONT_CANDIDATES = (
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
)

_EMOJI_FONT_CANDIDATES = (
    "C:/Windows/Fonts/seguiemj.ttf",
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/System/Library/Fonts/Apple Color Emoji.ttc",
)


def _first_existing(paths: Iterable[str]) -> str:
    import os

    for path in paths:
        if os.path.exists(path):
            return path
    return ""


@lru_cache(maxsize=32)
def _load_font(size: int, bold: bool = False):
    """按字号取中文字体，拿不到就退回 Pillow 内置位图字体。"""
    if ImageFont is None:
        return None
    path = _first_existing(_BOLD_FONT_CANDIDATES if bold else _CJK_FONT_CANDIDATES)
    if path:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    try:
        return ImageFont.load_default()
    except Exception:
        return None


@lru_cache(maxsize=8)
def _load_emoji_font(size: int):
    """彩色 emoji 字体。没有也不影响，方块我们自绘。"""
    if ImageFont is None:
        return None
    path = _first_existing(_EMOJI_FONT_CANDIDATES)
    if not path:
        return None
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return None


def _is_emoji(ch: str) -> bool:
    code = ord(ch)
    return (
        0x1F000 <= code <= 0x1FAFF
        or 0x2600 <= code <= 0x27BF
        or 0x2B00 <= code <= 0x2BFF
        or code in (0x2728, 0x2705, 0x274C)
    )


def _runs(text: str) -> list[tuple[bool, str]]:
    """把一行拆成「普通文字」「emoji」两类片段，分别绘制。"""
    out: list[tuple[bool, str]] = []
    for ch in text:
        if ch in ("\ufe0f", "\u200d"):
            continue
        flag = _is_emoji(ch)
        if out and out[-1][0] == flag:
            out[-1] = (flag, out[-1][1] + ch)
        else:
            out.append((flag, ch))
    return out


def _font_size(font) -> int:
    return int(getattr(font, "size", CARD_BODY_SIZE) or CARD_BODY_SIZE)


def _char_width(ch: str, font) -> float:
    if _is_emoji(ch):
        return float(_font_size(font)) * 1.02
    try:
        return float(font.getlength(ch))
    except Exception:
        return float(_font_size(font)) * 0.55


def _wrap_line(text: str, font, max_width: float) -> list[str]:
    if not text:
        return [""]
    wrapped: list[str] = []
    current = ""
    width = 0.0
    for ch in text:
        step = _char_width(ch, font)
        if current and width + step > max_width:
            wrapped.append(current)
            current = ch
            width = step
        else:
            current += ch
            width += step
    wrapped.append(current)
    return wrapped


def _is_rule(text: str) -> bool:
    body = text.strip()
    if len(body) < 5:
        return False
    return all(ch in "━─—－-=·" for ch in body)


def _is_head(text: str, index: int) -> bool:
    body = text.strip()
    if index == 0:
        return True
    return body.startswith(("｜", "|", "🎮", "🚨", "🧪", "【"))


@dataclass(frozen=True, slots=True)
class CardLine:
    """一行已经排好版的文字。"""

    text: str
    size: int
    bold: bool
    gap_after: int


@dataclass(frozen=True, slots=True)
class CardImage:
    """一张已经缩放到内容宽度内的封面。"""

    image: object
    height: int


_Item = tuple[str, str, bytes | None]


def _open_image(data: bytes | None):
    if not data:
        return None
    try:
        image = Image.open(BytesIO(data))
        image.load()
        return image.convert("RGB")
    except Exception:
        return None


def _cover_banner(image, target_width: int, target_height: int):
    """把封面居中裁成固定比例的横幅，各游戏高度一致。"""

    width, height = image.size
    if width <= 0 or height <= 0:
        return None
    ratio = target_width / float(target_height)
    if width / float(height) > ratio:
        # 太宽：裁掉左右
        crop_w = max(1, int(height * ratio))
        left = (width - crop_w) // 2
        box = (left, 0, left + crop_w, height)
    else:
        # 太高：裁掉上下
        crop_h = max(1, int(width / ratio))
        top = (height - crop_h) // 2
        box = (0, top, width, top + crop_h)
    return image.crop(box).resize((target_width, target_height), Image.LANCZOS)


def _rounded(image, radius: int):
    mask = Image.new("L", image.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, image.size[0] - 1, image.size[1] - 1), radius=radius, fill=255
    )
    out = Image.new("RGB", image.size, CARD_BG)
    out.paste(image, (0, 0), mask)
    return out


def _blocks(items: Sequence[_Item], marker_colors: Mapping[str, tuple[int, int, int]]):
    """把发送用的段落切片转成排版块。"""
    blocks: list[object] = []
    text_index = 0
    for kind, text, data in items:
        if kind == "image":
            image = _open_image(data)
            if image is None:
                continue
            fitted = _cover_banner(image, CARD_CONTENT_WIDTH, CARD_IMAGE_HEIGHT)
            if fitted is None:
                continue
            blocks.append(CardImage(_rounded(fitted, CARD_IMAGE_RADIUS), fitted.size[1]))
            continue
        raw = str(text or "").strip("\n")
        if not raw:
            continue
        for line in raw.split("\n"):
            stripped = line.rstrip()
            if not stripped.strip():
                blocks.append(CardLine("", CARD_BODY_SIZE, False, 8))
                continue
            if _is_rule(stripped):
                blocks.append(CardLine(stripped, CARD_BODY_SIZE, False, CARD_RULE_GAP))
                continue
            head = _is_head(stripped, text_index)
            activity = (not head) and stripped[:1] in marker_colors
            text_index += 1
            size = CARD_HEAD_SIZE if head else CARD_BODY_SIZE
            if not head and stripped.startswith(("｜", "|", "▎")):
                size = CARD_SECTION_SIZE
            if activity:
                size = CARD_ACTIVITY_SIZE
                blocks.append(CardLine("", 1, False, CARD_ACTIVITY_GAP))
            bold = head or size >= CARD_SECTION_SIZE
            font = _load_font(size, bold)
            if font is None:
                blocks.append(CardLine(stripped, size, bold, 4))
                continue
            for part in _wrap_line(stripped, font, CARD_CONTENT_WIDTH):
                blocks.append(CardLine(part, size, bold, 4))
    return blocks


def _line_height(size: int) -> int:
    return int(size * 1.55)


def _layout_height(blocks: Sequence[object]) -> int:
    total = CARD_PADDING
    for block in blocks:
        if isinstance(block, CardImage):
            total += block.height + 16
        else:
            total += _line_height(block.size) + block.gap_after
    return total + CARD_PADDING


def _draw_text_line(
    draw,
    x: int,
    y: int,
    line: CardLine,
    marker_colors: Mapping[str, tuple[int, int, int]],
) -> None:
    font = _load_font(line.size, line.bold)
    if font is None:
        return
    emoji_font = _load_emoji_font(line.size)
    color = CARD_INK if line.size >= CARD_SECTION_SIZE else CARD_INK_SOFT
    if line.size >= CARD_HEAD_SIZE:
        color = CARD_INK
    line_h = _line_height(line.size)
    cursor = float(x)
    for is_emoji, chunk in _runs(line.text):
        if is_emoji:
            for ch in chunk:
                step = float(_font_size(font)) * 1.02
                side = max(6, int(_font_size(font) * 0.74))
                top = y + (line_h - side) // 2
                rgb = marker_colors.get(ch)
                if rgb is not None:
                    draw.rounded_rectangle(
                        (cursor, top, cursor + side, top + side),
                        radius=max(2, side // 5),
                        fill=rgb,
                    )
                elif emoji_font is not None:
                    try:
                        draw.text(
                            (cursor, y + line_h / 2),
                            ch,
                            font=emoji_font,
                            anchor="lm",
                            embedded_color=True,
                        )
                    except Exception:
                        pass
                cursor += step
            continue
        if not chunk:
            continue
        try:
            draw.text((cursor, y), chunk, font=font, fill=color)
            cursor += float(font.getlength(chunk))
        except Exception:
            cursor += float(_font_size(font)) * 0.55 * len(chunk)


def render_card(
    items: Sequence[_Item],
    *,
    width: int = CARD_WIDTH,
    marker_colors: Mapping[str, tuple[int, int, int]] | None = None,
) -> bytes:
    """把整条消息渲染成一张 PNG。

    ``items`` 是 ``(kind, text, image_bytes)`` 三元组序列，kind 为
    ``"text"`` 或 ``"image"``；与 ``delivery_service`` 的 ``SendItem`` 一致，
    但不直接依赖它，方便单测。
    """
    if Image is None or ImageDraw is None:
        raise RuntimeError("Pillow 不可用，无法渲染卡片")
    colors = dict(MARKER_COLORS if marker_colors is None else marker_colors)
    blocks = _blocks(items, colors)
    if not blocks:
        raise ValueError("没有可渲染的内容")
    height = max(_layout_height(blocks), CARD_PADDING * 2 + 40)
    canvas = Image.new("RGB", (width, height), CARD_BG)
    draw = ImageDraw.Draw(canvas)
    left = CARD_PADDING
    cursor_y = CARD_PADDING
    for block in blocks:
        if isinstance(block, CardImage):
            canvas.paste(block.image, (left, cursor_y))
            cursor_y += block.height + 16
            continue
        if block.text:
            if _is_rule(block.text):
                rule_y = cursor_y + _line_height(block.size) // 2
                draw.rectangle(
                    (left, rule_y, left + CARD_CONTENT_WIDTH, rule_y + CARD_RULE_THICKNESS),
                    fill=CARD_RULE,
                )
            else:
                _draw_text_line(draw, left, cursor_y, block, colors)
        cursor_y += _line_height(block.size) + block.gap_after
    out = BytesIO()
    canvas.save(out, format="PNG", optimize=True)
    return out.getvalue()


def pillow_available() -> bool:
    return Image is not None and ImageDraw is not None

