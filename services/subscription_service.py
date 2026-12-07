"""订阅与提醒状态的持久化服务。

两类数据分别存放在独立的 KV 项里：

* ``game_event_due_subscriptions_v1``：按会话（UMO）保存订阅的游戏、过滤
  关键词、提醒档位与开关。
* ``game_event_due_notify_state_v1``：按会话保存「某个活动已经推送过哪些
  提醒」，用于避免重复推送。

状态项会随活动结束被裁剪，不会无限增长。
"""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

from ..sources.base import Activity, GAME_TIMEZONE, parse_datetime
from .message_formatter import COVER_MODES, MessageSettings
from .reminder_service import (
    NEW_ACTIVITY_ON_START,
    ActivityNotifyState,
    ReminderPolicy,
    current_tier,
    normalize_keywords,
    normalize_thresholds,
)
from .monthly_card_service import MonthlyCard
from .urgent_dm_service import (
    TARGET_SETTING_KEYS,
    UrgentTargetState,
    clamp_setting,
    mark_acked,
)

SUBSCRIPTIONS_KEY = "game_event_due_subscriptions_v1"
NOTIFY_STATE_KEY = "game_event_due_notify_state_v1"
URGENT_DM_KEY = "game_event_due_urgent_dm_v1"
BIND_CODE_KEY = "game_event_due_bind_code_v1"
# 配置里的私聊目标只在启动时补进管理列表一次，之后以管理页为准
URGENT_SEED_KEY = "game_event_due_urgent_seed_v1"
MONTHLY_CARD_KEY = "game_event_due_monthly_card_v1"

BIND_CODE_TTL_MINUTES = 15
MAX_BIND_CODES = 50

MAX_GAMES_PER_SESSION = 32
MAX_KEYWORDS = 50
MAX_KEYWORD_LENGTH = 40

GetKV = Callable[[str, Any], Awaitable[Any]]
PutKV = Callable[[str, Any], Awaitable[None]]


def _clean_keywords(value: Any) -> list[str]:
    keywords = [
        keyword[:MAX_KEYWORD_LENGTH]
        for keyword in normalize_keywords(value)
        if keyword
    ]
    return keywords[:MAX_KEYWORDS]


def _session_thresholds(value: Any) -> list[int] | None:
    """会话级档位覆盖值；``None`` 表示沿用全局默认。"""
    if value is None:
        return None
    return list(normalize_thresholds(value))


def _optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    return bool(value)


def _optional_cover_mode(value: Any) -> str | None:
    """会话级封面模式；``None`` 表示沿用全局默认。

    只接受 ``image`` / ``link`` / ``off``，以及表示「跟随默认」的若干写法。
    无法识别的值一律当作「跟随默认」，避免把非法配置固化成覆盖值。
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text in ("默认", "跟随", "default", "inherit", "none"):
        return None
    return text if text in COVER_MODES else None


def _merge_unique(*groups: Any) -> list[str]:
    """按出现顺序合并多个字符串序列并去重，空值丢弃。"""
    seen: set[str] = set()
    merged: list[str] = []
    for group in groups:
        for item in group or []:
            key = str(item or "").strip()
            if key and key not in seen:
                seen.add(key)
                merged.append(key)
    return merged


def normalize_session(raw: Any) -> dict[str, Any]:
    """把任意来源的会话记录规范化为内部结构。"""
    if not isinstance(raw, dict):
        raw = {}

    games: list[str] = []
    for item in raw.get("games") or []:
        game_id = str(item or "").strip()
        if game_id and game_id not in games:
            games.append(game_id)

    return {
        "enabled": bool(raw.get("enabled", True)),
        "games": games[:MAX_GAMES_PER_SESSION],
        "thresholds": _session_thresholds(raw.get("thresholds")),
        "notify_new": _optional_bool(raw.get("notify_new")),
        "cover_mode": _optional_cover_mode(raw.get("cover_mode")),
        "whitelist": _clean_keywords(raw.get("whitelist")),
        "blacklist": _clean_keywords(raw.get("blacklist")),
        "created_at": str(raw.get("created_at") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
    }


def resolve_policy(
    session: dict[str, Any],
    default_policy: ReminderPolicy,
) -> ReminderPolicy:
    """把会话级覆盖值合并进全局默认策略。"""
    policy = default_policy
    thresholds = session.get("thresholds")
    if thresholds is not None:
        policy = replace(policy, thresholds=tuple(thresholds))
    notify_new = session.get("notify_new")
    if notify_new is not None:
        policy = replace(policy, notify_new=bool(notify_new))
    return policy


def resolve_message_settings(
    session: dict[str, Any],
    base: MessageSettings,
) -> MessageSettings:
    """把会话级封面模式合并进全局消息设置。

    只有 ``cover_mode`` 支持会话级覆盖；压缩参数与体积预算属于机器资源开销，
    统一由全局配置决定。
    """
    mode = session.get("cover_mode")
    if not mode or mode == base.cover_mode:
        return base
    return replace(base, cover_mode=mode)


class SubscriptionService:
    """订阅与提醒状态的读写入口，内部串行化所有写操作。"""

    def __init__(self, get_kv: GetKV, put_kv: PutKV) -> None:
        self._get_kv = get_kv
        self._put_kv = put_kv
        self._lock = asyncio.Lock()

    # ---- 订阅读取 ----

    async def get_all(self) -> dict[str, dict[str, Any]]:
        raw = await self._get_kv(SUBSCRIPTIONS_KEY, {})
        return self._normalize_all(raw)

    @staticmethod
    def _normalize_all(raw: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(raw, dict):
            return {}
        sessions = raw.get("sessions")
        if not isinstance(sessions, dict):
            return {}
        result: dict[str, dict[str, Any]] = {}
        for umo, session in sessions.items():
            key = str(umo or "").strip()
            if not key:
                continue
            result[key] = normalize_session(session)
        return result

    async def get_session(self, umo: str) -> dict[str, Any] | None:
        sessions = await self.get_all()
        session = sessions.get(umo)
        return dict(session) if session else None

    async def subscriptions_for_game(
        self,
        game_id: str,
    ) -> list[tuple[str, dict[str, Any]]]:
        """返回订阅了某个游戏且已启用推送的会话。"""
        sessions = await self.get_all()
        return [
            (umo, session)
            for umo, session in sessions.items()
            if session.get("enabled") and game_id in session.get("games", [])
        ]

    # ---- 订阅写入 ----

    async def _mutate(
        self,
        umo: str,
        mutator: Callable[[dict[str, Any] | None], dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        """在锁内执行「读取 → 修改 → 写回」。``mutator`` 返回 ``None`` 表示删除。"""
        async with self._lock:
            sessions = self._normalize_all(
                await self._get_kv(SUBSCRIPTIONS_KEY, {})
            )
            current = sessions.get(umo)
            updated = mutator(dict(current) if current else None)
            if updated is None:
                sessions.pop(umo, None)
            else:
                sessions[umo] = updated
            await self._put_kv(
                SUBSCRIPTIONS_KEY,
                {"sessions": sessions},
            )
            return dict(updated) if updated else None

    @staticmethod
    def _touch(session: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(GAME_TIMEZONE).isoformat()
        session["updated_at"] = now
        if not session.get("created_at"):
            session["created_at"] = now
        return normalize_session(session)

    async def add_games(
        self,
        umo: str,
        game_ids: Sequence[str],
    ) -> dict[str, Any]:
        wanted = [str(game_id).strip() for game_id in game_ids if str(game_id).strip()]

        def mutator(current: dict[str, Any] | None) -> dict[str, Any]:
            session = normalize_session(current)
            for game_id in wanted:
                if game_id not in session["games"]:
                    session["games"].append(game_id)
            session["games"] = session["games"][:MAX_GAMES_PER_SESSION]
            if not session.get("created_at"):
                session["enabled"] = True
            return self._touch(session)

        result = await self._mutate(umo, mutator)
        assert result is not None
        return result

    async def remove_games(
        self,
        umo: str,
        game_ids: Sequence[str],
    ) -> dict[str, Any] | None:
        wanted = {str(game_id).strip() for game_id in game_ids}

        def mutator(current: dict[str, Any] | None) -> dict[str, Any] | None:
            if current is None:
                return None
            session = normalize_session(current)
            session["games"] = [
                game_id for game_id in session["games"] if game_id not in wanted
            ]
            if not session["games"]:
                return None
            return self._touch(session)

        return await self._mutate(umo, mutator)

    async def remove_session(self, umo: str) -> bool:
        async with self._lock:
            sessions = self._normalize_all(
                await self._get_kv(SUBSCRIPTIONS_KEY, {})
            )
            if umo not in sessions:
                return False
            sessions.pop(umo, None)
            await self._put_kv(SUBSCRIPTIONS_KEY, {"sessions": sessions})
            return True

    async def migrate_session(
        self,
        old_umo: str,
        new_umo: str,
        *,
        merge: bool = True,
    ) -> dict[str, Any]:
        """把一个会话的全部数据搬到新的会话号（UMO）。

        换群、换机器人账号之后，旧会话号再也匹配不到任何消息，订阅、提醒进度
        和紧急私聊目标就都「看起来丢了」。这里把三份 KV 一起搬走：

        * ``game_event_due_subscriptions_v1``：订阅设置
        * ``game_event_due_notify_state_v1``：哪些提醒已经推送过
        * ``game_event_due_urgent_dm_v1``：紧急私聊目标与催办进度

        提醒进度必须一起搬，否则换群之后还没结束的活动会被重新推一遍。

        ``merge=True`` 时与目标会话已有的数据合并，档位、开关、封面这类冲突项
        以**目标会话**为准（它才是用户现在正在用的那个）；``merge=False`` 时
        旧数据直接覆盖目标。
        """
        old_key = str(old_umo or "").strip()
        new_key = str(new_umo or "").strip()
        if not old_key or not new_key:
            raise ValueError("会话号不能为空")
        if old_key == new_key:
            raise ValueError("新旧会话号不能相同")

        async with self._lock:
            sessions = self._normalize_all(
                await self._get_kv(SUBSCRIPTIONS_KEY, {})
            )
            notify_state = self._normalize_notify_state(
                await self._get_kv(NOTIFY_STATE_KEY, {})
            )
            urgent = self._normalize_urgent_dm(
                await self._get_kv(URGENT_DM_KEY, {})
            )

            source_session = sessions.get(old_key)
            source_notify = notify_state.get(old_key)
            source_urgent = urgent.get(old_key)
            if (
                source_session is None
                and not source_notify
                and source_urgent is None
            ):
                return {
                    "moved": False,
                    "merged": False,
                    "session": False,
                    "urgent": False,
                    "notify_entries": 0,
                }

            target_session = sessions.get(new_key)
            target_notify = notify_state.get(new_key)
            target_urgent = urgent.get(new_key)

            sessions.pop(old_key, None)
            notify_state.pop(old_key, None)
            urgent.pop(old_key, None)

            if source_session is not None:
                if target_session is None or not merge:
                    sessions[new_key] = source_session
                else:
                    sessions[new_key] = self._merge_sessions(
                        source_session, target_session
                    )

            if source_notify:
                if target_notify is None or not merge:
                    notify_state[new_key] = source_notify
                else:
                    for uid, entry in source_notify.items():
                        target_notify.setdefault(uid, entry)

            if source_urgent is not None:
                if target_urgent is None or not merge:
                    urgent[new_key] = source_urgent
                else:
                    urgent[new_key] = self._merge_urgent_targets(
                        source_urgent, target_urgent
                    )

            # 锁内只能直接写 KV：save_* 会再取同一把锁，不可重入会死锁。
            await self._put_kv(SUBSCRIPTIONS_KEY, {"sessions": sessions})
            await self._put_kv(
                NOTIFY_STATE_KEY,
                {
                    "sessions": {
                        umo: entries
                        for umo, entries in notify_state.items()
                        if entries
                    }
                },
            )
            await self._put_kv(
                URGENT_DM_KEY,
                {
                    "targets": {
                        umo: entry for umo, entry in urgent.items() if entry
                    }
                },
            )

            return {
                "moved": True,
                "merged": bool(
                    merge
                    and (
                        target_session is not None
                        or target_urgent is not None
                        or target_notify
                    )
                ),
                "session": new_key in sessions,
                "urgent": new_key in urgent,
                "notify_entries": len(notify_state.get(new_key) or {}),
            }

    async def migrate_urgent_target(
        self,
        old_umo: str,
        new_umo: str,
        *,
        merge: bool = True,
    ) -> dict[str, Any]:
        """只把紧急私聊提醒目标搬到新的会话号。"""
        old_key = str(old_umo or "").strip()
        new_key = str(new_umo or "").strip()
        if not old_key or not new_key:
            raise ValueError("会话号不能为空")
        if old_key == new_key:
            raise ValueError("新旧会话号不能相同")

        async with self._lock:
            urgent = self._normalize_urgent_dm(
                await self._get_kv(URGENT_DM_KEY, {})
            )
            source = urgent.get(old_key)
            if source is None:
                return {"moved": False, "merged": False}
            target = urgent.get(new_key)
            urgent.pop(old_key, None)
            if target is None or not merge:
                urgent[new_key] = source
            else:
                urgent[new_key] = self._merge_urgent_targets(source, target)
            await self._put_kv(
                URGENT_DM_KEY,
                {
                    "targets": {
                        umo: entry for umo, entry in urgent.items() if entry
                    }
                },
            )
            return {
                "moved": True,
                "merged": bool(merge and target is not None),
            }

    @staticmethod
    def _merge_sessions(
        source: Mapping[str, Any],
        target: Mapping[str, Any],
    ) -> dict[str, Any]:
        """把旧会话的订阅并进目标会话：列表取并集，其余保留目标会话的。"""
        merged = dict(target)
        merged["games"] = _merge_unique(source.get("games"), target.get("games"))
        merged["whitelist"] = _merge_unique(
            source.get("whitelist"),
            target.get("whitelist"),
        )
        merged["blacklist"] = _merge_unique(
            source.get("blacklist"),
            target.get("blacklist"),
        )
        created = [
            str(item)
            for item in (source.get("created_at"), target.get("created_at"))
            if item
        ]
        if created:
            merged["created_at"] = min(created)
        return normalize_session(merged)

    @staticmethod
    def _merge_urgent_targets(
        source: Mapping[str, Any],
        target: Mapping[str, Any],
    ) -> dict[str, Any]:
        """把旧目标的催办进度并进目标记录：节奏、备注保留目标会话的。"""
        merged = dict(target)
        merged["games"] = _merge_unique(source.get("games"), target.get("games"))
        activities = dict(source.get("activities") or {})
        activities.update(target.get("activities") or {})
        merged["activities"] = activities
        return merged

    async def update_session(
        self,
        umo: str,
        changes: dict[str, Any],
    ) -> dict[str, Any] | None:
        """按字段更新会话设置，只接受白名单内的键。"""

        def mutator(current: dict[str, Any] | None) -> dict[str, Any] | None:
            if current is None:
                return None
            session = normalize_session(current)
            for key, value in changes.items():
                if key == "enabled":
                    session["enabled"] = bool(value)
                elif key == "thresholds":
                    session["thresholds"] = _session_thresholds(value)
                elif key == "notify_new":
                    session["notify_new"] = _optional_bool(value)
                elif key == "cover_mode":
                    session["cover_mode"] = _optional_cover_mode(value)
                elif key == "whitelist":
                    session["whitelist"] = _clean_keywords(value)
                elif key == "blacklist":
                    session["blacklist"] = _clean_keywords(value)
                elif key == "games":
                    session["games"] = normalize_session({"games": value})["games"]
            return self._touch(session)

        return await self._mutate(umo, mutator)

    async def clear_all(self) -> int:
        async with self._lock:
            sessions = self._normalize_all(
                await self._get_kv(SUBSCRIPTIONS_KEY, {})
            )
            count = len(sessions)
            await self._put_kv(SUBSCRIPTIONS_KEY, {"sessions": {}})
            return count

    # ---- 提醒状态 ----

    async def get_notify_state(self) -> dict[str, dict[str, dict[str, Any]]]:
        raw = await self._get_kv(NOTIFY_STATE_KEY, {})
        return self._normalize_notify_state(raw)

    @staticmethod
    def _normalize_notify_state(raw: Any) -> dict[str, dict[str, dict[str, Any]]]:
        if not isinstance(raw, dict):
            return {}
        sessions = raw.get("sessions")
        if not isinstance(sessions, dict):
            return {}
        result: dict[str, dict[str, dict[str, Any]]] = {}
        for umo, entries in sessions.items():
            key = str(umo or "").strip()
            if not key or not isinstance(entries, dict):
                continue
            bucket: dict[str, dict[str, Any]] = {}
            for uid, entry in entries.items():
                if not isinstance(entry, dict):
                    continue
                payload = ActivityNotifyState.from_dict(entry).to_dict()
                end_value = entry.get("end")
                if isinstance(end_value, str) and end_value:
                    payload["end"] = end_value
                if payload:
                    bucket[str(uid)] = payload
            if bucket:
                result[key] = bucket
        return result

    async def save_notify_state(
        self,
        data: dict[str, dict[str, dict[str, Any]]],
    ) -> None:
        async with self._lock:
            await self._put_kv(
                NOTIFY_STATE_KEY,
                {
                    "sessions": {
                        umo: entries
                        for umo, entries in data.items()
                        if entries
                    }
                },
            )

    @staticmethod
    def record_plan(
        data: dict[str, dict[str, dict[str, Any]]],
        umo: str,
        activity: Activity,
        state: ActivityNotifyState,
    ) -> None:
        """把一次成功推送写入内存中的状态结构。

        若状态既没有「已推送新活动」也没有档位记录，说明这个活动从未成功
        推送过，此时不应留下只含结束时间的空条目，否则会让它被误判为已处
        理而永久丢失提醒。

        这里保留空的会话桶而不删除键，避免轮询过程中持有该桶引用的调用方
        把后续写入写到已经脱离结构的老对象上。
        """
        payload = state.to_dict()
        if not payload:
            bucket = data.get(umo)
            if bucket is not None:
                bucket.pop(activity.uid, None)
            return

        if activity.end_time is not None:
            payload["end"] = activity.end_time.isoformat()
        data.setdefault(umo, {})[activity.uid] = payload

    @staticmethod
    def build_initial_states(
        activities: Iterable[Activity],
        now: datetime,
        policy: ReminderPolicy,
    ) -> dict[str, dict[str, Any]]:
        """为刚订阅的会话生成初始状态。

        订阅瞬间已经存在的活动不应再触发「新活动」，但倒计时提醒要按当前
        所处档位初始化，这样之后更紧急的档位仍会正常提醒。
        """
        states: dict[str, dict[str, Any]] = {}
        for activity in activities:
            if activity.is_ended(now):
                continue
            state = ActivityNotifyState(new_done=True)
            # 「开启当天通知」模式下，订阅时还没开始的活动不算已知：等它真正
            # 开启后再补推一次「新活动」，否则订阅那一刻就把未来的新活动吞掉了。
            if (
                policy.notify_new
                and policy.new_activity_timing == NEW_ACTIVITY_ON_START
                and activity.start_time is not None
                and activity.start_time > now
            ):
                state.new_done = False
            if policy.countdown_enabled:
                state.tier = current_tier(
                    activity.end_time,
                    now,
                    policy.thresholds,
                )
            payload = state.to_dict()
            if activity.end_time is not None:
                payload["end"] = activity.end_time.isoformat()
            states[activity.uid] = payload
        return states

    @staticmethod
    def prune_notify_state(
        data: dict[str, dict[str, dict[str, Any]]],
        now: datetime,
        retention_days: int,
    ) -> int:
        """清理已经结束很久的活动状态，返回删除的条目数。"""
        cutoff = now - timedelta(days=max(0, retention_days))
        removed = 0
        for umo in list(data.keys()):
            bucket = data[umo]
            for uid in list(bucket.keys()):
                end_time = parse_datetime((bucket[uid] or {}).get("end"))
                if end_time is not None and end_time < cutoff:
                    bucket.pop(uid, None)
                    removed += 1
            if not bucket:
                data.pop(umo, None)
        return removed

    @staticmethod
    def drop_session_state(
        data: dict[str, dict[str, dict[str, Any]]],
        umo: str,
    ) -> None:
        data.pop(umo, None)

    # ---- 群内私聊绑定码 ----

    async def get_bind_codes(self) -> dict[str, dict[str, Any]]:
        raw = await self._get_kv(BIND_CODE_KEY, {})
        return self._normalize_bind_codes(raw)

    @staticmethod
    def _normalize_bind_codes(raw: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(raw, dict):
            return {}
        codes = raw.get("codes")
        if not isinstance(codes, dict):
            return {}
        result: dict[str, dict[str, Any]] = {}
        for code, entry in codes.items():
            key = str(code or "").strip()
            if not key or not isinstance(entry, dict):
                continue
            result[key] = {
                "source": str(entry.get("source") or ""),
                "sender": str(entry.get("sender") or ""),
                "created": str(entry.get("created") or ""),
                "expires": str(entry.get("expires") or ""),
                "used": bool(entry.get("used", False)),
            }
        return result

    async def save_bind_codes(self, data: dict[str, dict[str, Any]]) -> None:
        async with self._lock:
            await self._put_kv(
                BIND_CODE_KEY,
                {"codes": {code: entry for code, entry in data.items() if entry}},
            )

    @staticmethod
    def create_bind_code(
        data: dict[str, dict[str, Any]],
        *,
        source: str,
        sender: str,
        now: datetime,
        ttl_minutes: int = BIND_CODE_TTL_MINUTES,
    ) -> str:
        """生成一次性绑定码（6 位数字），顺手清掉过期与已用的旧码。"""
        for code in list(data.keys()):
            entry = data.get(code) or {}
            expires = parse_datetime(entry.get("expires"))
            if entry.get("used") or (expires is not None and expires <= now):
                data.pop(code, None)
        while len(data) >= MAX_BIND_CODES:
            data.pop(next(iter(data)), None)

        code = ""
        while not code or code in data:
            code = f"{secrets.randbelow(900000) + 100000:06d}"
        minutes = max(1, int(ttl_minutes))
        data[code] = {
            "source": source,
            "sender": sender,
            "created": now.isoformat(),
            "expires": (now + timedelta(minutes=minutes)).isoformat(),
            "used": False,
        }
        return code

    @staticmethod
    def consume_bind_code(
        data: dict[str, dict[str, Any]],
        code: str,
        now: datetime,
    ) -> dict[str, Any] | None:
        """取出并作废一个绑定码；不存在、已用或过期都返回 None。"""
        key = str(code or "").strip()
        entry = data.get(key)
        if not isinstance(entry, dict):
            return None
        expires = parse_datetime(entry.get("expires"))
        if entry.get("used") or (expires is not None and expires <= now):
            data.pop(key, None)
            return None
        entry["used"] = True
        return dict(entry)

    # ---- 月卡登记与提醒进度 ----

    async def get_monthly_cards(self) -> dict[str, dict[str, MonthlyCard]]:
        raw = await self._get_kv(MONTHLY_CARD_KEY, {})
        return self._normalize_monthly_cards(raw)

    @staticmethod
    def _normalize_monthly_cards(raw: Any) -> dict[str, dict[str, MonthlyCard]]:
        """规范化月卡登记：按会话存每个游戏一张卡。"""
        if not isinstance(raw, dict):
            return {}
        cards = raw.get("cards")
        if not isinstance(cards, dict):
            return {}
        result: dict[str, dict[str, MonthlyCard]] = {}
        for umo, entry in cards.items():
            key = str(umo or "").strip()
            if not key or not isinstance(entry, dict):
                continue
            bucket: dict[str, MonthlyCard] = {}
            for game_id, item in entry.items():
                card = MonthlyCard.from_dict(str(game_id), item)
                if card is not None:
                    bucket[str(game_id)] = card
            if bucket:
                result[key] = bucket
        return result

    async def save_monthly_cards(self, data: dict[str, dict[str, MonthlyCard]]) -> None:
        """整表写回；空会话不落盘，避免越攒越多。"""
        async with self._lock:
            await self._put_kv(
                MONTHLY_CARD_KEY,
                {
                    "cards": {
                        umo: {game_id: card.to_dict() for game_id, card in bucket.items()}
                        for umo, bucket in data.items()
                        if bucket
                    }
                },
            )

    @staticmethod
    def put_monthly_card(
        data: dict[str, dict[str, MonthlyCard]],
        umo: str,
        card: MonthlyCard,
    ) -> MonthlyCard:
        """写入（或替换）一张月卡，返回落库的那张。"""
        bucket = data.setdefault(str(umo), {})
        bucket[card.game_id] = card
        return card

    @staticmethod
    def drop_monthly_card(
        data: dict[str, dict[str, MonthlyCard]],
        umo: str,
        game_id: str,
    ) -> MonthlyCard | None:
        """删除一张月卡；会话空了顺手清掉。"""
        bucket = data.get(str(umo))
        if not bucket:
            return None
        removed = bucket.pop(str(game_id), None)
        if not bucket:
            data.pop(str(umo), None)
        return removed

    # ---- 紧急私聊提醒的目标与状态 ----

    async def get_urgent_dm(self) -> dict[str, dict[str, Any]]:
        raw = await self._get_kv(URGENT_DM_KEY, {})
        return self._normalize_urgent_dm(raw)

    @staticmethod
    def _normalize_urgent_dm(raw: Any) -> dict[str, dict[str, Any]]:
        """规范化私聊提醒目标：保留启用状态、限定游戏与每个活动的提醒进度。"""
        if not isinstance(raw, dict):
            return {}
        targets = raw.get("targets")
        if not isinstance(targets, dict):
            return {}

        result: dict[str, dict[str, Any]] = {}
        for umo, entry in targets.items():
            key = str(umo or "").strip()
            if not key or not isinstance(entry, dict):
                continue
            activities: dict[str, dict[str, Any]] = {}
            raw_activities = entry.get("activities")
            if isinstance(raw_activities, dict):
                for uid, state in raw_activities.items():
                    if not isinstance(state, dict):
                        continue
                    payload = UrgentTargetState.from_dict(state).to_dict()
                    name = str(state.get("name") or "")
                    if name:
                        payload["name"] = name
                    end_value = state.get("end")
                    if isinstance(end_value, str) and end_value:
                        payload["end"] = end_value
                    if payload:
                        activities[str(uid)] = payload
            record: dict[str, Any] = {
                "enabled": bool(entry.get("enabled", True)),
                "games": [
                    str(game).strip()
                    for game in (entry.get("games") or [])
                    if str(game).strip()
                ],
                "note": str(entry.get("note") or ""),
                "activities": activities,
            }
            settings: dict[str, int] = {}
            raw_settings = entry.get("settings")
            if isinstance(raw_settings, Mapping):
                for name in TARGET_SETTING_KEYS:
                    number = clamp_setting(name, raw_settings.get(name))
                    if number is not None:
                        settings[name] = number
            if settings:
                record["settings"] = settings
            result[key] = record
        return result

    async def save_urgent_dm(self, data: dict[str, dict[str, Any]]) -> None:
        async with self._lock:
            await self._put_kv(
                URGENT_DM_KEY,
                {"targets": {umo: entry for umo, entry in data.items() if entry}},
            )

    @staticmethod
    def upsert_urgent_target(
        data: dict[str, dict[str, Any]],
        umo: str,
        *,
        enabled: bool = True,
        games: list[str] | None = None,
        note: str = "",
        settings: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """新增或更新一个私聊提醒目标，返回该目标的记录。"""
        entry = data.get(umo)
        if not isinstance(entry, dict):
            entry = {"enabled": True, "games": [], "note": "", "activities": {}}
            data[umo] = entry
        entry["enabled"] = bool(enabled)
        if games is not None:
            entry["games"] = [str(game) for game in games if str(game).strip()]
        if note:
            entry["note"] = str(note)
        entry.setdefault("games", [])
        entry.setdefault("note", "")
        entry.setdefault("activities", {})
        if settings is not None:
            SubscriptionService.update_urgent_settings(data, umo, settings)
        return entry

    @staticmethod
    def update_urgent_settings(
        data: dict[str, dict[str, Any]],
        umo: str,
        patch: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """合并某个目标的提醒节奏；patch 里值为 None 表示删掉那一项。

        只认 trigger_days / repeat_minutes / daily_limit，其余键直接忽略，
        免得旧版本或手改过的 KV 把脏数据带进来。全部清空时连 settings 一起删掉，
        记录就回到「完全跟随全局」的状态。
        """
        entry = data.get(umo)
        if not isinstance(entry, dict):
            return None
        current: dict[str, int] = {}
        for name in TARGET_SETTING_KEYS:
            number = clamp_setting(name, (entry.get("settings") or {}).get(name))
            if number is not None:
                current[name] = number
        for name, value in patch.items():
            if name not in TARGET_SETTING_KEYS:
                continue
            if value is None:
                current.pop(name, None)
                continue
            number = clamp_setting(name, value)
            if number is not None:
                current[name] = number
        if current:
            entry["settings"] = current
        else:
            entry.pop("settings", None)
        return entry

    @staticmethod
    def remove_urgent_target(data: dict[str, dict[str, Any]], umo: str) -> bool:
        return data.pop(umo, None) is not None

    @staticmethod
    def record_urgent_state(
        data: dict[str, dict[str, Any]],
        umo: str,
        activity: Activity,
        state: UrgentTargetState,
    ) -> None:
        """写入某个目标对某个活动的提醒进度（附带活动名与结束时间）。"""
        entry = data.get(umo)
        if not isinstance(entry, dict):
            entry = {"enabled": True, "games": [], "note": "", "activities": {}}
            data[umo] = entry
        bucket = entry.setdefault("activities", {})
        payload = state.to_dict()
        if payload:
            payload["name"] = activity.name
        if activity.end_time is not None:
            payload["end"] = activity.end_time.isoformat()
        if payload:
            bucket[activity.uid] = payload
        else:
            bucket.pop(activity.uid, None)

    @staticmethod
    def ack_urgent_activities(
        data: dict[str, dict[str, Any]],
        umo: str,
        now: datetime,
        keywords: Sequence[str] = (),
    ) -> list[str]:
        """把目标的活动标记为「已知晓」，返回被确认的活动名。

        keywords 为空表示确认全部；否则只确认名字命中关键词的活动，这样用户可以
        只停掉某一个活动，而不影响其它正在提醒的活动。
        """
        entry = data.get(umo)
        bucket = entry.get("activities") if isinstance(entry, dict) else None
        if not isinstance(bucket, dict):
            return []

        acked: list[str] = []
        for uid, raw in list(bucket.items()):
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "")
            if keywords and not any(
                keyword.casefold() in name.casefold()
                for keyword in keywords
                if keyword
            ):
                continue
            state = UrgentTargetState.from_dict(raw)
            if state.acked:
                continue
            mark_acked(state, now)
            payload = state.to_dict()
            payload["name"] = name
            end_value = raw.get("end")
            if isinstance(end_value, str) and end_value:
                payload["end"] = end_value
            bucket[uid] = payload
            acked.append(name or uid)
        return acked

    @staticmethod
    def _mark_acked_entry(
        bucket: dict[str, Any],
        uid: str,
        raw: dict[str, Any],
        now: datetime,
    ) -> str:
        """把一条记录标记为已知晓，返回回执里要显示的活动名。"""
        state = UrgentTargetState.from_dict(raw)
        mark_acked(state, now)
        payload = state.to_dict()
        payload["name"] = str(raw.get("name") or "")
        end_value = raw.get("end")
        if isinstance(end_value, str) and end_value:
            payload["end"] = end_value
        bucket[uid] = payload
        return payload["name"] or uid

    @staticmethod
    def ack_urgent_uids(
        data: dict[str, dict[str, Any]],
        umo: str,
        now: datetime,
        uids: Sequence[str],
    ) -> list[str]:
        """按活动 uid 精确确认，返回被确认的活动名。

        「别再催这个」按钮走这里：只停用户点名的那个活动，同一批里的其它活动
        照常提醒。uid 本身是活动的稳定标识，比按名字匹配可靠（同名活动不少）。
        """
        wanted = {str(uid) for uid in uids if str(uid)}
        if not wanted:
            return []
        entry = data.get(umo)
        bucket = entry.get("activities") if isinstance(entry, dict) else None
        if not isinstance(bucket, dict):
            return []

        acked: list[str] = []
        for uid in wanted:
            raw = bucket.get(uid)
            if not isinstance(raw, dict):
                continue
            if UrgentTargetState.from_dict(raw).acked:
                continue
            acked.append(SubscriptionService._mark_acked_entry(bucket, uid, raw, now))
        return acked

    @staticmethod
    def ack_urgent_games(
        data: dict[str, dict[str, Any]],
        umo: str,
        now: datetime,
        game_ids: Sequence[str],
    ) -> list[str]:
        """按游戏确认它名下所有还在催的活动，返回被确认的活动名。

        「这个游戏都别催了」按钮走这里；uid 的前缀就是 game_id（见各数据源），
        所以不用额外存一列。
        """
        wanted = {str(game).strip() for game in game_ids if str(game).strip()}
        if not wanted:
            return []
        entry = data.get(umo)
        bucket = entry.get("activities") if isinstance(entry, dict) else None
        if not isinstance(bucket, dict):
            return []

        acked: list[str] = []
        for uid, raw in list(bucket.items()):
            if not isinstance(raw, dict):
                continue
            if str(uid).split("|", 1)[0] not in wanted:
                continue
            if UrgentTargetState.from_dict(raw).acked:
                continue
            acked.append(SubscriptionService._mark_acked_entry(bucket, uid, raw, now))
        return acked

    @staticmethod
    def latest_batch(
        data: dict[str, dict[str, Any]],
        umo: str,
    ) -> dict[str, dict[str, Any]]:
        """取「最近一轮被催的那批」活动：uid → 状态记录。

        同一轮里被催的活动共用同一个 ``last_sent_at``，所以按它的最大值取一批；
        已经确认过的、从没被催过的都不算。摘要消息的「看详情」按钮靠它定位内容。
        """
        entry = data.get(umo)
        bucket = entry.get("activities") if isinstance(entry, dict) else None
        if not isinstance(bucket, dict):
            return {}
        latest = ""
        for raw in bucket.values():
            if not isinstance(raw, dict):
                continue
            state = UrgentTargetState.from_dict(raw)
            if state.acked or not state.last_sent_at:
                continue
            if state.last_sent_at > latest:
                latest = state.last_sent_at
        if not latest:
            return {}
        batch: dict[str, dict[str, Any]] = {}
        for uid, raw in bucket.items():
            if not isinstance(raw, dict):
                continue
            state = UrgentTargetState.from_dict(raw)
            if state.acked or state.last_sent_at != latest:
                continue
            batch[uid] = raw
        return batch

    @staticmethod
    def ack_latest_batch(
        data: dict[str, dict[str, Any]],
        umo: str,
        now: datetime,
    ) -> list[str]:
        """只确认「最近一轮被催的那批」活动，返回被确认的活动名。

        不加活动名只说一句「我已知晓」时，用户想停的是刚看到的那条提醒，而不是
        历史上被催过的所有活动。同一轮里被催的多个活动共用同一个 ``last_sent_at``，
        所以按它的最大值取一批；从未被催过的条目不在这批里。
        """
        entry = data.get(umo)
        bucket = entry.get("activities") if isinstance(entry, dict) else None
        if not isinstance(bucket, dict):
            return []

        latest = ""
        for raw in bucket.values():
            if not isinstance(raw, dict):
                continue
            state = UrgentTargetState.from_dict(raw)
            if state.acked or not state.last_sent_at:
                continue
            if state.last_sent_at > latest:
                latest = state.last_sent_at
        if not latest:
            return []

        acked: list[str] = []
        for uid, raw in list(bucket.items()):
            if not isinstance(raw, dict):
                continue
            state = UrgentTargetState.from_dict(raw)
            if state.acked or state.last_sent_at != latest:
                continue
            mark_acked(state, now)
            payload = state.to_dict()
            payload["name"] = str(raw.get("name") or "")
            end_value = raw.get("end")
            if isinstance(end_value, str) and end_value:
                payload["end"] = end_value
            bucket[uid] = payload
            acked.append(payload["name"] or uid)
        return acked

    @staticmethod
    def prune_urgent_dm(
        data: dict[str, dict[str, Any]],
        now: datetime,
        retention_days: int,
    ) -> int:
        """清理结束很久的私聊提醒记录；仍在启用的目标本身会被保留。"""
        cutoff = now - timedelta(days=max(0, retention_days))
        removed = 0
        for umo in list(data.keys()):
            entry = data.get(umo)
            bucket = entry.get("activities") if isinstance(entry, dict) else None
            if not isinstance(bucket, dict):
                data.pop(umo, None)
                continue
            for uid in list(bucket.keys()):
                end_time = parse_datetime((bucket[uid] or {}).get("end"))
                if end_time is not None and end_time < cutoff:
                    bucket.pop(uid, None)
                    removed += 1
            if not bucket and not entry.get("enabled"):
                data.pop(umo, None)
        return removed
