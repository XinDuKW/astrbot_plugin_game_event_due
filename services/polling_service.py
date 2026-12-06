"""轮询调度：拉取活动、计算提醒、投递并持久化状态。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any
from collections.abc import Sequence

from astrbot.api import logger

from ..sources.base import Activity, GAME_TIMEZONE, Game, filter_relevant
from ..sources.registry import GameRegistry
from .delivery_service import (
    DETAIL_ALL,
    DETAIL_ALL_LABEL,
    DETAIL_MAX_BUTTONS,
    ActivityDeliveryService,
)
from .message_formatter import (
    PART_TEXT,
    MessagePart,
    MessageSettings,
    build_overview_parts,
    build_urgent_dm_groups,
    build_urgent_dm_parts,
    build_urgent_dm_summary_parts,
    build_urgent_dm_title,
    build_overview_title,
    short_game_name,
)
from .reminder_service import (
    ActivityNotifyState,
    ReminderPlan,
    ReminderPolicy,
    apply_plan,
    collect_plans,
    matches_filters,
)
from .subscription_service import (
    SubscriptionService,
    resolve_message_settings,
    resolve_policy,
)
from .monthly_card_service import (
    MonthlyCard,
    MonthlyCardSettings,
    build_card_notice,
    card_entries,
    tier_for,
)
from .urgent_dm_service import (
    UrgentDmSettings,
    UrgentTargetState,
    mark_sent,
    target_settings,
    urgent_activities,
)


@dataclass(frozen=True, slots=True)
class PollingSettings:
    """轮询与推送的运行时设置。"""

    interval_minutes: int = 30
    lookahead_days: int = 45
    keep_past_days: int = 3
    max_new_per_cycle: int = 8
    notify_on_subscribe: bool = True
    retention_days: int = 30
    overview_memo_seconds: int = 300
    urgent_dm: UrgentDmSettings = field(default_factory=UrgentDmSettings)
    monthly_card: MonthlyCardSettings = field(default_factory=MonthlyCardSettings)


@dataclass(slots=True)
class CycleReport:
    """一轮轮询的结果，用于日志与 ``/活动状态``。"""

    started_at: datetime | None = None
    finished_at: datetime | None = None
    sessions: int = 0
    fetched_games: int = 0
    activities: int = 0
    messages: int = 0
    reminders: int = 0
    failures: dict[str, str] = field(default_factory=dict)
    pruned: int = 0
    monthly_cards: int = 0

    @property
    def ok(self) -> bool:
        return not self.failures


class ActivityPollingService:
    """负责把数据源、订阅与投递串起来。"""

    def __init__(
        self,
        registry: GameRegistry,
        subscriptions: SubscriptionService,
        delivery: ActivityDeliveryService,
        settings: PollingSettings,
        default_policy: ReminderPolicy,
        message_settings: MessageSettings,
    ) -> None:
        self.registry = registry
        self.subscriptions = subscriptions
        self.delivery = delivery
        self.settings = settings
        self.default_policy = default_policy
        self.message_settings = message_settings

        self._memo: dict[str, tuple[float, list[Activity]]] = {}
        self._running = False
        self._task: asyncio.Task | None = None
        self._wakeup = asyncio.Event()
        self._cycle_lock = asyncio.Lock()
        self.last_report = CycleReport()

    # ---- 数据获取 ----

    async def fetch_activities(
        self,
        game_id: str,
        *,
        force: bool = False,
    ) -> list[Activity]:
        """获取某个游戏当前相关的活动，带短期内存缓存。"""
        now = datetime.now(GAME_TIMEZONE)
        memo_seconds = max(0, self.settings.overview_memo_seconds)
        cached = self._memo.get(game_id)
        if (
            not force
            and cached is not None
            and memo_seconds > 0
            and time.monotonic() - cached[0] < memo_seconds
        ):
            raw = cached[1]
        else:
            source = self.registry.source_for(game_id)
            if source is None:
                raise LookupError(f"未注册的游戏: {game_id}")
            raw = list(await source.fetch(game_id))
            self._memo[game_id] = (time.monotonic(), raw)

        return filter_relevant(
            raw,
            now,
            lookahead_days=self.settings.lookahead_days,
            keep_past_days=self.settings.keep_past_days,
        )

    def invalidate_memo(self, game_id: str | None = None) -> None:
        if game_id is None:
            self._memo.clear()
        else:
            self._memo.pop(game_id, None)

    # ---- 提醒决策 ----

    def _limit_new_plans(
        self,
        plans: list[ReminderPlan],
        limit: int,
    ) -> list[ReminderPlan]:
        """限制每轮「仅因为是新活动」而推送的条数，避免刷屏。

        带有倒计时提醒的活动不受此限制，因为它们具有时效性。
        """
        if limit <= 0:
            return plans
        urgent = [plan for plan in plans if plan.tier]
        new_only = [plan for plan in plans if plan.is_new and not plan.tier]
        if len(new_only) <= limit:
            return plans
        kept = urgent + new_only[:limit]
        kept.sort(key=lambda plan: plan.activity.sort_key())
        return kept

    def plan_for_session(
        self,
        activities: Sequence[Activity],
        now: datetime,
        states: dict[str, dict[str, Any]],
        policy: ReminderPolicy,
        *,
        whitelist: Sequence[str] = (),
        blacklist: Sequence[str] = (),
    ) -> list[ReminderPlan]:
        candidates = [
            activity
            for activity in activities
            if matches_filters(activity, whitelist=whitelist, blacklist=blacklist)
        ]
        plans = collect_plans(candidates, now, states, policy)
        return self._limit_new_plans(plans, self.settings.max_new_per_cycle)

    # ---- 主循环 ----

    async def run_cycle(self) -> CycleReport:
        """执行一轮完整的检查。同一时刻只会有一轮在跑。"""
        async with self._cycle_lock:
            report = await self._run_cycle_locked()
            await self._check_monthly_cards(report)
            return report

    async def _run_cycle_locked(self) -> CycleReport:
        report = CycleReport(started_at=datetime.now(GAME_TIMEZONE))
        now = report.started_at
        assert now is not None

        sessions = await self.subscriptions.get_all()
        active_sessions = {
            umo: session
            for umo, session in sessions.items()
            if session.get("enabled") and session.get("games")
        }

        urgent_settings = self.settings.urgent_dm
        urgent_data: dict[str, dict[str, Any]] = {}
        urgent_targets: dict[str, dict[str, Any]] = {}
        if urgent_settings.enabled:
            urgent_data = await self.subscriptions.get_urgent_dm()
            urgent_targets = {
                umo: entry
                for umo, entry in urgent_data.items()
                if entry.get("enabled")
            }

        # 只有私聊提醒目标、没有任何订阅会话时，也要能跑起来
        if not active_sessions and not urgent_targets:
            report.finished_at = datetime.now(GAME_TIMEZONE)
            self.last_report = report
            return report

        known_games = self.registry.games
        subscribed_games = {
            game_id
            for session in active_sessions.values()
            for game_id in session["games"]
        }
        needed_games = set(subscribed_games)
        if urgent_targets:
            needed_games |= self._urgent_games(
                urgent_targets, urgent_settings, subscribed_games
            )
        needed = sorted(needed_games & set(known_games))

        fetched: dict[str, list[Activity]] = {}
        for game_id in needed:
            try:
                fetched[game_id] = await self.fetch_activities(game_id)
                report.fetched_games += 1
                report.activities += len(fetched[game_id])
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                report.failures[game_id] = detail
                logger.warning(
                    f"获取 {known_games[game_id].name} 活动数据失败: {detail}"
                )

        report.sessions = len(active_sessions)
        if not fetched:
            report.finished_at = datetime.now(GAME_TIMEZONE)
            self.last_report = report
            return report

        notify_state = await self.subscriptions.get_notify_state()
        dirty = False

        for umo, session in active_sessions.items():
            policy = resolve_policy(session, self.default_policy)
            if not policy.enabled:
                continue
            settings = resolve_message_settings(session, self.message_settings)
            bucket = notify_state.setdefault(umo, {})
            for game_id in session["games"]:
                activities = fetched.get(game_id)
                game = known_games.get(game_id)
                if activities is None or game is None:
                    continue

                plans = self.plan_for_session(
                    activities,
                    now,
                    bucket,
                    policy,
                    whitelist=session.get("whitelist") or (),
                    blacklist=session.get("blacklist") or (),
                )
                if not plans:
                    continue

                delivered = await self.delivery.deliver_plans(
                    umo, game, plans, now, settings
                )
                if delivered:
                    report.messages += 1
                    report.reminders += len(delivered)
                for plan in delivered:
                    state = ActivityNotifyState.from_dict(
                        bucket.get(plan.activity.uid)
                    )
                    apply_plan(state, plan)
                    self.subscriptions.record_plan(
                        notify_state,
                        umo,
                        plan.activity,
                        state,
                    )
                    dirty = True

        report.pruned = self.subscriptions.prune_notify_state(
            notify_state,
            now,
            self.settings.retention_days,
        )
        if dirty or report.pruned:
            await self.subscriptions.save_notify_state(notify_state)

        if urgent_targets:
            urgent_dirty = await self._deliver_urgent_dm(
                urgent_data, urgent_targets, fetched, now, report
            )
            urgent_pruned = self.subscriptions.prune_urgent_dm(
                urgent_data, now, self.settings.retention_days
            )
            if urgent_dirty or urgent_pruned:
                await self.subscriptions.save_urgent_dm(urgent_data)

        report.finished_at = datetime.now(GAME_TIMEZONE)
        self.last_report = report
        if report.reminders:
            logger.info(
                f"活动提醒已推送: 会话 {report.sessions} 个, "
                f"提醒 {report.reminders} 条"
            )
        if report.failures:
            logger.warning(f"本轮数据源异常: {report.failures}")
        return report

    # ---- 月卡提醒 ----

    async def _check_monthly_cards(self, report: CycleReport) -> None:
        """检查所有登记的月卡，命中档位就私聊提醒一次。

        月卡是用户自己登记的数字，不依赖任何数据源，所以放在活动轮询之外单独跑：
        一个只登记了月卡、没订阅任何会话的人，同样要收到提醒。
        """
        settings = self.settings.monthly_card
        if not settings.enabled:
            return
        data = await self.subscriptions.get_monthly_cards()
        if not data:
            return

        now = datetime.now(GAME_TIMEZONE)
        today = now.date().isoformat()
        dirty = False
        for umo, bucket in list(data.items()):
            if "FriendMessage" not in umo:
                # 月卡是私人的事，只走私聊，群里不提醒
                continue
            for card in list(bucket.values()):
                try:
                    days = card.remaining(now)
                    if days < 0:
                        # 已经过期就不再催，记录留着让 /查询月卡 还能看到
                        continue
                    tier = tier_for(days, settings.tiers)
                    if tier is None or card.sent.get(str(tier)) == today:
                        continue
                    if not await self._deliver_monthly_card(
                        umo, card, now, settings
                    ):
                        # 发送失败不写状态，下一轮重试
                        continue
                    self.subscriptions.put_monthly_card(
                        data,
                        umo,
                        replace(card, sent={**card.sent, str(tier): today}),
                    )
                    report.monthly_cards += 1
                    dirty = True
                except Exception as exc:
                    # 一张卡出问题不该拖累其它卡，也不该中断整轮活动检查
                    logger.warning(
                        f"月卡提醒失败（{card.name}）: {type(exc).__name__}: {exc}"
                    )
        if dirty:
            await self.subscriptions.save_monthly_cards(data)

    async def _deliver_monthly_card(
        self,
        umo: str,
        card: MonthlyCard,
        now: datetime,
        settings: MonthlyCardSettings,
    ) -> bool:
        """发一条月卡提醒，底部挂「直接续 1 张」与「自定义张数」。"""
        text = build_card_notice(card, now)
        rows: list[Any] = []
        if self.delivery.supports_button(umo):
            rows = self.delivery.build_monthly_card_rows(
                card_entries(card, settings.days)
            )
        return await self.delivery.send_parts(
            umo,
            [MessagePart(PART_TEXT, text)],
            replace(self.message_settings, use_forward_node=False),
            node_name="月卡提醒",
            forward_title="月卡提醒",
            extra_rows=rows,
        )

    # ---- 紧急私聊提醒 ----

    @staticmethod
    def _urgent_games(
        targets: dict[str, dict[str, Any]],
        settings: UrgentDmSettings,
        subscribed_games: set[str],
    ) -> set[str]:
        """私聊提醒需要拉取哪些游戏。

        优先级：目标自己的限定 > 全局限定 > 当前被订阅的游戏（避免无谓的外部请求）。
        """
        needed: set[str] = set()
        for entry in targets.values():
            override = {
                str(game).strip()
                for game in (entry.get("games") or [])
                if str(game).strip()
            }
            if override:
                needed |= override
            elif settings.games:
                needed |= set(settings.games)
            else:
                needed |= subscribed_games
        return needed

    def _ack_one_rows(self, activities: Sequence[Activity], now: datetime) -> list[Any]:
        """给「一个活动一个按钮」拼数据，按剩余时间从紧到松排。

        只在没走摘要、也没走合并转发的普通提醒里用：那种消息本来就不长，
        按钮直接贴在活动下面最好找；摘要模式的活动按钮留给「看详情」那一步。
        """
        if not activities:
            return []
        ordered = sorted(
            activities,
            key=lambda item: item.end_time or now,
        )
        entries = [(item.name, {"ack_uid": item.uid}) for item in ordered]
        return self.delivery.build_ack_one_rows(entries)
    @staticmethod
    def _urgent_ack_hint(with_button: bool = False, summary: bool = False) -> str:
        # 挂着按钮时就别再教人打字回 /我已知晓 了：按钮上写得清清楚楚，
        # Markdown 下还白白多占一行。
        if summary:
            return "（点下面的游戏按钮看详细；点「我已知晓」就停掉这轮）"
        if with_button:
            return "（点下面的「我已知晓」就停掉这轮）"
        return "（回一句「/我已知晓」就不会再催你了）"

    async def _deliver_urgent_dm(
        self,
        urgent_data: dict[str, dict[str, Any]],
        targets: dict[str, dict[str, Any]],
        fetched: dict[str, list[Activity]],
        now: datetime,
        report: CycleReport,
    ) -> bool:
        """给每个被点名的目标发紧急私聊提醒。

        一个目标一条消息，消息里包含该目标本轮所有进入档位、且还没被确认的活动；
        只有真正送达才会写状态，失败留到下一轮重试。
        """
        base_settings = self.settings.urgent_dm
        dirty = False

        for umo, entry in targets.items():
            # 每个人可以用 /活动私人提醒 设置 覆盖自己的触发档位与节奏
            settings = target_settings(base_settings, entry)
            states = entry.get("activities") or {}
            game_ids = [
                str(game).strip()
                for game in (
                    entry.get("games") or base_settings.games or tuple(fetched)
                )
                if str(game).strip()
            ]
            pending: list[Activity] = []
            for game_id in game_ids:
                activities = fetched.get(game_id)
                if not activities:
                    continue
                pending.extend(urgent_activities(activities, now, settings, states))
            if not pending:
                continue

            groups = build_urgent_dm_groups(
                pending,
                now,
                self.message_settings,
                games=self.registry.games,
            )
            # QQ 官方机器人支持 inline keyboard：提醒末尾挂「我已知晓」按钮，
            # 点一次就完成确认（AstrBot 在分发事件前已经 ack 掉 interaction）。
            with_button = bool(
                base_settings.ack_button and self.delivery.supports_button(umo)
            )
            # 同时结束的活动一多，整条详情很容易被划过去；官方机器人又没有合并
            # 转发可用，所以改成「摘要 + 看详情按钮」，详情点一下再发。
            use_summary = bool(
                with_button
                and base_settings.detail_button
                and len(pending) >= max(2, int(base_settings.detail_min))
            )
            ack_hint = self._urgent_ack_hint(with_button, summary=use_summary)
            style = self.delivery.message_style(umo, self.message_settings)
            sent = False
            if use_summary:
                parts = build_urgent_dm_summary_parts(
                    pending,
                    now,
                    self.message_settings,
                    games=self.registry.games,
                    ack_hint=ack_hint,
                    style=style,
                )
                entries = [
                    (group.short, {"detail": group.game_id})
                    for group in groups[:DETAIL_MAX_BUTTONS]
                ]
                detail_rows = self.delivery.build_detail_rows(
                    entries,
                    all_entry=(DETAIL_ALL_LABEL, {"detail": DETAIL_ALL}),
                )
                sent = await self.delivery.send_parts(
                    umo,
                    parts,
                    replace(self.message_settings, use_forward_node=False),
                    node_name=self.message_settings.forward_node_name,
                    ack_button=with_button,
                    extra_rows=detail_rows,
                )
            if not sent and self.message_settings.use_forward_node:
                sent = await self.delivery.send_urgent_forward(
                    umo,
                    groups,
                    now,
                    self.message_settings,
                    title=build_urgent_dm_title(groups, self.message_settings),
                    ack_hint=ack_hint,
                )
            if not sent:
                parts = build_urgent_dm_parts(
                    pending,
                    now,
                    self.message_settings,
                    ack_hint=ack_hint,
                    games=self.registry.games,
                    style=style,
                )
                sent = await self.delivery.send_parts(
                    umo,
                    parts,
                    replace(self.message_settings, use_forward_node=False),
                    node_name=self.message_settings.forward_node_name,
                    ack_button=with_button,
                    extra_rows=self._ack_one_rows(pending, now) if with_button else (),
                )
            if not sent:
                continue

            report.messages += 1
            report.reminders += len(pending)
            for activity in pending:
                state = UrgentTargetState.from_dict(states.get(activity.uid))
                mark_sent(state, now)
                self.subscriptions.record_urgent_state(
                    urgent_data, umo, activity, state
                )
            dirty = True

        return dirty

    # ---- 订阅后的初始概览 ----

    async def send_subscription_overview(
        self,
        umo: str,
        games: Sequence[Game],
    ) -> int:
        """订阅成功后推送当前活动概览，并初始化提醒状态。"""
        now = datetime.now(GAME_TIMEZONE)
        session = await self.subscriptions.get_session(umo) or {}
        policy = resolve_policy(session, self.default_policy)
        settings = resolve_message_settings(session, self.message_settings)
        notify_state = await self.subscriptions.get_notify_state()
        bucket = notify_state.setdefault(umo, {})

        sent = 0
        dirty = False
        for game in games:
            try:
                activities = await self.fetch_activities(game.game_id)
            except Exception as exc:
                logger.warning(f"订阅 {game.name} 时获取活动失败: {exc}")
                await self.delivery.send_text(
                    umo, f"⚠️ 暂时无法获取 {game.name} 的活动数据，稍后会自动重试"
                )
                continue

            initialized = SubscriptionService.build_initial_states(
                activities, now, policy
            )
            if not self.settings.notify_on_subscribe:
                bucket.update(initialized)
                dirty = True
                continue

            parts = build_overview_parts(
                game,
                activities,
                now,
                settings,
                source_name=self.registry.source_name(game.game_id),
                style=self.delivery.message_style(umo, settings),
            )
            if await self.delivery.send_parts(
                umo,
                parts,
                settings,
                node_name=short_game_name(game, settings),
                forward_title=build_overview_title(
                    game, activities, now, settings
                ),
            ):
                sent += 1
                bucket.update(initialized)
                dirty = True

        if dirty:
            await self.subscriptions.save_notify_state(notify_state)
        return sent

    # ---- 生命周期 ----

    async def start(self, *, immediate: bool = True) -> None:
        if self._running:
            return
        self._running = True
        self._wakeup.clear()
        self._task = asyncio.create_task(self._loop(immediate=immediate))
        logger.info(
            f"活动轮询已启动，间隔 {self.settings.interval_minutes} 分钟"
        )

    async def stop(self) -> None:
        self._running = False
        self._wakeup.set()
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _loop(self, *, immediate: bool = True) -> None:
        if not immediate:
            await self._wait_next()
        while self._running:
            try:
                await self.run_cycle()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"活动轮询出错: {type(exc).__name__}: {exc}")
            await self._wait_next()

    async def _wait_next(self) -> None:
        if not self._running:
            return
        try:
            await asyncio.wait_for(
                self._wakeup.wait(),
                timeout=max(1, self.settings.interval_minutes) * 60,
            )
        except (TimeoutError, asyncio.TimeoutError):
            pass
        finally:
            self._wakeup.clear()
