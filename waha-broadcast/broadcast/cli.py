"""Команды: import, send, webhook, session, resolve-lid, stop-add, health, drip, remind."""

from __future__ import annotations

import argparse
from datetime import datetime
from zoneinfo import ZoneInfo

from broadcast.alerts import alert_send_problems, run_health, state_path_for
from broadcast.config import Settings, require_configured
from broadcast.db import (
    add_stop,
    connect,
    get_warmup,
    list_stops,
    remove_stop,
    reset_warmup,
    resolve_lid,
    restart_curve,
    resume_warmup,
)
from broadcast.drip import DripConfig, DripReport, run_drip, start_day_for_cap
from broadcast.importer import import_workbook
from broadcast.phones import lid_chat_id, normalize_phone
from broadcast.remind import run_reminders
from broadcast.send import CampaignNotFound, parse_allowlist, send_campaign
from broadcast.session import (
    SessionError,
    ensure_session,
    format_status,
    pair_by_code,
    pair_session,
    release_number,
    wait_until_ready,
)
from broadcast.telegram import TelegramClient
from broadcast.template import load_templates
from broadcast.waha import WahaAmbiguous, WahaClient, WahaRejected, linked_phone
from broadcast.webhook import make_handler, serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="broadcast")
    commands = parser.add_subparsers(dest="command", required=True)

    import_cmd = commands.add_parser("import", help="Прочитать Excel, показать предпросмотр, не отправлять")
    import_cmd.add_argument("file")
    import_cmd.set_defaults(func=cmd_import)

    send_cmd = commands.add_parser("send", help="Отправить кампанию только на номера из ALLOWLIST")
    send_cmd.add_argument("--campaign", required=True)
    send_cmd.add_argument(
        "--repeat",
        action="store_true",
        help="Разрешить номера, которым уже писали в других кампаниях (только для тестов)",
    )
    send_cmd.set_defaults(func=cmd_send)

    webhook_cmd = commands.add_parser("webhook", help="Слушать ответы WAHA внутри Docker-сети")
    webhook_cmd.set_defaults(func=cmd_webhook)

    session_cmd = commands.add_parser(
        "session",
        help="Сессия default: up (QR), pair-code (код по номеру), status",
    )
    session_cmd.add_argument("action", nargs="?", choices=("up", "status", "pair-code"), default="up")
    session_cmd.add_argument("--phone", help="Номер для pair-code в международном виде, например +33600000001")
    session_cmd.add_argument(
        "--relink",
        action="store_true",
        help="Отвязать текущий номер и привязать заново (смена номера рассылки)",
    )
    session_cmd.set_defaults(func=cmd_session)

    resolve_cmd = commands.add_parser("resolve-lid", help="Сопоставить @lid из стоп-листа с телефоном")
    resolve_cmd.add_argument("lid")
    resolve_cmd.add_argument("phone")
    resolve_cmd.set_defaults(func=cmd_resolve)

    stop_cmd = commands.add_parser("stop-add", help="Вручную внести номер в постоянный стоп-лист")
    stop_cmd.add_argument("phone")
    stop_cmd.set_defaults(func=cmd_stop_add)

    unstop_cmd = commands.add_parser(
        "stop-remove",
        help="Убрать номер из стоп-листа: только если человек сам попросил снова писать",
    )
    unstop_cmd.add_argument("phone")
    unstop_cmd.set_defaults(func=cmd_stop_remove)

    health_cmd = commands.add_parser("health", help="Проверка WAHA/сессии; алерт в Telegram при смене")
    health_cmd.set_defaults(func=cmd_health)

    drip_cmd = commands.add_parser("drip", help="Одно сообщение по прогреву или снять паузу")
    drip_cmd.add_argument("action", nargs="?", choices=("tick", "resume"), default="tick")
    drip_cmd.add_argument(
        "--cap",
        type=int,
        help="Для resume: продолжить рост с этого дневного потолка (если пауза была техническая)",
    )
    drip_cmd.set_defaults(func=cmd_drip)

    remind_cmd = commands.add_parser("remind", help="Напомнить в Telegram об откликах без ответа")
    remind_cmd.set_defaults(func=cmd_remind)

    args = parser.parse_args(argv)
    return args.func(args)


def cmd_import(args) -> int:
    settings = Settings.from_env()
    template = load_templates(settings.template_path)
    try:
        report = import_workbook(
            args.file,
            settings.database_path,
            template,
            default_region=settings.default_region,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(exc)
        return 1
    print(f"Кампания: {report.campaign_id}")
    print(f"Контактов: {len(report.contacts)}")
    print(f"Пропущено: {len(report.skipped)}")
    for row in report.skipped:
        print(f"  строка {row.row}: {row.reason} ({row.raw})")
    print(f"Конфликты имён: {len(report.conflicts)}")
    for item in report.conflicts:
        print(f"  {item.phone}: оставлено {item.kept!r}, пропущено {item.ignored!r}")
    print("Предпросмотр:")
    shown = report.previews[:5]
    for preview in shown:
        print("---")
        print(preview)
    extra = len(report.previews) - len(shown)
    if extra:
        print(f"--- и ещё {extra}")
    print("Импорт никого не отправляет.")
    print(f"ALLOWLIST сейчас: {len(settings.allowlist())}.")
    print(f"Дальше: python -m broadcast send --campaign {report.campaign_id}")
    return 0


def cmd_send(args) -> int:
    settings = Settings.from_env()
    require_configured(settings.waha_api_key, "WAHA_API_KEY")
    template = load_templates(settings.template_path)
    client = WahaClient(
        settings.waha_base_url,
        settings.waha_api_key,
        settings.waha_session,
        settings.waha_timeout,
    )
    ready = _session_ready(client)
    if ready is not True:
        print(f"Сессия не WORKING ({ready}). Отправка не начата, номера не помечены ошибкой.")
        print("Сначала: python -m broadcast session status")
        return 2
    try:
        report = send_campaign(
            settings.database_path,
            args.campaign,
            allowlist=parse_allowlist(settings.allowlist_raw, settings.default_region),
            template=template,
            client=client,
            delay_seconds=settings.send_delay_seconds,
            grace_seconds=settings.send_review_grace_seconds,
            jitter_seconds=settings.send_jitter_seconds,
            repeat=args.repeat,
        )
    except CampaignNotFound:
        print("Кампания не найдена.")
        return 1
    if report.paused:
        print("Отправка приостановлена. В стоп-листе есть @lid без номера:")
        for lid in report.unresolved:
            print(f"- {lid}")
        print("Сопоставьте его: python -m broadcast resolve-lid <lid> <телефон>")
        return 3
    if report.empty_allowlist:
        print("ALLOWLIST пуст. Отправка никому не выполняется.")
        return 3
    print(f"Принято WAHA: {report.accepted}")
    print(f"Нужна проверка: {report.needs_review}")
    print(f"Ошибка: {report.failed}")
    print(f"Вне списка: {report.skipped_allowlist}")
    print(f"Стоп-лист: {report.skipped_stop}")
    print(f"Уже есть в кампании: {report.skipped_existing}")
    print(f"Уже писали раньше (другая кампания): {report.skipped_contacted}")
    if report.recovered:
        print(f"Переведено в needs_review из sending: {report.recovered}")
    print("«Принято» ещё не значит «доставлено». Доставка ставится только по message.ack от DEVICE и выше.")
    if settings.telegram_bot_token and settings.telegram_chat_id:
        telegram = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
        if alert_send_problems(telegram, args.campaign, report):
            print("Алерт о проблемах отправки ушёл в Telegram.")
    return 0


def cmd_drip(args) -> int:
    settings = Settings.from_env()
    if args.action == "resume":
        return _cmd_resume(settings, args.cap)
    if not settings.drip_enabled:
        print("DRIP_ENABLED выключен. Ничего не отправлено.")
        return 0
    require_configured(settings.waha_api_key, "WAHA_API_KEY")
    template = load_templates(settings.template_path)
    client = WahaClient(
        settings.waha_base_url,
        settings.waha_api_key,
        settings.waha_session,
        settings.waha_timeout,
    )
    telegram = None
    if settings.telegram_bot_token and settings.telegram_chat_id:
        telegram = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
    report = run_drip(
        settings.database_path,
        _drip_config(settings),
        allowlist=settings.allowlist(),
        template=template,
        client=client,
        telegram=telegram,
    )
    print(_drip_line(report))
    if report.reported:
        print("Дневной отчёт ушёл в Telegram.")
    if report.action == "missing_campaign":
        return 1
    if report.action == "no_campaign":
        return 1
    return 0


def _cmd_resume(settings: Settings, cap: int | None = None) -> int:
    conn = connect(settings.database_path)
    try:
        cleared = resume_warmup(conn)
        if cleared and cap is not None:
            config = _drip_config(settings)
            today = datetime.now(ZoneInfo(config.timezone)).date()
            restart_curve(conn, start_day_for_cap(today, cap, config).isoformat())
        row = get_warmup(conn)
    finally:
        conn.close()
    if not cleared or row is None:
        print("Паузы не было.")
        return 0
    if cap is not None:
        print(f"Пауза снята. Рост продолжается с потолка {cap} в день.")
        return 0
    print(f"Пауза снята. Потолок не выше {row['cap_limit']}. День старта не сброшен.")
    return 0


def _drip_config(settings: Settings) -> DripConfig:
    return DripConfig(
        enabled=settings.drip_enabled,
        campaign_id=settings.drip_campaign,
        timezone=settings.drip_timezone,
        window_start=settings.drip_window_start,
        window_end=settings.drip_window_end,
        start_cap=settings.drip_start_cap,
        growth=settings.drip_growth,
        max_cap=settings.drip_max_cap,
        quiet_after=settings.drip_quiet_after,
        min_gap_seconds=settings.send_delay_seconds,
        fail_streak=settings.drip_fail_streak,
        weekends=settings.drip_weekends,
    )


def _drip_line(report: DripReport) -> str:
    labels = {
        "disabled": "DRIP_ENABLED выключен. Ничего не отправлено.",
        "no_campaign": "DRIP_CAMPAIGN пуст.",
        "missing_campaign": "Кампания не найдена.",
        "paused": f"Рассылка на паузе: {report.detail}",
        "outside": "Вне окна рассылки.",
        "waiting": f"Ждём следующий слот. Сегодня {report.sent_today} из {report.cap}.",
        "cap_reached": f"Дневной потолок выбран: {report.sent_today} из {report.cap}.",
        "sent": (
            f"Отправлено одно сообщение на {report.sent_phone}. "
            f"Сегодня {report.sent_today} из {report.cap}."
        ),
        "empty": "В кампании не осталось получателей.",
        "unresolved": f"В стоп-листе есть @lid без номера: {report.detail}",
        "failed": f"Сообщение на {report.sent_phone} не принято.",
        "needs_review": f"Сообщение на {report.sent_phone} требует проверки.",
        "stopped": "Номер в стоп-листе.",
        "session": f"Сессия не WORKING ({report.detail}). Отправка пропущена.",
    }
    return labels.get(report.action, report.action)


def cmd_remind(_args) -> int:
    settings = Settings.from_env()
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        print("Telegram не настроен: напоминать некуда.")
        return 1
    telegram = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
    report = run_reminders(
        settings.database_path,
        telegram,
        after_minutes=settings.remind_after_minutes,
        every_hours=settings.remind_every_hours,
        max_count=settings.remind_max,
    )
    if not report.due:
        print("Откликов без ответа нет.")
        return 0
    if not report.sent:
        print(f"Без ответа: {report.due}, но Telegram не принял напоминание.")
        return 1
    print(f"Напоминание ушло в Telegram: {report.due} без ответа.")
    return 0


def cmd_health(_args) -> int:
    settings = Settings.from_env()
    require_configured(settings.waha_api_key, "WAHA_API_KEY")
    client = WahaClient(
        settings.waha_base_url,
        settings.waha_api_key,
        settings.waha_session,
        settings.waha_timeout,
    )
    telegram = None
    if settings.telegram_bot_token and settings.telegram_chat_id:
        telegram = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
    code, summary = run_health(client, telegram, state_path_for(settings.database_path))
    print(summary)
    return code


def cmd_webhook(_args) -> int:
    settings = Settings.from_env()
    require_configured(settings.waha_api_key, "WAHA_API_KEY")
    require_configured(settings.webhook_secret, "WEBHOOK_SECRET")
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        print("Telegram не настроен: ответ Yes останется в базе со статусом pending.")
    client = WahaClient(
        settings.waha_base_url,
        settings.waha_api_key,
        settings.waha_session,
        settings.waha_timeout,
    )
    telegram = TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
    handler = make_handler(
        settings.database_path,
        settings.phrases_path,
        client,
        telegram,
        settings.waha_session,
        settings.webhook_secret,
    )
    serve(settings.webhook_host, settings.webhook_port, handler)
    return 0


def cmd_session(args) -> int:
    settings = Settings.from_env()
    require_configured(settings.waha_api_key, "WAHA_API_KEY")
    require_configured(settings.webhook_secret, "WEBHOOK_SECRET")
    client = WahaClient(
        settings.waha_base_url,
        settings.waha_api_key,
        settings.waha_session,
        settings.waha_timeout,
    )
    if args.action == "status":
        return _print_status(settings, client)
    target = None
    if args.action == "pair-code":
        target = normalize_phone(args.phone or "", settings.default_region)
        if not target:
            print("Для pair-code нужен --phone в международном виде, например --phone +33600000001")
            return 1
    try:
        wait_until_ready(client)
        session = ensure_session(client, settings.webhook_url, settings.webhook_secret)
        current = linked_phone(session)
        working = str(session.get("status") or "") == "WORKING"
        if working and not args.relink:
            if target and current and current != target:
                print(f"Сессия уже привязана к +{current}. Сменить номер: добавьте --relink.")
                return 1
            print(format_status(session, _stops(settings)))
            print("Сессия уже готова. Новый код не нужен.")
            return 0
        if args.relink:
            print("Отвязываю текущий номер" + (f" +{current}" if current else "") + "...")
            session = release_number(client)
        if target:
            session = pair_by_code(client, target)
        elif str(session.get("status") or "") != "WORKING":
            session = pair_session(client, settings.qr_path)
    except SessionError as exc:
        print(exc)
        return 1
    except (WahaAmbiguous, WahaRejected) as exc:
        print(f"WAHA: {exc}")
        return 1
    print(format_status(session, _stops(settings)))
    if str(session.get("status") or "") != "WORKING":
        return 1
    linked = linked_phone(session)
    if target and linked and linked != target:
        print(f"ВНИМАНИЕ: привязан +{linked}, а ожидался +{target}.")
    if args.relink:
        _reset_warmup(settings)
    print("Сессия готова к отправке.")
    return 0


def _reset_warmup(settings: Settings) -> None:
    conn = connect(settings.database_path)
    try:
        cleared = reset_warmup(conn)
    finally:
        conn.close()
    if cleared:
        print("Номер сменился: прогрев drip начнётся заново с DRIP_START_CAP.")


def _session_ready(client: WahaClient) -> bool | str:
    try:
        session = client.get_session() or {}
    except (WahaAmbiguous, WahaRejected) as exc:
        return f"WAHA: {exc}"
    status = str(session.get("status") or "").upper()
    return True if status == "WORKING" else (status or "неизвестен")


def cmd_stop_add(args) -> int:
    settings = Settings.from_env()
    phone = normalize_phone(args.phone, settings.default_region)
    if not phone:
        print("Номер не разобран. Нужен международный формат.")
        return 1
    conn = connect(settings.database_path)
    try:
        add_stop(conn, phone=phone, chat_id=None, reason="manual")
    finally:
        conn.close()
    print(f"+{phone} в стоп-листе. Ни send, ни drip ему больше не пишут.")
    return 0


def cmd_stop_remove(args) -> int:
    settings = Settings.from_env()
    phone = normalize_phone(args.phone, settings.default_region)
    if not phone:
        print("Номер не разобран. Нужен международный формат.")
        return 1
    conn = connect(settings.database_path)
    try:
        removed = remove_stop(conn, phone)
    finally:
        conn.close()
    if not removed:
        print(f"+{phone} в стоп-листе не было.")
        return 1
    print(f"+{phone} убран из стоп-листа.")
    return 0


def cmd_resolve(args) -> int:
    settings = Settings.from_env()
    phone = normalize_phone(args.phone, settings.default_region)
    if not phone:
        print("Номер не разобран. Нужен международный формат.")
        return 1
    try:
        chat_id = lid_chat_id(args.lid)
    except ValueError as exc:
        print(exc)
        return 1
    conn = connect(settings.database_path)
    try:
        found = resolve_lid(conn, chat_id, phone)
    finally:
        conn.close()
    if not found:
        print(f"{chat_id} нет в стоп-листе.")
        return 1
    print(f"{chat_id} сопоставлен с {phone}. Этот номер остаётся в стоп-листе.")
    return 0


def _print_status(settings: Settings, client: WahaClient) -> int:
    try:
        session = client.get_session()
    except (WahaAmbiguous, WahaRejected) as exc:
        print(f"WAHA: {exc}")
        session = None
    print(format_status(session, _stops(settings)))
    if session and session.get("status") == "WORKING":
        return 0
    return 1


def _stops(settings: Settings):
    conn = connect(settings.database_path)
    try:
        return list_stops(conn)
    finally:
        conn.close()
