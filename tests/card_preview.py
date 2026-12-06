"""手工跑一遍卡片渲染，把结果存成图片，用眼睛验收。

pytest 不会收集这个文件（文件名不以 test_ 开头）。用法：

    python tests/card_preview.py [输出目录]

它不联网：封面用 Pillow 现画一张色块图顶上，只验证渲染器本身。
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR.parent))

from astrbot_plugin_game_event_due.services.card_render_service import (  # noqa: E402
    pillow_available,
    render_card,
)


def _fake_cover(width: int = 1280, height: int = 720, color=(88, 132, 196)) -> bytes:
    """现画一张假封面，避免为了看一眼渲染结果还要联网。"""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (width, height), color)
    draw = ImageDraw.Draw(image)
    draw.rectangle(
        [width * 0.1, height * 0.2, width * 0.9, height * 0.8],
        outline=(255, 255, 255),
        width=6,
    )
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=82)
    return buffer.getvalue()


def _reminder_items(cover: bytes) -> list[tuple[str, str, bytes | None]]:
    return [
        ("text", "🎮 崩坏：星穹铁道 · 提醒", None),
        ("text", "▎进行中（🟥1 ｜ 🟧1 ｜ 🟦1）", None),
        (
            "text",
            "🟥 【剩余不足24小时】无音消除（剩余 5小时）\n"
            "开始: 10-22 10:00\n"
            "结束: 11-09 03:59\n"
            "说明: 休闲活动。第二索拉最新出品的旗舰项目，"
            "快来体验手指点点消除声骸棋子的乐趣吧！这是一段故意写得很长的描述，"
            "用来检查中文换行会不会顶出画布边界。",
            None,
        ),
        ("image", "fake://cover", cover),
        ("text", "━━━━━━━━━━━━", None),
        (
            "text",
            "🟧 【剩余不足3天】丰碑留名·愚林（剩余 2天3小时）\n"
            "开始: 10-22 12:00\n"
            "结束: 11-05 04:00\n"
            "标签: 挑战活动",
            None,
        ),
        ("text", "━━━━━━━━━━━━", None),
        (
            "text",
            "🟦 千音雅集更新（剩余 12天）\n"
            "开始: 11-26 22:17\n"
            "结束: 12-09 00:17",
            None,
        ),
    ]


def _urgent_items() -> list[tuple[str, str, bytes | None]]:
    return [
        ("text", "🚨 6 个活动马上就要结束了！", None),
        ("text", "🚨 铁 2｜原 2｜绝 2", None),
        ("text", "最急：「示例」限时挑战（剩 5小时）", None),
        ("text", "（回一句「/我已知晓」就不会再催你了）", None),
    ]


def main() -> int:
    if not pillow_available():
        print("没有 Pillow，画不出来")
        return 1
    out = Path(sys.argv[1] if len(sys.argv) > 1 else PLUGIN_DIR / "preview_out")
    out.mkdir(parents=True, exist_ok=True)
    cover = _fake_cover()
    cases = {
        "reminder": _reminder_items(cover),
        "urgent": _urgent_items(),
    }
    for name, items in cases.items():
        data = render_card(items)
        target = out / f"card_{name}.png"
        target.write_bytes(data)
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            print(f"{name}: {image.width}x{image.height} {len(data)}B -> {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())