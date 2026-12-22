"""Одно сообщение за запуск: окно часов (будни или все дни), дневной потолок и пауза при жалобах."""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from broadcast.alerts import load_state, notify, save_state, state_path_for
from broadcast.db import (
    campaign_exists,
    claim_send,
    connect,
    count_accepted_since,
    count_replies_between,
    count_sent_between,
    count_stops_between,
    drip_candidates,
    ensure_warmup,
    get_warmup,
    is_stopped,
    last_sent_at,
    mark_paused,
    mark_warmup_reported,
    recent_drip_outcomes,
    recover_stuck,
    set_clock,
    set_session_ready,
    unresolved_lids,
)
from broadcast.locking import send_lock
from broadcast.send import _deliver

SLOT_JITTER = 0.15
# Шлюз не ответил или ещё поднимается (например, после перезагрузки сервера). Это не проблема номера:
# тик пропускаем, паузу не ставим. О долгом простое сообщает health.
TRANSIENT_SESSION = frozenset({"", "STARTING"})


@dataclass(frozen=True)
class DripConfig:
    enabled: bool
    campaign_id: str
    timezone: str
    window_start: time
    window_end: time
    start_cap: int
    growth: float
    max_cap: int
    quiet_after: int
    min_gap_seconds: float
    fail_streak: int = 3
    # True — шлём и в субботу/воскресенье. Потолок всё равно растёт только по будням.
    weekends: bool = False


@dataclass
class DripReport:
    action: str
    sent_phone: str = ""
    cap: int = 0
    sent_today: int = 0
    detail: str = ""
    reported: bool = False


def daily_cap(
    day_index: int,
    *,
    start: int,
    growth: float,
    maximum: int,
    cap_limit: int | None,
) -> int:
    """Потолок дня: старт, рост каждый календарный день, упор в максимум и в сниженный предел."""
    start = max(1, int(start))
    maximum = max(start, int(maximum))
    index = max(0, int(day_index))
    raw = round(start * (growth ** index))
    cap = max(start, raw)
    if cap_limit is None:
        ceiling = maximum
    else:
        ceiling = min(maximum, max(start, int(cap_limit)))
    return min(ceiling, cap)


def business_days_between(start: date, day: date) -> int:
    """Сколько будних дней прошло от start (включительно) до day (не включая).
    Выходные рост не добавляют: в понедельник потолок не прыгает."""
    if day <= start:
        return 0
    full_weeks, rest = divmod((day - start).days, 7)
    count = full_weeks * 5
    for offset in range(rest):
        if (start + timedelta(days=full_weeks * 7 + offset)).weekday() < 5:
            count += 1
    return count


def cap_on(started_on: str | None, day: date, config: DripConfig, cap_limit: int | None) -> int:
    if not started_on:
        index = 0
    else:
        index = business_days_between(date.fromisoformat(started_on), day)
    return daily_cap(
        index,
        start=config.start_cap,
        growth=config.growth,
        maximum=config.max_cap,
        cap_limit=cap_limit,
    )


def start_day_for_cap(day: date, cap: int, config: DripConfig) -> date:
    """День старта, при котором потолок на day впервые доходит до cap. Дальше рост идёт как обычно."""
    target = min(max(cap, config.start_cap), config.max_cap)
    start = day
    while cap_on(start.isoformat(), day, config, None) < target:
        start -= timedelta(days=1)
        if config.growth <= 1:
            break
    return start


def reduced_cap(current: int, start: int) -> int:
    return max(start, current // 2)


def clock_time(local: datetime) -> time:
    return local.time().replace(tzinfo=None)


def in_window(local: datetime, config: DripConfig) -> bool:
    if local.weekday() >= 5 and not config.weekends:
        return False
    current = clock_time(local)
    return config.window_start <= current < config.window_end


def day_bounds(local: datetime) -> tuple[str, str]:
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    return _utc_iso(start), _utc_iso(end)


def start_of_day(day_iso: str, tz: ZoneInfo) -> str:
    local = datetime.combine(date.fromisoformat(day_iso), time(0, 0), tzinfo=tz)
    return _utc_iso(local)


def slot_opens_at(
    local: datetime,
    sent_today: int,
    cap: int,
    config: DripConfig,
    rng,
) -> datetime:
    start_dt = local.replace(
        hour=config.window_start.hour,
        minute=config.window_start.minute,
        second=0,
        microsecond=0,
    )
    end_dt = local.replace(
        hour=config.window_end.hour,
        minute=config.window_end.minute,
        second=0,
        microsecond=0,
    )
    if cap <= 0:
        return end_dt
    slot = (end_dt - start_dt).total_seconds() / cap
    boundary = start_dt + timedelta(seconds=sent_today * slot)
    if SLOT_JITTER and sent_today > 0 and rng is not None:
        shift = float(rng.uniform(-slot * SLOT_JITTER, slot * SLOT_JITTER))
        boundary += timedelta(seconds=shift)
    if boundary < start_dt:
        boundary = start_dt
    if boundary > end_dt:
        boundary = end_dt
    return boundary


def too_soon(last_iso: str | None, now_utc: datetime, gap: float) -> bool:
    if not last_iso or gap <= 0:
        return False
    last = datetime.fromisoformat(last_iso)
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    return (now_utc - last).total_seconds() < gap


def format_daily_report(
    *,
    sent: int,
    replies: int,
    stops: int,
    tomorrow_cap: int,
    rate_per_100: float | None,
    declined: int = 0,
) -> str:
    rate = "—" if rate_per_100 is None else f"{rate_per_100:.0f}"
    return (
        "WAHA drip: итог дня\n"
        f"Отправлено: {sent}\n"
        f"Ответы: {replies}\n"
        f"Не актуально: {declined}\n"
        f"Стопы: {stops}\n"
        f"Потолок завтра: {tomorrow_cap}\n"
        f"Ответов на 100: {rate} (цель 30)"
    )


def format_pause(reason: str, cap: int) -> str:
    return (
        f"WAHA alert: drip на паузе: {reason}. "
        f"Потолок снижен до {cap}. "
        "Снять: python -m broadcast drip resume"
    )


def run_drip(
    database: str | Path,
    config: DripConfig,
    *,
    allowlist: set[str] | None,
    template,
    client,
    telegram=None,
    now: datetime | None = None,
    rng=None,
) -> DripReport:
    if not config.enabled:
        return DripReport("disabled")
    campaign_id = config.campaign_id.strip()
    if not campaign_id:
        return DripReport("no_campaign")
    if allowlist is not None and not allowlist:
        allowlist = None

    clock = now or datetime.now(timezone.utc)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=timezone.utc)
    tz = ZoneInfo(config.timezone)
    local = clock.astimezone(tz)
    today = local.date()
    weekday = today.weekday() < 5 or config.weekends
    start_iso, end_iso = day_bounds(local)
    source = rng if rng is not None else random

    set_clock(clock)
    try:
        return _run_locked(
            database,
            config,
            campaign_id=campaign_id,
            allowlist=allowlist,
            template=template,
            client=client,
            telegram=telegram,
            clock=clock,
            local=local,
            today=today,
            weekday=weekday,
            start_iso=start_iso,
            end_iso=end_iso,
            tz=tz,
            source=source,
        )
    finally:
        set_clock(None)


def _run_locked(
    database,
    config: DripConfig,
    *,
    campaign_id: str,
    allowlist: set[str] | None,
    template,
    client,
    telegram,
    clock: datetime,
    local: datetime,
    today,
    weekday: bool,
    start_iso: str,
    end_iso: str,
    tz: ZoneInfo,
    source,
) -> DripReport:
    with send_lock(database):
        conn = connect(database)
        try:
            if not campaign_exists(conn, campaign_id):
                return DripReport("missing_campaign")
            state = ensure_warmup(conn, today.isoformat(), weekday)
            state, stop_report = _pause_for_stops(
                conn, state, config, today, start_iso, end_iso, telegram
            )
            if stop_report is not None:
                state = get_warmup(conn)
            reported = _maybe_report(
                conn, state, config, local, today, tz, telegram, start_iso, end_iso
            )
            state = get_warmup(conn)
            if state["paused"]:
                return DripReport(
                    "paused",
                    cap=cap_on(state["started_on"], today, config, state["cap_limit"]),
                    detail=state["pause_reason"] or "",
                    reported=reported,
                )
            if not in_window(local, config):
                return DripReport("outside", reported=reported)

            status = _session_status(client)
            if status == "WORKING":
                if not state["session_ready"]:
                    set_session_ready(conn, 1)
                    state = get_warmup(conn)
            elif status not in TRANSIENT_SESSION and state["session_ready"]:
                _apply_pause(
                    conn,
                    state,
                    config,
                    today,
                    f"сессия {status or 'недоступна'}",
                    telegram,
                    session_ready=0,
                )
                state = get_warmup(conn)
                return DripReport(
                    "paused",
                    cap=cap_on(state["started_on"], today, config, state["cap_limit"]),
                    detail=state["pause_reason"] or "",
                    reported=reported,
                )
            else:
                return DripReport("session", detail=status or "недоступна", reported=reported)

            streak = _pause_if_failing(conn, state, config, today, telegram)
            if streak is not None:
                streak.reported = reported
                return streak

            quiet = _pause_if_quiet(conn, state, config, today, tz, telegram)
            if quiet is not None:
                quiet.reported = reported
                return quiet

            lids = unresolved_lids(conn)
            if lids:
                _alert_lids(database, telegram, lids)
                return DripReport("unresolved", detail=" ".join(lids), reported=reported)
            _clear_lids(database)

            recover_stuck(conn, campaign_id, 0)
            cap = cap_on(state["started_on"], today, config, state["cap_limit"])
            sent_today = count_sent_between(conn, campaign_id, start_iso, end_iso)
            if sent_today >= cap:
                return DripReport("cap_reached", cap=cap, sent_today=sent_today, reported=reported)
            boundary = slot_opens_at(local, sent_today, cap, config, source)
            if local < boundary:
                return DripReport("waiting", cap=cap, sent_today=sent_today, reported=reported)
            if too_soon(last_sent_at(conn, campaign_id), clock, config.min_gap_seconds):
                return DripReport("waiting", cap=cap, sent_today=sent_today, reported=reported)

            person = _next_person(conn, campaign_id, allowlist, start_iso)
            if person is None:
                return DripReport("empty", cap=cap, sent_today=sent_today, reported=reported)
            phone = person["phone"]
            name = person["name"] or ""
            if is_stopped(conn, phone, None):
                return DripReport("stopped", cap=cap, sent_today=sent_today, reported=reported)
            claimed = claim_send(conn, campaign_id, phone)
        finally:
            conn.close()

        if claimed != "send":
            return DripReport("waiting", cap=cap, sent_today=sent_today, reported=reported)
        outcome = _deliver(database, campaign_id, phone, name, template, client)
        action = "sent" if outcome == "accepted" else outcome
        return DripReport(
            action,
            sent_phone=phone,
            cap=cap,
            sent_today=sent_today + (1 if outcome == "accepted" else 0),
            reported=reported,
        )


def _pause_for_stops(conn, state, config, today, start_iso, end_iso, telegram):
    if state["paused"]:
        return state, None
    stop_from = start_iso
    resumed = state["resumed_at"]
    if resumed and resumed > start_iso:
        stop_from = resumed
    if count_stops_between(conn, stop_from, end_iso) <= 0:
        return state, None
    _apply_pause(conn, state, config, today, "за сегодня есть Stop", telegram)
    return get_warmup(conn), True


def _pause_if_failing(conn, state, config, today, telegram) -> DripReport | None:
    """Несколько отправок подряд не прошли — похоже на ограничение WhatsApp. Стоп до разбора."""
    limit = int(config.fail_streak)
    if limit <= 0:
        return None
    last = recent_drip_outcomes(conn, config.campaign_id.strip(), limit)
    if len(last) < limit or any(status not in {"failed", "needs_review"} for status in last):
        return None
    _apply_pause(
        conn,
        state,
        config,
        today,
        f"{limit} отправки подряд не прошли (возможно, ограничение WhatsApp — проверьте телефон)",
        telegram,
    )
    fresh = get_warmup(conn)
    return DripReport(
        "paused",
        cap=cap_on(fresh["started_on"], today, config, fresh["cap_limit"]),
        detail=fresh["pause_reason"] or "",
    )


def _pause_if_quiet(conn, state, config, today, tz, telegram) -> DripReport | None:
    started = state["started_on"]
    if not started:
        return None
    since = start_of_day(started, tz)
    accepted = count_accepted_since(conn, config.campaign_id.strip(), since)
    replies = count_replies_between(conn, config.campaign_id.strip(), since)
    floor = state["quiet_floor"]
    threshold = config.quiet_after if floor is None else int(floor) + config.quiet_after
    if accepted < threshold or replies > 0:
        return None
    _apply_pause(
        conn,
        state,
        config,
        today,
        f"после {accepted} отправок нет ответов",
        telegram,
        quiet_floor=accepted,
    )
    fresh = get_warmup(conn)
    return DripReport(
        "paused",
        cap=cap_on(fresh["started_on"], today, config, fresh["cap_limit"]),
        detail=fresh["pause_reason"] or "",
    )


def _apply_pause(conn, state, config, today, reason: str, telegram, *, quiet_floor=None, session_ready=None) -> None:
    current = cap_on(state["started_on"], today, config, state["cap_limit"])
    lowered = reduced_cap(current, config.start_cap)
    changed = mark_paused(
        conn,
        reason,
        lowered,
        quiet_floor=quiet_floor,
        session_ready=session_ready,
    )
    if changed:
        notify(telegram, format_pause(reason, lowered))


def _maybe_report(conn, state, config, local, today, tz, telegram, start_iso, end_iso) -> bool:
    if clock_time(local) < config.window_end:
        return False
    if state["last_report_on"] == today.isoformat():
        return False
    campaign_id = config.campaign_id.strip()
    sent = count_sent_between(conn, campaign_id, start_iso, end_iso)
    replies = count_replies_between(conn, campaign_id, start_iso, end_iso)
    stops = count_stops_between(conn, start_iso, end_iso)
    declined = count_stops_between(conn, start_iso, end_iso, reason="declined")
    started = state["started_on"]
    if started:
        since = start_of_day(started, tz)
        accepted = count_accepted_since(conn, campaign_id, since)
        total_replies = count_replies_between(conn, campaign_id, since)
    else:
        accepted = 0
        total_replies = 0
    rate = None if accepted <= 0 else (total_replies / accepted) * 100
    fresh = get_warmup(conn)
    tomorrow = cap_on(fresh["started_on"], today + timedelta(days=1), config, fresh["cap_limit"])
    text = format_daily_report(
        sent=sent,
        replies=replies,
        stops=stops,
        tomorrow_cap=tomorrow,
        rate_per_100=rate,
        declined=declined,
    )
    if telegram is None or not notify(telegram, text):
        return False
    mark_warmup_reported(conn, today.isoformat())
    return True


def _next_person(conn, campaign_id: str, allowlist: set[str] | None, today_start: str):
    for person in drip_candidates(conn, campaign_id, today_start):
        if allowlist is not None and person["phone"] not in allowlist:
            continue
        return person
    return None


def _session_status(client) -> str:
    try:
        session = client.get_session() or {}
    except Exception:
        return ""
    return str(session.get("status") or "").strip().upper()


def _alert_lids(database, telegram, lids: list[str]) -> None:
    path = state_path_for(database)
    state = load_state(path)
    if state.get("drip_lids") == lids:
        return
    state["drip_lids"] = lids
    save_state(path, state)
    notify(telegram, "WAHA alert: drip ждёт сопоставления @lid: " + ", ".join(lids))


def _clear_lids(database) -> None:
    path = state_path_for(database)
    state = load_state(path)
    if "drip_lids" not in state:
        return
    state.pop("drip_lids", None)
    save_state(path, state)


def _utc_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()
