"""活动推送消息的构建。

本模块不依赖 astrbot，纯字符串与数据结构处理，便于单独测试与复用。

消息按「片段」构建，而不是直接拼成字符串：``MessagePart`` 要么是一段文本，
要么是一张封面图。这样发送层既可以把图片作为真正的图片组件发出，也可以在
图片发送失败时退化成纯文本（把图片片段渲染成链接），而格式化逻辑只写一份。

本模块**不决定**哪些封面真的作为图片发送——那取决于图片体积，由
``cover_service`` + ``delivery_service`` 按总体积预算决定。这里只负责把
带封面的活动渲染成「文本 + 图片片段」。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..sources.base import Activity, Game, format_datetime, format_remaining
from .reminder_service import ReminderPlan, reason_label

MAX_ACTIVE_IN_OVERVIEW = 15
MAX_UPCOMING_IN_OVERVIEW = 8
MAX_DESCRIPTION_LENGTH = 180

# 封面压缩与体积预算的默认值。它们属于「消息格式设置」，所以定义在这里；
# cover_service 只是复用它们作为构造参数默认值，这样 message_formatter 不必
# 反向依赖 cover_service（后者需要 astrbot 运行时）。
DEFAULT_COVER_MAX_WIDTH = 720
DEFAULT_COVER_MAX_TOTAL_MB = 5

PART_TEXT = "text"
PART_IMAGE = "image"

# 一条消息里同时推送多个活动时，插在相邻活动之间的视觉分隔线
DEFAULT_ACTIVITY_SEPARATOR = "━━━━━━━━━━━━"

# 多个游戏的活动合并进一条消息时，游戏与游戏之间的分隔线
DEFAULT_GAME_SEPARATOR = "==========="
# 私聊提醒转发卡片的默认节点名
DEFAULT_FORWARD_NODE_NAME = "活动提醒"
# 合并转发卡片预览大概放得下的显示宽度（全角按 2 算）；超了 QQ 会截成 "..."
FORWARD_TITLE_BUDGET = 32

# 游戏简称：转发节点名和「终:3|铁:2」这种统计都靠它压长度。
# 左边可以写代号、完整名称或内置别名，匹配规则同 game_aliases。
DEFAULT_GAME_SHORT_NAMES: tuple[tuple[str, str], ...] = (
    ("sr", "铁"),
    ("ys", "原"),
    ("zzz", "绝"),
    ("ww", "潮"),
    ("nte", "环"),
    ("ba-cn", "蔚国"),
    ("ba-global", "蔚际"),
    ("ba-jp", "蔚日"),
    ("endfield", "终"),
    ("arknights", "舟"),
    ("xtlr", "星塔"),
    ("infinitynikki", "暖暖"),
    ("gf2", "少前2"),
    ("pgr", "战双"),
    ("czn", "卡厄斯"),
    ("bd2", "棕尘"),
    ("nikke", "NIKKE"),
    ("hyrz", "火影"),
)

COVER_MODE_OFF = "off"
COVER_MODE_LINK = "link"
COVER_MODE_IMAGE = "image"
COVER_MODES = (COVER_MODE_OFF, COVER_MODE_LINK, COVER_MODE_IMAGE)
DEFAULT_COVER_MODE = COVER_MODE_IMAGE

# 把整条消息（文字 + 全部封面）渲染成一张图。开启后优先于 markdown 排版与
# 合并转发：一张图就是一条消息，不管这轮有几个游戏、多少个活动。
DEFAULT_RENDER_AS_CARD = True

# 「整条消息渲染成一张图」碰上带按钮的消息时，只能二选一：
# markdown —— 不画卡片，改用 markdown 消息，封面以内嵌链接出现，按钮跟着这条消息一起发
# split —— 画卡片（图一条），按钮另发一条（QQ 的图片消息不渲染键盘，实测无按钮）
CARD_BUTTON_MODE_MARKDOWN = "markdown"
CARD_BUTTON_MODE_SPLIT = "split"
CARD_BUTTON_MODES: tuple[str, ...] = (CARD_BUTTON_MODE_MARKDOWN, CARD_BUTTON_MODE_SPLIT)
DEFAULT_CARD_BUTTON_MODE = CARD_BUTTON_MODE_MARKDOWN
# 私聊里用来验证按钮通路的指令；可被配置覆盖，留空即关闭
DEFAULT_BUTTON_TEST_COMMAND = "/按钮测试"
# 私聊里直接预览「一条消息画成一张图」的指令
DEFAULT_CARD_TEST_COMMAND = "/图片测试"

# ---- 消息渲染风格 ----
# 同一个活动块有两种写法：plain 是给 onebot 之类普通消息用的纯文本，markdown
# 是给 QQ 官方机器人用的。官方机器人的适配器默认把纯文本塞进 msg_type=2 的
# markdown 内容里发送，所以带语法的文本会被渲染成排版，而不是原样显示。
STYLE_PLAIN = "plain"
STYLE_MARKDOWN = "markdown"
MESSAGE_STYLES = (STYLE_PLAIN, STYLE_MARKDOWN)

# 什么时候用 markdown：auto=看平台、on=强制、off=始终纯文本
MARKDOWN_MODE_AUTO = "auto"
MARKDOWN_MODE_ON = "on"
MARKDOWN_MODE_OFF = "off"
MARKDOWN_MODES = (MARKDOWN_MODE_AUTO, MARKDOWN_MODE_ON, MARKDOWN_MODE_OFF)
DEFAULT_MARKDOWN_MODE = MARKDOWN_MODE_AUTO

# markdown 里活动之间的水平分割线（普通消息用 activity_separator）
MARKDOWN_ACTIVITY_SEPARATOR = "***"

# 一条 markdown 消息里最多内嵌几张封面图。官方文档没写 markdown 的长度上限，
# 一条消息塞一堆 ![]() 很可能被平台截断或静默丢图，所以默认只嵌第一张，
# 其余的退回普通链接；0 表示一张都不嵌。
DEFAULT_MARKDOWN_COVER_LIMIT = 1
MARKDOWN_COVER_LIMIT_MAX = 20

# markdown 内嵌图片的尺寸标注。QQ 开放平台的语法是 `![alt #宽px #高px](url)`，
# 漏掉尺寸客户端就渲染不出图；`0 0` 表示按原图比例自适应，不写死分辨率。
DEFAULT_MARKDOWN_IMAGE_SIZE = "0 0"

# ---- 剩余时间视觉标记 ----

# 配置里可以直接写 emoji，也可以写颜色名，这里做一层映射
URGENCY_MARKER_COLORS = {
    "红": "🟥",
    "red": "🟥",
    "橙": "🟧",
    "orange": "🟧",
    "黄": "🟨",
    "yellow": "🟨",
    "绿": "🟩",
    "green": "🟩",
    "蓝": "🟦",
    "blue": "🟦",
    "紫": "🟪",
    "purple": "🟪",
    "黑": "⬛",
    "black": "⬛",
    "白": "⬜",
    "white": "⬜",
}

DEFAULT_URGENCY_RULES = "1:🟥,3:🟧,7:🟩,*:🟦"


@dataclass(frozen=True, slots=True)
class UrgencyLevel:
    """一个剩余时间档位对应的视觉标记。

    ``max_days`` 是该档位的上界（天）；``0`` 表示兜底档，命中所有更宽松的剩余时间。
    """

    marker: str
    max_days: float = 0.0

    @property
    def is_fallback(self) -> bool:
        return self.max_days <= 0


DEFAULT_URGENCY_LEVELS: tuple[UrgencyLevel, ...] = (
    UrgencyLevel("🟥", 1),
    UrgencyLevel("🟧", 3),
    UrgencyLevel("🟩", 7),
    UrgencyLevel("🟦", 0),
)


def parse_urgency_rules(value: object) -> tuple[UrgencyLevel, ...]:
    """把 ``"1:🟥,3:🟧,7:🟩,*:🟦"`` 解析成按紧急度升序的档位表。

    标记可以写成 emoji，也可以写颜色名（``1:红``）；天数写成 ``*`` 或 ``0``
    表示兜底档。无法识别的项会被跳过；整体解析不出内容时回退到
    ``DEFAULT_URGENCY_LEVELS``。
    """
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return DEFAULT_URGENCY_LEVELS
        items: list[object] = [
            item for item in text.replace("，", ",").split(",") if item.strip()
        ]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return DEFAULT_URGENCY_LEVELS

    levels: list[UrgencyLevel] = []
    for item in items:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            days_raw, marker_raw = item[0], item[1]
        elif isinstance(item, str):
            normalized = item.replace("：", ":")
            if ":" not in normalized:
                continue
            days_raw, marker_raw = normalized.split(":", 1)
        else:
            continue

        marker_text = str(marker_raw).strip()
        marker = (
            URGENCY_MARKER_COLORS.get(marker_text)
            or URGENCY_MARKER_COLORS.get(marker_text.casefold())
            or marker_text
        )
        if not marker:
            continue

        days_text = str(days_raw).strip()
        if days_text in ("*", "0", "其他", "其它", "else", "default"):
            days = 0.0
        else:
            try:
                days = float(days_text)
            except (TypeError, ValueError):
                continue
        levels.append(UrgencyLevel(marker, max(days, 0.0)))

    if not levels:
        return DEFAULT_URGENCY_LEVELS
    levels.sort(key=lambda level: (level.is_fallback, level.max_days))
    return tuple(levels)


def urgency_level_for(
    remaining: timedelta | None,
    rules: Sequence[UrgencyLevel],
) -> UrgencyLevel | None:
    """返回剩余时间命中的最紧急档位；已结束或无法计算时返回 ``None``。"""
    if remaining is None or remaining <= timedelta(0):
        return None
    for level in rules:
        if level.is_fallback:
            continue
        if remaining <= timedelta(days=level.max_days):
            return level
    for level in rules:
        if level.is_fallback:
            return level
    return None


def activity_urgency_level(
    activity: Activity,
    now: datetime,
    rules: Sequence[UrgencyLevel],
) -> UrgencyLevel | None:
    """活动当前的剩余时间档位。"""
    return urgency_level_for(activity.remaining(now), rules)


@dataclass(frozen=True, slots=True)
class MessagePart:
    """消息的一个片段：文本或图片。"""

    kind: str
    value: str

    @property
    def is_image(self) -> bool:
        return self.kind == PART_IMAGE


@dataclass(frozen=True, slots=True)
class MessageSettings:
    """推送消息的内容开关。"""

    include_description: bool = False
    cover_mode: str = DEFAULT_COVER_MODE
    # 整条消息渲染成一张图（Pillow 自绘），取代「文字 + 多张封面」
    render_as_card: bool = DEFAULT_RENDER_AS_CARD
    # 带按钮的消息怎么办：见 CARD_BUTTON_MODES
    card_button_mode: str = DEFAULT_CARD_BUTTON_MODE
    include_tags: bool = True
    include_extra_times: bool = True
    single_message_per_game: bool = True
    use_forward_node: bool = False
    cover_compress: bool = True
    cover_max_width: int = DEFAULT_COVER_MAX_WIDTH
    cover_max_total_mb: int = DEFAULT_COVER_MAX_TOTAL_MB
    activity_separator: str = DEFAULT_ACTIVITY_SEPARATOR
    # 是否用 markdown 排版：auto=按平台判断，on=强制，off=始终纯文本
    markdown_mode: str = DEFAULT_MARKDOWN_MODE
    # 剩余时间标记（🟥 / 🟧 / 🟩 / 🟦）
    urgency_marker: bool = True
    urgency_rules: tuple[UrgencyLevel, ...] = DEFAULT_URGENCY_LEVELS
    # 把剩余时间写进活动标题，消息顶部就能看到
    headline_remaining: bool = True
    # 消息标题里附上各档位数量，例如「🟥1 🟧2」
    tier_summary: bool = True
    # 把最紧急的活动排在前面
    sort_by_urgency: bool = True
    # 游戏显示名覆盖：(代号/原名/内置别名 -> 想显示的名字)
    game_aliases: tuple[tuple[str, str], ...] = ()
    # 图片模式下是否仍附「详情：链接」；默认不附，有图就别再贴链接
    image_mode_detail_link: bool = False
    # 转发节点名和游戏统计用简称，全名太长会把消息列表挤爆
    use_short_names: bool = True
    # 游戏简称：(代号/原名/内置别名 -> 简称)
    game_short_names: tuple[tuple[str, str], ...] = DEFAULT_GAME_SHORT_NAMES
    # 私聊提醒转发卡片的节点名；卡片里每行前面的那串字
    forward_node_name: str = DEFAULT_FORWARD_NODE_NAME
    # 一条 markdown 消息里最多内嵌几张封面图（0 = 只给链接）
    markdown_cover_limit: int = DEFAULT_MARKDOWN_COVER_LIMIT

    @property
    def cover_max_total_bytes(self) -> int:
        """单条消息封面总体积预算；``0`` 表示不限制。"""
        try:
            megabytes = int(self.cover_max_total_mb)
        except (TypeError, ValueError):
            return DEFAULT_COVER_MAX_TOTAL_MB * 1024 * 1024
        if megabytes <= 0:
            return 0
        return megabytes * 1024 * 1024


def normalize_markdown_cover_limit(value: object) -> int:
    """把「一条消息嵌几张封面」归一化到 0..MARKDOWN_COVER_LIMIT_MAX。"""
    try:
        limit = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_MARKDOWN_COVER_LIMIT
    return max(0, min(MARKDOWN_COVER_LIMIT_MAX, limit))


def normalize_card_button_mode(value: object) -> str:
    """带按钮时走哪条路；认不出的值退回默认的 markdown 分支。"""

    text = str(value or "").strip().lower()
    if text in CARD_BUTTON_MODES:
        return text
    return DEFAULT_CARD_BUTTON_MODE


def normalize_cover_mode(value: object) -> str:
    """把配置值规范化为封面模式，并兼容旧版布尔开关。"""
    if isinstance(value, bool):
        return COVER_MODE_IMAGE if value else COVER_MODE_OFF
    text = str(value or "").strip().lower()
    legacy = {
        "true": COVER_MODE_IMAGE,
        "false": COVER_MODE_OFF,
        "on": COVER_MODE_IMAGE,
        "图片": COVER_MODE_IMAGE,
        "链接": COVER_MODE_LINK,
        "关闭": COVER_MODE_OFF,
    }
    text = legacy.get(text, text)
    return text if text in COVER_MODES else DEFAULT_COVER_MODE


def normalize_markdown_mode(value: object) -> str:
    """把配置值规范化为 markdown 模式，并兼容布尔写法。

    ``True`` / ``on`` 视为强制开启，``False`` / ``off`` 视为关闭；其余一律按
    自动处理（交给发送层按平台判断）。无法识别的值回退到自动。
    """
    if isinstance(value, bool):
        return MARKDOWN_MODE_ON if value else MARKDOWN_MODE_OFF
    text = str(value or "").strip().lower()
    legacy = {
        "true": MARKDOWN_MODE_ON,
        "false": MARKDOWN_MODE_OFF,
        "enable": MARKDOWN_MODE_ON,
        "enabled": MARKDOWN_MODE_ON,
        "disable": MARKDOWN_MODE_OFF,
        "disabled": MARKDOWN_MODE_OFF,
        "开启": MARKDOWN_MODE_ON,
        "关闭": MARKDOWN_MODE_OFF,
        "自动": MARKDOWN_MODE_AUTO,
    }
    text = legacy.get(text, text)
    return text if text in MARKDOWN_MODES else DEFAULT_MARKDOWN_MODE


def match_test_command(text: str, command: str) -> bool:
    """比对一条消息是不是某个可配置指令。

    忽略开头斜杠、首尾空白与英文字母大小写，这样把指令改成 ``按钮测试``
    还是 ``/按钮测试`` 都能命中。留空视为没有配置。
    """

    def normalize(value: object) -> str:
        return str(value or "").strip().lstrip("/").strip().lower()

    expected = normalize(command)
    return bool(expected) and normalize(text) == expected

def normalize_game_aliases(value: object) -> tuple[tuple[str, str], ...]:
    """解析「代号=显示名」的游戏别名，例如 sr=星铁 / arknights:舟游。

    左边可以写游戏代号、完整名称或内置别名，右边是想显示的名字。
    换行、逗号、分号都能分隔；解析不出来的项直接跳过。
    """
    if isinstance(value, (list, tuple)):
        items = [str(item) for item in value]
    else:
        text = str(value or "")
        normalized = (
            text.replace("\r", "\n")
            .replace("，", ",")
            .replace("；", ",")
            .replace(";", ",")
        )
        items = []
        for line in normalized.split("\n"):
            items.extend(line.split(","))

    pairs: list[tuple[str, str]] = []
    for item in items:
        raw = str(item).strip()
        if not raw:
            continue
        key = ""
        name = ""
        for separator in ("=", "：", ":", "＝"):
            if separator in raw:
                key, _, name = raw.partition(separator)
                break
        key = key.strip().casefold()
        name = name.strip()
        if not key or not name:
            continue
        if all(key != existing for existing, _ in pairs):
            pairs.append((key, name))
    return tuple(pairs)


def display_game_name(game: Game, settings: MessageSettings) -> str:
    """游戏在消息里的显示名：配置了别名就用别名，否则用原名。

    匹配不区分大小写，代号、完整名、内置别名（崩铁 / 星铁 / 舟 等）都能命中。
    """
    if not settings.game_aliases:
        return game.name
    candidates = {game.game_id.casefold(), game.name.casefold()}
    candidates.update(str(alias).casefold() for alias in game.aliases)
    for key, alias in settings.game_aliases:
        if key in candidates:
            return alias
    return game.name


def normalize_game_short_names(value: object) -> tuple[tuple[str, str], ...]:
    """解析「代号=简称」的游戏简称，用法与 normalize_game_aliases 一致。"""
    return normalize_game_aliases(value)


def short_game_name(game: Game, settings: MessageSettings) -> str:
    """游戏在转发节点名、统计行里的简称。

    关闭 use_short_names 时退回显示名；没配简称的游戏也用显示名。
    """
    if not settings.use_short_names or not settings.game_short_names:
        return display_game_name(game, settings)
    candidates = {game.game_id.casefold(), game.name.casefold()}
    candidates.update(str(alias).casefold() for alias in game.aliases)
    for key, short in settings.game_short_names:
        if key in candidates:
            return short
    return display_game_name(game, settings)


def truncate(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return f"{text[: max(0, limit - 1)]}…"


def format_moment(moment: datetime, now: datetime) -> str:
    """格式化时间；跨年时补上年份，避免出现「开始 07-17 / 结束 03-10」的歧义。"""
    return format_datetime(moment, with_year=moment.year != now.year)


def _remaining_suffix(activity: Activity, now: datetime) -> str:
    remaining = activity.remaining(now)
    if remaining is None or remaining <= timedelta(0):
        return ""
    return f"（剩余 {format_remaining(remaining)}）"


def _md_url(url: str) -> str:
    """markdown 链接里的 URL：空格和括号会截断语法，先转义掉。"""
    return (
        str(url or "")
        .strip()
        .replace(" ", "%20")
        .replace("(", "%28")
        .replace(")", "%29")
    )


class MarkdownCoverBudget:
    """一条 markdown 消息的封面内嵌配额。

    官方文档没写 markdown 的长度上限，一条消息里堆六七张 `![]()` 很可能被
    平台截断或者干脆丢图；这里按 `settings.markdown_cover_limit` 发配额，
    配额用完的封面退回普通链接（信息还在，只是不内嵌）。
    """

    __slots__ = ("remaining",)

    def __init__(self, limit: int = DEFAULT_MARKDOWN_COVER_LIMIT) -> None:
        self.remaining = normalize_markdown_cover_limit(limit)

    def allow(self, cover: str) -> bool:
        """这个活动能不能内嵌封面；没有封面的活动不占配额。"""
        if not str(cover or "").strip():
            return True
        if self.remaining <= 0:
            return False
        self.remaining -= 1
        return True


def markdown_link(label: str, url: str) -> str:
    """生成 markdown 链接；标签里的方括号换成全角，免得提前闭合。"""
    safe_label = str(label or "").replace("[", "［").replace("]", "］")
    return f"[{safe_label}]({_md_url(url)})"


def markdown_image(alt: str, url: str, size: str = DEFAULT_MARKDOWN_IMAGE_SIZE) -> str:
    """生成 markdown 内嵌图片。

    只有公网 http(s) 地址才真的嵌图（QQ 官方机器人会自己下载转存，取不到就
    静默丢图）；本地路径或相对地址没有下载入口，退回成普通链接。

    图片必须带尺寸标注：QQ 开放平台的语法是 ``![alt #宽px #高px](url)``，
    不给尺寸时客户端拿不到宽高，整张图不渲染（表现为「封面没出现」）。
    默认 ``0 0`` 表示按原图比例自适应，不受具体分辨率影响。
    """
    target = str(url or "").strip()
    if not target.lower().startswith(("http://", "https://")):
        return markdown_link(alt, url)
    safe_alt = str(alt or "").replace("[", "［").replace("]", "］")
    dims = " ".join(f"#{token}" for token in str(size or "").split())
    if dims:
        safe_alt = f"{safe_alt} {dims}"
    return f"![{safe_alt}]({_md_url(target)})"


def join_markdown_lines(lines: Sequence[str]) -> str:
    """把行拼成 markdown 文本。

    行尾补两个空格：markdown 里这才是硬换行，否则渲染器会把整段并成一句。
    """
    return "  \n".join(line for line in lines if line)


def build_activity_block(
    activity: Activity,
    reasons: Sequence[str],
    now: datetime,
    settings: MessageSettings,
    *,
    include_remaining: bool = True,
    style: str = STYLE_PLAIN,
    embed_cover: bool | None = None,
) -> list[MessagePart]:
    """构建单个活动的消息片段。

    封面按 ``settings.cover_mode`` 处理：``link`` 时写成文本行，``image`` 时作为
    独立的图片片段返回，``off`` 时完全不附带。

    ``style`` 为 ``markdown`` 时改用 markdown 排版：标题加粗、详情写成链接，
    封面按 ``settings.cover_mode`` 处理（``image`` 用 ``![]()`` 内嵌公网图、
    ``link`` 只给链接），不产出图片片段 —— 官方机器人带图组件会被拆成多条。

    ``embed_cover`` 为假时，markdown 模式下封面退回普通链接：一条消息里
    内嵌图太多可能被平台截断，配额由调用方的 ``MarkdownCoverBudget`` 控制；
    不传（None）时只看 ``settings.markdown_cover_limit`` 有没有余量。
    """
    markdown = style == STYLE_MARKDOWN
    marker = ""
    if settings.urgency_marker:
        level = activity_urgency_level(activity, now, settings.urgency_rules)
        if level is not None:
            marker = f"{level.marker} "

    labels = " · ".join(reason_label(reason) for reason in reasons)
    prefix = f"【{labels}】" if labels else ""
    headline_suffix = ""
    if settings.headline_remaining and include_remaining:
        headline_suffix = _remaining_suffix(activity, now)
    headline = f"{marker}{prefix}{activity.name}{headline_suffix}"
    if markdown and headline:
        headline = f"**{headline}**"

    lines = [headline]
    if activity.start_time is not None:
        lines.append(f"开始：{format_moment(activity.start_time, now)}")
    if activity.end_time is not None:
        suffix = ""
        if include_remaining and not settings.headline_remaining:
            suffix = _remaining_suffix(activity, now)
        lines.append(f"结束：{format_moment(activity.end_time, now)}{suffix}")

    if settings.include_extra_times:
        for label, moment in activity.extra_times:
            lines.append(f"{label}：{format_moment(moment, now)}")

    if settings.include_tags and activity.tags:
        lines.append(f"标签：{'、'.join(activity.tags)}")

    if settings.include_description and activity.description:
        lines.append(f"说明：{truncate(activity.description, MAX_DESCRIPTION_LENGTH)}")

    cover = str(activity.cover or "").strip()
    if embed_cover is None:
        embed_cover = settings.markdown_cover_limit > 0
    if cover and settings.cover_mode != COVER_MODE_OFF:
        if markdown:
            # 图片组件会被拆条，markdown 里改用语法内嵌公网封面（取不到就丢图）
            if settings.cover_mode == COVER_MODE_LINK or not embed_cover:
                lines.append(markdown_link("封面图", cover))
            else:
                lines.append(markdown_image("封面图", cover))
        elif settings.cover_mode == COVER_MODE_LINK:
            lines.append(f"封面：{cover}")
    if activity.url:
        if markdown:
            lines.append(markdown_link("详情", activity.url))
        else:
            hide_detail_link = (
                cover
                and settings.cover_mode == COVER_MODE_IMAGE
                and not settings.image_mode_detail_link
            )
            if not hide_detail_link:
                lines.append(f"详情：{activity.url}")

    if markdown:
        return [MessagePart(PART_TEXT, join_markdown_lines(lines))]

    parts = [MessagePart(PART_TEXT, "\n".join(lines))]
    if cover and settings.cover_mode == COVER_MODE_IMAGE:
        parts.append(MessagePart(PART_IMAGE, cover))
    return parts


def _assemble(
    header: str,
    segments: Sequence[str | Sequence[MessagePart]],
    separator: str = "",
) -> list[MessagePart]:
    """把头部、文本行与活动块按顺序合并为一条消息。

    ``segments`` 里每个元素要么是一行独立文本（分段标题、来源说明），要么是一个
    活动块（文本 + 可选封面图）。所有片段之间统一用一个空行分隔。

    ``separator`` 非空时会插在**相邻活动块之间**。紧跟分段标题的那个活动块不加分隔线，
    否则标题会和它自己的第一批活动被割开。

    这里会为每个带封面的活动保留一个图片片段；具体哪些封面真的发得出去，由发送层
    按体积预算决定（见 ``cover_service.select_within_budget``）。相邻的文本片段会
    合并成一段，避免产生大量零碎的消息组件。
    """
    parts: list[MessagePart] = []
    buffer = header
    blocks_seen = 0
    after_heading = False

    for segment in segments:
        if isinstance(segment, str):
            buffer += f"\n\n{segment}" if buffer else segment
            after_heading = True
            continue

        prefix = "\n\n" if buffer else ""
        if blocks_seen and separator and not after_heading:
            prefix = f"\n\n{separator}\n\n"
        blocks_seen += 1
        after_heading = False

        for part in segment:
            if part.is_image:
                if buffer:
                    parts.append(MessagePart(PART_TEXT, buffer))
                    buffer = ""
                parts.append(part)
            else:
                buffer += f"{prefix}{part.value}"
                prefix = "\n\n"

    if buffer:
        parts.append(MessagePart(PART_TEXT, buffer))
    return parts


def parts_to_text(parts: Sequence[MessagePart]) -> str:
    """把片段渲染为纯文本，图片片段渲染为封面链接。

    文本片段本身可能以空行开头（图片之后的续接文本），此时不再额外补分隔符，
    否则会出现多出一个空行。
    """
    text = ""
    for part in parts:
        chunk = f"封面：{part.value}" if part.is_image else part.value
        if not chunk:
            continue
        if text and not chunk.startswith("\n"):
            text += "\n"
        text += chunk
    return text


def sort_plans_by_urgency(
    plans: Sequence[ReminderPlan],
    now: datetime,
) -> list[ReminderPlan]:
    """按剩余时间升序排列，让最紧急的活动排在最前面。"""

    def sort_key(plan: ReminderPlan) -> tuple[int, float]:
        # 只按剩余时间排序：稳定排序保证同一档位内维持原有顺序
        remaining = plan.activity.remaining(now)
        if remaining is None:
            return (1, 0.0)
        return (0, remaining.total_seconds())

    return sorted(plans, key=sort_key)


def summarize_markers(
    activities: Sequence[Activity],
    now: datetime,
    settings: MessageSettings,
) -> str:
    """统计各剩余时间档位的活动数量，例如 ``🟥1 🟧2``。"""
    if not (settings.urgency_marker and settings.tier_summary):
        return ""

    counts: dict[str, int] = {}
    order: list[str] = []
    for activity in activities:
        level = activity_urgency_level(activity, now, settings.urgency_rules)
        if level is None:
            continue
        if level.marker not in counts:
            counts[level.marker] = 0
            order.append(level.marker)
        counts[level.marker] += 1

    if not order:
        return ""
    return " | ".join(f"{marker}{counts[marker]}" for marker in order)


def build_reminder_parts(
    game: Game,
    plans: Sequence[ReminderPlan],
    now: datetime,
    settings: MessageSettings,
    *,
    style: str = STYLE_PLAIN,
) -> list[MessagePart]:
    """把一个游戏本轮的全部提醒合并为一条消息。

    开启 ``sort_by_urgency`` 时最紧急的活动排在最前，标题里附上各档位数量，
    这样一眼就能看出这波提醒里有没有火烧眉毛的。``style`` 为 markdown 时
    标题升级成二级标题、活动之间改用水平分割线。
    """
    ordered = (
        sort_plans_by_urgency(plans, now)
        if settings.sort_by_urgency
        else list(plans)
    )
    # 一条消息里封面内嵌数量有上限（见 MarkdownCoverBudget），按排好的顺序发配额，
    # 最紧急的那几个先拿到图。
    budget = MarkdownCoverBudget(settings.markdown_cover_limit)
    blocks = [
        build_activity_block(
            plan.activity,
            plan.reasons,
            now,
            settings,
            style=style,
            embed_cover=budget.allow(plan.activity.cover),
        )
        for plan in ordered
    ]
    markdown = style == STYLE_MARKDOWN
    name = display_game_name(game, settings)
    header = f"## 🎮 {name} · 活动提醒" if markdown else f"🎮 {name} · 活动提醒"
    summary = summarize_markers([plan.activity for plan in ordered], now, settings)
    if summary:
        header = f"{header}  {summary}"
    separator = (
        MARKDOWN_ACTIVITY_SEPARATOR if markdown else settings.activity_separator
    )
    return _assemble(header, blocks, separator)


def build_single_reminder_parts(
    game: Game,
    plan: ReminderPlan,
    now: datetime,
    settings: MessageSettings,
    *,
    style: str = STYLE_PLAIN,
) -> list[MessagePart]:
    """只包含一个活动的提醒消息。"""
    markdown = style == STYLE_MARKDOWN
    name = display_game_name(game, settings)
    header = f"## 🎮 {name} · 活动提醒" if markdown else f"🎮 {name} · 活动提醒"
    budget = MarkdownCoverBudget(settings.markdown_cover_limit)
    return _assemble(
        header,
        [
            build_activity_block(
                plan.activity,
                plan.reasons,
                now,
                settings,
                style=style,
                embed_cover=budget.allow(plan.activity.cover),
            )
        ],
        MARKDOWN_ACTIVITY_SEPARATOR if markdown else settings.activity_separator,
    )


def display_width(text: str) -> int:
    """估算字符串在消息列表里的显示宽度：全角 2、半角 1。"""
    width = 0
    for char in text:
        code = ord(char)
        wide = (
            0x1100 <= code <= 0x115F
            or 0x2E80 <= code <= 0xA4CF
            or 0xAC00 <= code <= 0xD7A3
            or 0xF900 <= code <= 0xFAFF
            or 0xFE30 <= code <= 0xFE6F
            or 0xFF00 <= code <= 0xFF60
            or 0xFFE0 <= code <= 0xFFE6
            or 0x1F000 <= code <= 0x1FAFF
            or 0x2600 <= code <= 0x27BF
        )
        width += 2 if wide else 1
    return width


def fit_forward_title(
    candidates: Sequence[str],
    budget: int = FORWARD_TITLE_BUDGET,
) -> str:
    """从长到短挑第一个放得下的标题，保证卡片预览里不出现 "..."。"""
    chosen = candidates[-1] if candidates else ""
    for candidate in candidates:
        if display_width(candidate) <= budget:
            return candidate
    return chosen


def section_heading(
    label: str,
    items: Sequence[Activity],
    now: datetime,
    settings: MessageSettings,
    *,
    style: str = STYLE_PLAIN,
) -> str:
    """分段标题：能统计档位时写成「▎进行中（🟦5 | 🟩1）」。"""
    markers = summarize_markers(items, now, settings)
    text = f"▎{label}（{markers or len(items)}）"
    if style == STYLE_MARKDOWN:
        return f"### {text}"
    return text


def overview_title_candidates(
    game: Game,
    active: Sequence[Activity],
    upcoming: Sequence[Activity],
    now: datetime,
    settings: MessageSettings,
) -> list[str]:
    """转发标题的候选形态（由长到短），保证四档色块都露得出来。"""
    name = display_game_name(game, settings)
    short = short_game_name(game, settings)
    items = list(active) or list(upcoming)
    label = "进行中" if active else "即将开始"
    if not items:
        return [
            f"🎮 {name} · 当前活动",
            f"{short} · 当前活动",
            short,
        ]
    markers = summarize_markers(items, now, settings)
    compact = markers.replace(" | ", " ")
    tail = compact or str(len(items))
    return [
        f"🎮 {name} · 当前活动 ▎{label}（{markers or len(items)}）",
        f"🎮 {name} · 当前活动 {tail}",
        f"{short} · 当前活动 {tail}",
        f"{short} {tail}",
    ]


def build_overview_title(
    game: Game,
    activities: Sequence[Activity],
    now: datetime,
    settings: MessageSettings,
) -> str:
    """转发标题：按卡片宽度自动选最长还能放下的那种写法。"""
    active = [item for item in activities if item.is_active(now)]
    upcoming = [item for item in activities if item.is_upcoming(now)]
    return fit_forward_title(
        overview_title_candidates(game, active, upcoming, now, settings)
    )


def build_overview_parts(
    game: Game,
    activities: Sequence[Activity],
    now: datetime,
    settings: MessageSettings,
    *,
    source_name: str = "",
    style: str = STYLE_PLAIN,
) -> list[MessagePart]:
    """构建「当前活动一览」，用于订阅确认与手动查询。"""
    active = sorted(
        (item for item in activities if item.is_active(now)),
        key=lambda item: item.end_time or item.sort_key()[0],
    )
    upcoming = sorted(
        (item for item in activities if item.is_upcoming(now)),
        key=lambda item: item.start_time or item.sort_key()[0],
    )

    segments: list[str | list[MessagePart]] = []
    # 整条一览是一条消息，封面内嵌也要共用同一份额度
    budget = MarkdownCoverBudget(settings.markdown_cover_limit)

    if not active and not upcoming:
        segments.append("当前没有进行中或即将开始的活动。")
    else:
        if active:
            segments.append(
                section_heading("进行中", active, now, settings, style=style)
            )
            for item in active[:MAX_ACTIVE_IN_OVERVIEW]:
                segments.append(
                    build_activity_block(
                        item,
                        (),
                        now,
                        settings,
                        style=style,
                        embed_cover=budget.allow(item.cover),
                    )
                )
            if len(active) > MAX_ACTIVE_IN_OVERVIEW:
                segments.append(
                    f"……另有 {len(active) - MAX_ACTIVE_IN_OVERVIEW} 个进行中的活动"
                )

        if upcoming:
            segments.append(
                section_heading("即将开始", upcoming, now, settings, style=style)
            )
            for item in upcoming[:MAX_UPCOMING_IN_OVERVIEW]:
                segments.append(
                    build_activity_block(
                        item,
                        (),
                        now,
                        settings,
                        include_remaining=False,
                        style=style,
                        embed_cover=budget.allow(item.cover),
                    )
                )
            if len(upcoming) > MAX_UPCOMING_IN_OVERVIEW:
                segments.append(
                    f"……另有 {len(upcoming) - MAX_UPCOMING_IN_OVERVIEW} 个即将开始的活动"
                )

    if source_name:
        segments.append(f"（数据来源：{source_name}）")

    markdown = style == STYLE_MARKDOWN
    header = (
        f"## 🎮 {display_game_name(game, settings)} · 当前活动"
        if markdown
        else f"🎮 {display_game_name(game, settings)} · 当前活动"
    )
    separator = (
        MARKDOWN_ACTIVITY_SEPARATOR if markdown else settings.activity_separator
    )
    return _assemble(header, segments, separator)


def build_overview_blocks(
    game: Game,
    activities: Sequence[Activity],
    now: datetime,
    settings: MessageSettings,
    *,
    source_name: str = "",
    style: str = STYLE_PLAIN,
) -> tuple[str, list[list[MessagePart]]]:
    """构建「当前活动一览」的标题与逐活动片段。

    合并转发时标题单独占一个节点、每个活动再各占一个节点，点开就是一串活动；
    标题里带上进行中/即将开始的数量，不点开也能知道有几条。
    """
    active = sorted(
        (item for item in activities if item.is_active(now)),
        key=lambda item: item.end_time or item.sort_key()[0],
    )
    upcoming = sorted(
        (item for item in activities if item.is_upcoming(now)),
        key=lambda item: item.start_time or item.sort_key()[0],
    )

    header = fit_forward_title(
        overview_title_candidates(game, active, upcoming, now, settings)
    )

    blocks: list[list[MessagePart]] = []
    for item in active[:MAX_ACTIVE_IN_OVERVIEW]:
        blocks.append(build_activity_block(item, (), now, settings, style=style))
    if len(active) > MAX_ACTIVE_IN_OVERVIEW:
        blocks.append(
            [
                MessagePart(
                    PART_TEXT,
                    f"……另有 {len(active) - MAX_ACTIVE_IN_OVERVIEW} 个进行中的活动",
                )
            ]
        )
    for item in upcoming[:MAX_UPCOMING_IN_OVERVIEW]:
        blocks.append(
            build_activity_block(
                item, (), now, settings, include_remaining=False, style=style
            )
        )
    if len(upcoming) > MAX_UPCOMING_IN_OVERVIEW:
        blocks.append(
            [
                MessagePart(
                    PART_TEXT,
                    f"……另有 {len(upcoming) - MAX_UPCOMING_IN_OVERVIEW} 个即将开始的活动",
                )
            ]
        )
    if not blocks:
        blocks.append([MessagePart(PART_TEXT, "当前没有进行中或即将开始的活动。")])
    if source_name:
        blocks.append([MessagePart(PART_TEXT, f"（数据来源：{source_name}）")])
    return header, blocks


# ---- 纯文本便捷封装（WebUI 预览、测试与降级输出使用） ----


def build_reminder_message(
    game: Game,
    plans: Sequence[ReminderPlan],
    now: datetime,
    settings: MessageSettings,
    *,
    style: str = STYLE_PLAIN,
) -> str:
    return parts_to_text(
        build_reminder_parts(game, plans, now, settings, style=style)
    )


def build_single_reminder_message(
    game: Game,
    plan: ReminderPlan,
    now: datetime,
    settings: MessageSettings,
    *,
    style: str = STYLE_PLAIN,
) -> str:
    return parts_to_text(
        build_single_reminder_parts(game, plan, now, settings, style=style)
    )


def build_overview_message(
    game: Game,
    activities: Sequence[Activity],
    now: datetime,
    settings: MessageSettings,
    *,
    source_name: str = "",
    style: str = STYLE_PLAIN,
) -> str:
    return parts_to_text(
        build_overview_parts(
            game, activities, now, settings, source_name=source_name, style=style
        )
    )


@dataclass(frozen=True, slots=True)
class UrgentGroup:
    """紧急提醒里同一个游戏的一组活动。"""

    game_id: str
    name: str
    short: str
    activities: tuple[Activity, ...]


def _remaining_key(activity: Activity, now: datetime) -> tuple:
    remaining = activity.remaining(now)
    return (remaining is None, remaining or timedelta(0))


def build_urgent_dm_groups(
    activities: Sequence[Activity],
    now: datetime,
    settings: MessageSettings,
    *,
    games: Mapping[str, Game] | None = None,
) -> list[UrgentGroup]:
    """按游戏分组：组内最急的排前面，组间也按最急的排。"""
    lookup = games or {}
    buckets: dict[str, list[Activity]] = {}
    for activity in activities:
        buckets.setdefault(activity.game_id, []).append(activity)

    groups: list[UrgentGroup] = []
    for game_id, items in buckets.items():
        game = lookup.get(game_id)
        name = display_game_name(game, settings) if game else game_id
        short = short_game_name(game, settings) if game else game_id
        ordered = list(items)
        if settings.sort_by_urgency:
            ordered.sort(key=lambda item: _remaining_key(item, now))
        groups.append(UrgentGroup(game_id, name, short, tuple(ordered)))

    if settings.sort_by_urgency and len(groups) > 1:
        groups.sort(key=lambda group: _remaining_key(group.activities[0], now))
    return groups


def build_urgent_dm_headline(groups: Sequence[UrgentGroup]) -> str:
    """第一行：一共有几个活动要结束了。"""
    total = sum(len(group.activities) for group in groups)
    if total > 1:
        return f"🚨 {total} 个活动马上就要结束了！"
    return "🚨 活动马上就要结束了！"


def build_urgent_dm_summary(groups: Sequence[UrgentGroup]) -> str:
    """第二行：各游戏分布（简称:数量）；单个游戏也保留，方便确认催的是谁。"""
    if not groups:
        return ""
    return " | ".join(
        f"{group.short}:{len(group.activities)}" for group in groups
    )


def build_urgent_dm_title(
    groups: Sequence[UrgentGroup],
    settings: MessageSettings,
) -> str:
    """两行标题：总条数 + 各游戏分布（简称:数量）。"""
    first = build_urgent_dm_headline(groups)
    summary = build_urgent_dm_summary(groups)
    return f"{first}\n🚨 {summary}" if summary else first


def build_urgent_dm_body_parts(
    groups: Sequence[UrgentGroup],
    now: datetime,
    settings: MessageSettings,
    *,
    headline: str = "",
    ack_hint: str = "",
    style: str = STYLE_PLAIN,
) -> list[MessagePart]:
    """构建紧急私聊提醒的正文（按游戏分组的详情）。

    ``headline`` 是正文最上面那一行（通常是各游戏分布），为空时不占位。
    分组之间用 ``===========`` 隔开，组内活动之间用普通分隔线。markdown 模式
    下这两级分隔线都换成 ``***``，分组标题升级成三级标题。
    """
    markdown = style == STYLE_MARKDOWN
    game_separator = (
        MARKDOWN_ACTIVITY_SEPARATOR if markdown else DEFAULT_GAME_SEPARATOR
    )
    segments: list[str | list[MessagePart]] = []
    # 整条紧急提醒是一条消息，所有分组共用同一份封面上限
    budget = MarkdownCoverBudget(settings.markdown_cover_limit)
    for index, group in enumerate(groups):
        if index:
            segments.append(game_separator)
        group_title = f"🎮 {group.name}（{len(group.activities)} 个）"
        if markdown:
            group_title = f"### {group_title}"
        segments.append(group_title)
        segments.extend(
            build_activity_block(
                activity,
                (),
                now,
                settings,
                style=style,
                embed_cover=budget.allow(activity.cover),
            )
            for activity in group.activities
        )
    if ack_hint:
        segments.append(ack_hint)
    if markdown and headline:
        first, _, rest = headline.partition("\n")
        headline = f"## {first}"
        if rest:
            headline = f"{headline}  \n{rest.replace(chr(10), chr(32) * 2 + chr(10))}"
    separator = (
        MARKDOWN_ACTIVITY_SEPARATOR if markdown else settings.activity_separator
    )
    return _assemble(headline, segments, separator)


def build_urgent_dm_parts(
    activities: Sequence[Activity],
    now: datetime,
    settings: MessageSettings,
    *,
    ack_hint: str = "",
    games: Mapping[str, Game] | None = None,
    style: str = STYLE_PLAIN,
) -> list[MessagePart]:
    """构建紧急私聊提醒的消息片段（一条普通消息）。

    顶部两行（总条数 + 各游戏分布），之后按游戏分组，组间用分隔线隔开，
    结尾附一句「怎么停止提醒」的说明。
    """
    groups = build_urgent_dm_groups(activities, now, settings, games=games)
    if not groups:
        return []
    return build_urgent_dm_body_parts(
        groups,
        now,
        settings,
        headline=build_urgent_dm_title(groups, settings),
        ack_hint=ack_hint,
        style=style,
    )


def most_urgent_activity(
    activities: Sequence[Activity],
    now: datetime,
) -> Activity | None:
    """剩余时间最短的那条活动（用来在摘要里给一个「最急」的抓手）。"""
    if not activities:
        return None
    return min(activities, key=lambda item: _remaining_key(item, now))


def build_urgent_dm_summary_parts(
    activities: Sequence[Activity],
    now: datetime,
    settings: MessageSettings,
    *,
    games: Mapping[str, Game] | None = None,
    ack_hint: str = "",
    style: str = STYLE_PLAIN,
) -> list[MessagePart]:
    """构建「摘要 + 按钮」模式的正文。

    同时结束的活动一多，详情一股脑塞进一条消息就会被忽略，而且 QQ 官方机器人
    没有合并转发可用。这种模式只发三行：总条数、各游戏分布、最急的那条还剩多久，
    详细内容交给底下的按钮按需展开。
    """
    groups = build_urgent_dm_groups(activities, now, settings, games=games)
    if not groups:
        return []
    lines = [build_urgent_dm_headline(groups)]
    summary = build_urgent_dm_summary(groups)
    if summary:
        lines.append(f"🚨 {summary}")
    urgent = most_urgent_activity(activities, now)
    if urgent is not None:
        remaining = format_remaining(urgent.remaining(now))
        if remaining:
            lines.append(f"最急：{urgent.name}（剩 {remaining}）")
    if ack_hint:
        lines.append(ack_hint)
    text = "\n".join(lines)
    if style == STYLE_MARKDOWN:
        first, _, rest = text.partition("\n")
        text = f"## {first}" + (f"  \n{rest}" if rest else "")
    return [MessagePart(PART_TEXT, text)]


def build_urgent_dm_message(
    activities: Sequence[Activity],
    now: datetime,
    settings: MessageSettings,
    *,
    ack_hint: str = "",
    games: Mapping[str, Game] | None = None,
    style: str = STYLE_PLAIN,
) -> str:
    return parts_to_text(
        build_urgent_dm_parts(
            activities,
            now,
            settings,
            ack_hint=ack_hint,
            games=games,
            style=style,
        )
    )
