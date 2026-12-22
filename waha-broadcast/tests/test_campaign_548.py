"""Английский шаблон (RU поддерживается, но не поставляется), чистка имён и ответ «не актуально» для базы тёплых лидов ОАЭ."""

from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from broadcast.db import connect, count_stops_between, save_campaign
from broadcast.drip import DripConfig, business_days_between, cap_on, run_drip
from broadcast.phrases import classify_reply
from broadcast.template import clean_name, load_templates, pick_language, render_message
from broadcast.webhook import handle_event
from tests.fakes import FakeTelegram, FakeWaha
from tests.test_webhook import PHRASES, _accepted, _event

TEMPLATES = load_templates(Path(__file__).resolve().parents[1] / "templates" / "message.en.txt")
DUBAI = ZoneInfo("Asia/Dubai")


def test_only_english_template_is_shipped_and_everyone_gets_it():
    assert set(TEMPLATES) == {"en"}
    text = TEMPLATES["en"]
    assert "rental income or property value growth?" in text
    assert "I won't message you again" in text
    assert "{name}" not in text
    assert "relesta" not in text.casefold()
    assert "[" not in text, "в шаблоне остались квадратные скобки-заготовки"
    for name, phone in (("Полина", "971501111111"), ("Ekaterina", "79161234567"), ("Ravi", "971501111111")):
        text = render_message(TEMPLATES, name, phone)
        assert text.startswith("Hi👋\n")
        assert name not in text


def test_language_follows_name_hint_and_phone():
    assert pick_language("Полина", "971501111111") == "ru"
    assert pick_language("Ekaterina", "79161234567") == "ru"
    assert pick_language("Ravi", "971501111111") == "en"
    assert pick_language("Без имени (англоговорящий из ОАЭ)", "971501111111") == "en"
    assert pick_language("Без имени (русскоговорящий из Таиланда)", "66812345678") == "ru"
    assert pick_language("Без имени", "971501111111") == "en"


def test_placeholder_names_become_a_plain_greeting():
    for raw in ("Без имени", "Без имени (русскоговорящий из России)", "METROPOLITAN CHATBOT Unknown name", "  "):
        assert clean_name(raw) == ""
    assert clean_name("jeren") == "Jeren"
    assert clean_name("JOHNSON") == "Johnson"
    assert clean_name("Mohammed Al Ali") == "Mohammed Al Ali"
    both = {"en": "Hello, {name}!\n...", "ru": "Здравствуйте, {name}!\n..."}
    ru = render_message(both, "Без имени (русскоговорящий из России)", "79161234567")
    en = render_message(both, "Без имени (англоговорящий из ОАЭ)", "971501111111")
    assert ru.startswith("Здравствуйте!\n")
    assert en.startswith("Hello!\n")
    assert render_message(both, "Полина", "971501111111").startswith("Здравствуйте, Полина!")
    assert render_message(both, "Ravi", "971501111111").startswith("Hello, Ravi!")
    assert "{name}" not in ru + en


def test_not_relevant_replies():
    for text in ("Not relevant anymore", "No", "Нет", "Уже не актуально", "Already bought, thanks"):
        assert classify_reply(text, PHRASES) == "no", text
    # Новый текст просит «just let me know», поэтому отказы приходят свободной фразой.
    for text in ("I'm no longer interested", "I am not looking anymore", "Больше не интересует"):
        assert classify_reply(text, PHRASES) == "no", text
    for text in ("Rental income", "Property value growth", "Both"):
        assert classify_reply(text, PHRASES) == "other", text
    assert classify_reply("Please remove me", PHRASES) == "stop"
    for text in ("Yes, still relevant", "Да, актуально", "Актуально"):
        assert classify_reply(text, PHRASES) == "yes", text
    assert classify_reply("Stop writing me", PHRASES) == "stop"


def test_not_relevant_blocks_the_number_but_does_not_pause_drip(tmp_path):
    database = tmp_path / "b.db"
    _accepted(database, "camp", "971501111111", "Ravi", "971501111111@c.us", "out-1")
    conn = connect(database)
    try:
        save_campaign(conn, "camp2", [("971501234567", "Paul")])
    finally:
        conn.close()
    result = handle_event(
        database,
        _event("Not relevant anymore", "971501111111@c.us", "in-no"),
        phrases=PHRASES,
        client=FakeWaha(),
        telegram=FakeTelegram(),
        session_name="default",
    )
    assert result.action == "telegram_sent"
    conn = connect(database)
    try:
        row = conn.execute("SELECT reason FROM stop_list WHERE phone = '971501111111'").fetchone()
        assert row["reason"] == "declined"
        assert count_stops_between(conn, "2000-01-01", "2100-01-01") == 0
        assert count_stops_between(conn, "2000-01-01", "2100-01-01", reason="declined") == 1
    finally:
        conn.close()
    config = DripConfig(
        enabled=True, campaign_id="camp2", timezone="Asia/Dubai", window_start=time(0, 0),
        window_end=time(23, 59), start_cap=3, growth=1.18, max_cap=40, quiet_after=20, min_gap_seconds=0,
    )
    fake = FakeWaha()
    report = run_drip(
        database, config, allowlist=None, template=TEMPLATES, client=fake, telegram=FakeTelegram(),
        now=datetime.now(DUBAI).replace(hour=12) if datetime.now(DUBAI).weekday() < 5
        else datetime(2026, 12, 8, 12, tzinfo=DUBAI),
    )
    assert report.action == "sent", report


def test_cap_grows_on_weekdays_only():
    monday = date(2026, 12, 14)
    assert business_days_between(monday, date(2026, 12, 19)) == 5  # суббота
    assert business_days_between(monday, date(2026, 12, 21)) == 5  # понедельник
    assert business_days_between(monday, date(2026, 12, 28)) == 10
    config = DripConfig(
        enabled=True, campaign_id="c", timezone="Asia/Dubai", window_start=time(9), window_end=time(20),
        start_cap=3, growth=1.18, max_cap=40, quiet_after=20, min_gap_seconds=5,
    )
    friday = cap_on("2026-12-14", date(2026, 12, 18), config, None)
    next_monday = cap_on("2026-12-14", date(2026, 12, 21), config, None)
    assert next_monday - friday <= 2


def test_weekend_sending_when_enabled_but_cap_grows_on_weekdays_only(tmp_path):
    saturday_noon = datetime(2026, 12, 12, 12, 30, tzinfo=DUBAI)
    early = datetime(2026, 12, 12, 11, 30, tzinfo=DUBAI)
    base = dict(
        enabled=True, campaign_id="camp2", timezone="Asia/Dubai", window_start=time(12, 0),
        window_end=time(19, 0), start_cap=3, growth=1.18, max_cap=30, quiet_after=20, min_gap_seconds=0,
    )
    database = tmp_path / "b.db"
    conn = connect(database)
    try:
        save_campaign(conn, "camp2", [("971501234567", "Paul"), ("971501234568", "Ann")])
    finally:
        conn.close()
    off = run_drip(database, DripConfig(**base), allowlist=None, template=TEMPLATES, client=FakeWaha(),
                   telegram=FakeTelegram(), now=saturday_noon)
    assert off.action == "outside"
    weekend = DripConfig(**base, weekends=True)
    assert run_drip(database, weekend, allowlist=None, template=TEMPLATES, client=FakeWaha(),
                    telegram=FakeTelegram(), now=early).action == "outside"  # до 12:00 не шлём
    sent = run_drip(database, weekend, allowlist=None, template=TEMPLATES, client=FakeWaha(),
                    telegram=FakeTelegram(), now=saturday_noon)
    assert sent.action == "sent", sent
    friday = cap_on("2026-12-10", date(2026, 12, 11), weekend, None)
    assert cap_on("2026-12-10", date(2026, 12, 12), weekend, None) == friday
    assert cap_on("2026-12-10", date(2026, 12, 13), weekend, None) == friday
