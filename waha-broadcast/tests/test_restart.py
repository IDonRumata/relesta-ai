"""Перезагрузка сервера не останавливает рассылку навсегда; resume --cap продолжает рост."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from broadcast import cli
from broadcast.db import connect, get_warmup, mark_paused
from broadcast.drip import business_days_between, cap_on, start_day_for_cap
from tests.fakes import FakeTelegram, FakeWaha
from tests.test_drip import MONDAY, _campaign, _config, _tick


class DownWaha(FakeWaha):
    def get_session(self):
        raise ConnectionError("waha is still booting")


@pytest.mark.parametrize("status", ["", "STARTING", None])
def test_booting_gateway_skips_the_tick_and_recovers_alone(tmp_path, status):
    database = tmp_path / "b.db"
    _campaign(database)
    booting = DownWaha() if status is None else FakeWaha()
    if status is not None:
        booting.session_status = status
    telegram = FakeTelegram()
    assert _tick(database, booting, MONDAY, telegram=telegram).action == "session"
    assert booting.sent == [] and telegram.messages == []
    conn = connect(database)
    try:
        state = get_warmup(conn)
        assert state["paused"] == 0 and state["cap_limit"] is None
    finally:
        conn.close()
    assert _tick(database, FakeWaha(), MONDAY, telegram=telegram).action == "sent"


@pytest.mark.parametrize("cap", [3, 7, 30, 99])
def test_start_day_gives_the_requested_cap(cap):
    config = _config(max_cap=30)
    day = date(2026, 12, 22)
    start = start_day_for_cap(day, cap, config)
    assert cap_on(start.isoformat(), day, config, None) == min(cap, 30)
    assert business_days_between(start, day) >= 0


def test_resume_with_cap_continues_growth(tmp_path, monkeypatch):
    database = tmp_path / "b.db"
    _campaign(database)
    _tick(database, FakeWaha(), MONDAY)
    conn = connect(database)
    try:
        assert mark_paused(conn, "сессия недоступна", 4, session_ready=0)
    finally:
        conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(database))
    monkeypatch.setenv("DRIP_MAX_CAP", "30")
    assert cli.main(["drip", "resume", "--cap", "7"]) == 0
    conn = connect(database)
    try:
        state = get_warmup(conn)
    finally:
        conn.close()
    assert state["paused"] == 0 and state["cap_limit"] is None
    today = datetime.now(ZoneInfo("Asia/Dubai")).date()
    assert cap_on(state["started_on"], today, _config(max_cap=30), state["cap_limit"]) == 7
