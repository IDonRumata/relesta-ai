"""SQLite: контакты, кампании, доставки, стоп-лист и входящие ответы."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS contacts (
    phone TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campaigns (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campaign_contacts (
    campaign_id TEXT NOT NULL REFERENCES campaigns(id),
    phone TEXT NOT NULL REFERENCES contacts(phone),
    PRIMARY KEY (campaign_id, phone)
);

CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY,
    campaign_id TEXT NOT NULL REFERENCES campaigns(id),
    phone TEXT NOT NULL,
    chat_id TEXT,
    message_id TEXT,
    status TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (campaign_id, phone)
);

CREATE TABLE IF NOT EXISTS stop_list (
    id INTEGER PRIMARY KEY,
    phone TEXT,
    chat_id TEXT,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_stop_phone
    ON stop_list(phone) WHERE phone IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_stop_chat
    ON stop_list(chat_id) WHERE chat_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS inbound_messages (
    waha_id TEXT PRIMARY KEY,
    campaign_id TEXT,
    phone TEXT,
    chat_id TEXT,
    body TEXT NOT NULL,
    kind TEXT NOT NULL,
    telegram_status TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_deliveries_message ON deliveries(message_id);

CREATE TABLE IF NOT EXISTS warmup_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    started_on TEXT,
    paused INTEGER NOT NULL DEFAULT 0,
    pause_reason TEXT,
    cap_limit INTEGER,
    last_report_on TEXT,
    resumed_at TEXT,
    quiet_floor INTEGER,
    session_ready INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
"""


_now_override: datetime | None = None


def set_clock(moment: datetime | None) -> None:
    """Подмена часов для одного запуска. Вебхук и drip живут в разных процессах."""
    global _now_override
    _now_override = moment


def _moment() -> datetime:
    moment = _now_override or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).replace(microsecond=0)


def utcnow() -> str:
    return _moment().isoformat()


def connect(path: str | Path) -> sqlite3.Connection:
    database = Path(path)
    database.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(database, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


# Колонки, добавленные после первого запуска: старая база получает их через ALTER TABLE.
_ADDED_COLUMNS = {
    "inbound_messages": {
        "answered_at": "TEXT",
        "reminded_at": "TEXT",
        "reminder_count": "INTEGER NOT NULL DEFAULT 0",
    },
}

# Кто уже получил сообщение в любой кампании. Повторно таким не пишем.
CONTACTED_STATUSES = ("sending", "accepted", "delivered", "needs_review")


def _migrate(conn: sqlite3.Connection) -> None:
    for table, columns in _ADDED_COLUMNS.items():
        present = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for column, kind in columns.items():
            if column not in present:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
                except sqlite3.OperationalError as exc:
                    # Два процесса стартуют одновременно: второй увидит duplicate column.
                    if "duplicate column" not in str(exc):
                        raise


def contacted_elsewhere(conn: sqlite3.Connection, phone: str, campaign_id: str) -> bool:
    """Номеру уже писали в другой кампании (или сейчас пишут)."""
    row = conn.execute(
        f"""
        SELECT 1 FROM deliveries
        WHERE phone = ? AND campaign_id != ?
          AND status IN ({",".join("?" * len(CONTACTED_STATUSES))})
        LIMIT 1
        """,
        (phone, campaign_id, *CONTACTED_STATUSES),
    ).fetchone()
    return row is not None


def is_our_message(conn: sqlite3.Connection, message_id: str) -> bool:
    """Сообщение отправила сама рассылка, а не человек с телефона."""
    row = conn.execute("SELECT 1 FROM deliveries WHERE message_id = ? LIMIT 1", (message_id,)).fetchone()
    return row is not None


def mark_answered(conn: sqlite3.Connection, chat_id: str, phone: str | None) -> int:
    """Оператор ответил в этот чат вручную: напоминания по нему больше не нужны."""
    now = utcnow()
    phones = {phone} if phone else set()
    for row in conn.execute("SELECT DISTINCT phone FROM deliveries WHERE chat_id = ?", (chat_id,)):
        phones.add(row["phone"])
    phone_list = sorted(p for p in phones if p)
    marks = ",".join("?" * len(phone_list)) or "NULL"
    with transaction(conn):
        cursor = conn.execute(
            f"""
            UPDATE inbound_messages SET answered_at = ?
            WHERE answered_at IS NULL AND created_at <= ?
              AND (chat_id = ? OR phone IN ({marks}))
            """,
            (now, now, chat_id, *phone_list),
        )
        return cursor.rowcount


def due_reminders(
    conn: sqlite3.Connection,
    *,
    after_minutes: float,
    every_hours: float,
    max_count: int,
) -> list[sqlite3.Row]:
    """Отклики (yes/прочее) от получателей кампаний без ручного ответа.
    Кто потом написал Stop или «не актуально» — в стоп-листе, ему не напоминаем."""
    now = _moment()
    first_cut = (now - timedelta(minutes=after_minutes)).isoformat()
    repeat_cut = (now - timedelta(hours=every_hours)).isoformat()
    return list(
        conn.execute(
            """
            SELECT i.waha_id, i.campaign_id, i.phone, i.chat_id, i.body, i.kind,
                   i.created_at, i.reminder_count, c.name
            FROM inbound_messages i
            LEFT JOIN contacts c ON c.phone = i.phone
            WHERE i.campaign_id IS NOT NULL
              AND i.kind IN ('yes', 'other')
              AND i.answered_at IS NULL
              AND i.reminder_count < ?
              AND i.created_at <= ?
              AND (i.reminded_at IS NULL OR i.reminded_at <= ?)
              AND NOT EXISTS (
                    SELECT 1 FROM stop_list s
                    WHERE (i.phone IS NOT NULL AND s.phone = i.phone)
                       OR (s.chat_id IS NOT NULL AND s.chat_id = i.chat_id)
              )
            ORDER BY i.created_at
            """,
            (max_count, first_cut, repeat_cut),
        )
    )


def mark_reminded(conn: sqlite3.Connection, waha_ids: list[str]) -> None:
    if not waha_ids:
        return
    now = utcnow()
    with transaction(conn):
        conn.executemany(
            """
            UPDATE inbound_messages
            SET reminded_at = ?, reminder_count = reminder_count + 1
            WHERE waha_id = ?
            """,
            [(now, waha_id) for waha_id in waha_ids],
        )


def recent_drip_outcomes(conn: sqlite3.Connection, campaign_id: str, limit: int) -> list[str]:
    """Статусы последних попыток (новые первыми). not_on_whatsapp — не сбой WhatsApp, пропускаем."""
    rows = conn.execute(
        """
        SELECT status FROM deliveries
        WHERE campaign_id = ? AND status != 'sending'
          AND NOT (status = 'failed' AND error = 'not_on_whatsapp')
        ORDER BY updated_at DESC, id DESC
        LIMIT ?
        """,
        (campaign_id, limit),
    )
    return [row["status"] for row in rows]


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def save_campaign(conn: sqlite3.Connection, campaign_id: str, contacts: list[tuple[str, str]]) -> None:
    now = utcnow()
    with transaction(conn):
        conn.execute(
            "INSERT INTO campaigns (id, created_at) VALUES (?, ?)",
            (campaign_id, now),
        )
        for phone, name in contacts:
            _upsert_contact(conn, phone, name, now)
            conn.execute(
                "INSERT INTO campaign_contacts (campaign_id, phone) VALUES (?, ?)",
                (campaign_id, phone),
            )


def _upsert_contact(conn: sqlite3.Connection, phone: str, name: str, now: str) -> None:
    row = conn.execute("SELECT name FROM contacts WHERE phone = ?", (phone,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO contacts (phone, name, updated_at) VALUES (?, ?, ?)",
            (phone, name, now),
        )
        return
    if name and not row["name"]:
        conn.execute(
            "UPDATE contacts SET name = ?, updated_at = ? WHERE phone = ?",
            (name, now, phone),
        )


def contact_name(conn: sqlite3.Connection, phone: str) -> str | None:
    row = conn.execute("SELECT name FROM contacts WHERE phone = ?", (phone,)).fetchone()
    if row is None:
        return None
    return row["name"]


def campaign_exists(conn: sqlite3.Connection, campaign_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
    return row is not None


def campaign_recipients(conn: sqlite3.Connection, campaign_id: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT c.phone, c.name
            FROM campaign_contacts cc
            JOIN contacts c ON c.phone = cc.phone
            WHERE cc.campaign_id = ?
            ORDER BY cc.rowid
            """,
            (campaign_id,),
        )
    )


def recover_stuck(conn: sqlite3.Connection, campaign_id: str, grace_seconds: float) -> int:
    # Те же часы и тот же формат, что у updated_at: строки сравниваются корректно.
    cutoff = (_moment() - timedelta(seconds=grace_seconds)).isoformat()
    now = utcnow()
    with transaction(conn):
        cursor = conn.execute(
            """
            UPDATE deliveries
            SET status = 'needs_review',
                error = 'no response saved',
                updated_at = ?
            WHERE campaign_id = ?
              AND status = 'sending'
              AND updated_at <= ?
            """,
            (now, campaign_id, cutoff),
        )
        return cursor.rowcount


def claim_send(conn: sqlite3.Connection, campaign_id: str, phone: str) -> str:
    """Вернуть send, если эта пара ещё не ушла и не ждёт проверки."""
    now = utcnow()
    with transaction(conn):
        row = conn.execute(
            "SELECT status, error FROM deliveries WHERE campaign_id = ? AND phone = ?",
            (campaign_id, phone),
        ).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO deliveries
                    (campaign_id, phone, status, created_at, updated_at)
                VALUES (?, ?, 'sending', ?, ?)
                """,
                (campaign_id, phone, now, now),
            )
            return "send"
        if row["status"] == "failed" and row["error"] != "stopped":
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'sending', error = NULL, message_id = NULL,
                    created_at = ?, updated_at = ?
                WHERE campaign_id = ? AND phone = ?
                """,
                (now, now, campaign_id, phone),
            )
            return "send"
        return "skip"


def finish_send(
    conn: sqlite3.Connection,
    campaign_id: str,
    phone: str,
    *,
    status: str,
    chat_id: str | None = None,
    message_id: str | None = None,
    error: str | None = None,
) -> bool:
    now = utcnow()
    with transaction(conn):
        cursor = conn.execute(
            """
            UPDATE deliveries
            SET status = ?, chat_id = COALESCE(?, chat_id), message_id = ?,
                error = ?, updated_at = ?
            WHERE campaign_id = ? AND phone = ? AND status = 'sending'
            """,
            (status, chat_id, message_id, error, now, campaign_id, phone),
        )
        return cursor.rowcount == 1


def unresolved_lids(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        """
        SELECT chat_id FROM stop_list
        WHERE phone IS NULL AND chat_id LIKE '%@lid'
        ORDER BY chat_id
        """
    )
    return [row["chat_id"] for row in rows]


def is_stopped(conn: sqlite3.Connection, phone: str | None, chat_id: str | None) -> bool:
    if phone:
        row = conn.execute("SELECT 1 FROM stop_list WHERE phone = ?", (phone,)).fetchone()
        if row is not None:
            return True
    if chat_id:
        row = conn.execute("SELECT 1 FROM stop_list WHERE chat_id = ?", (chat_id,)).fetchone()
        if row is not None:
            return True
    return False


def add_stop(
    conn: sqlite3.Connection,
    *,
    phone: str | None,
    chat_id: str | None,
    reason: str,
) -> None:
    if not phone and not chat_id:
        return
    now = utcnow()
    with transaction(conn):
        by_phone = None
        by_chat = None
        if phone:
            by_phone = conn.execute("SELECT id, chat_id FROM stop_list WHERE phone = ?", (phone,)).fetchone()
        if chat_id:
            by_chat = conn.execute("SELECT id, phone FROM stop_list WHERE chat_id = ?", (chat_id,)).fetchone()
        if by_phone is not None:
            if chat_id and not by_phone["chat_id"]:
                conn.execute("UPDATE stop_list SET chat_id = ? WHERE id = ?", (chat_id, by_phone["id"]))
            return
        if by_chat is not None:
            if phone and not by_chat["phone"]:
                conn.execute("UPDATE stop_list SET phone = ? WHERE id = ?", (phone, by_chat["id"]))
            return
        conn.execute(
            "INSERT INTO stop_list (phone, chat_id, reason, created_at) VALUES (?, ?, ?, ?)",
            (phone, chat_id, reason, now),
        )


def remove_stop(conn: sqlite3.Connection, phone: str) -> int:
    """Убрать номер из стоп-листа (вместе с его @lid). Только по прямой просьбе владельца номера."""
    with transaction(conn):
        cursor = conn.execute("DELETE FROM stop_list WHERE phone = ?", (phone,))
        return cursor.rowcount


def list_stops(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT phone, chat_id, reason, created_at FROM stop_list ORDER BY id"))


def resolve_lid(conn: sqlite3.Connection, chat_id: str, phone: str) -> bool:
    with transaction(conn):
        row = conn.execute("SELECT id FROM stop_list WHERE chat_id = ?", (chat_id,)).fetchone()
        if row is None:
            return False
        other = conn.execute(
            "SELECT id, chat_id FROM stop_list WHERE phone = ? AND id != ?",
            (phone, row["id"]),
        ).fetchone()
        if other is not None:
            conn.execute("DELETE FROM stop_list WHERE id = ?", (row["id"],))
            if not other["chat_id"]:
                conn.execute("UPDATE stop_list SET chat_id = ? WHERE id = ?", (chat_id, other["id"]))
            return True
        conn.execute("UPDATE stop_list SET phone = ? WHERE id = ?", (phone, row["id"]))
        return True


def record_inbound(
    conn: sqlite3.Connection,
    *,
    waha_id: str,
    campaign_id: str | None,
    phone: str | None,
    chat_id: str,
    body: str,
    kind: str,
    telegram_status: str,
) -> bool:
    now = utcnow()
    try:
        with transaction(conn):
            conn.execute(
                """
                INSERT INTO inbound_messages
                    (waha_id, campaign_id, phone, chat_id, body, kind, telegram_status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (waha_id, campaign_id, phone, chat_id, body, kind, telegram_status, now),
            )
    except sqlite3.IntegrityError:
        return False
    return True


def mark_telegram_sent(conn: sqlite3.Connection, waha_id: str) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE inbound_messages SET telegram_status = 'sent' WHERE waha_id = ? AND telegram_status = 'pending'",
            (waha_id,),
        )


def match_recipient(conn: sqlite3.Connection, phone: str | None, chat_id: str | None) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT d.campaign_id, d.phone, d.chat_id, d.status, c.name
        FROM deliveries d
        JOIN contacts c ON c.phone = d.phone
        WHERE d.status IN ('sending', 'accepted', 'delivered', 'needs_review')
          AND (
                (? IS NOT NULL AND d.phone = ?)
             OR (? IS NOT NULL AND d.chat_id = ?)
          )
        ORDER BY d.updated_at DESC
        LIMIT 1
        """,
        (phone, phone, chat_id, chat_id),
    ).fetchone()


def apply_ack(conn: sqlite3.Connection, message_id: str, ack: int) -> str | None:
    if not message_id or ack < 2:
        return None
    now = utcnow()
    with transaction(conn):
        cursor = conn.execute(
            """
            UPDATE deliveries
            SET status = 'delivered', updated_at = ?
            WHERE message_id = ? AND status IN ('accepted', 'sending')
            """,
            (now, message_id),
        )
        if cursor.rowcount:
            return "delivered"
    return None


def delivery_row(conn: sqlite3.Connection, campaign_id: str, phone: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM deliveries WHERE campaign_id = ? AND phone = ?",
        (campaign_id, phone),
    ).fetchone()


def get_warmup(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM warmup_state WHERE id = 1").fetchone()


def ensure_warmup(conn: sqlite3.Connection, today_iso: str, weekday: bool) -> sqlite3.Row:
    """Одна строка прогрева. Дата старта ставится в первый будний день, не в выходной."""
    row = get_warmup(conn)
    now = utcnow()
    if row is None:
        started = today_iso if weekday else None
        with transaction(conn):
            conn.execute(
                """
                INSERT INTO warmup_state
                    (id, started_on, paused, session_ready, updated_at)
                VALUES (1, ?, 0, 1, ?)
                """,
                (started, now),
            )
        return get_warmup(conn)
    if row["started_on"] is None and weekday:
        with transaction(conn):
            conn.execute(
                """
                UPDATE warmup_state
                SET started_on = ?, updated_at = ?
                WHERE id = 1 AND started_on IS NULL
                """,
                (today_iso, now),
            )
        return get_warmup(conn)
    return row


def mark_paused(
    conn: sqlite3.Connection,
    reason: str,
    cap_limit: int,
    *,
    quiet_floor: int | None = None,
    session_ready: int | None = None,
) -> bool:
    now = utcnow()
    with transaction(conn):
        if quiet_floor is None and session_ready is None:
            cursor = conn.execute(
                """
                UPDATE warmup_state
                SET paused = 1, pause_reason = ?, cap_limit = ?, updated_at = ?
                WHERE id = 1 AND paused = 0
                """,
                (reason, cap_limit, now),
            )
        else:
            cursor = conn.execute(
                """
                UPDATE warmup_state
                SET paused = 1,
                    pause_reason = ?,
                    cap_limit = ?,
                    quiet_floor = COALESCE(?, quiet_floor),
                    session_ready = COALESCE(?, session_ready),
                    updated_at = ?
                WHERE id = 1 AND paused = 0
                """,
                (reason, cap_limit, quiet_floor, session_ready, now),
            )
        return cursor.rowcount == 1


def set_session_ready(conn: sqlite3.Connection, ready: int) -> None:
    now = utcnow()
    with transaction(conn):
        conn.execute(
            "UPDATE warmup_state SET session_ready = ?, updated_at = ? WHERE id = 1",
            (1 if ready else 0, now),
        )


def resume_warmup(conn: sqlite3.Connection) -> bool:
    """Снять паузу. Потолок и день старта не возвращаются к началу кривой."""
    now = utcnow()
    with transaction(conn):
        cursor = conn.execute(
            """
            UPDATE warmup_state
            SET paused = 0,
                pause_reason = NULL,
                resumed_at = ?,
                session_ready = 0,
                updated_at = ?
            WHERE id = 1 AND paused = 1
            """,
            (now, now),
        )
        return cursor.rowcount == 1


def restart_curve(conn: sqlite3.Connection, started_on: str) -> None:
    """Продолжить рост с нового дня старта и снять сниженный предел."""
    with transaction(conn):
        conn.execute(
            "UPDATE warmup_state SET started_on = ?, cap_limit = NULL, updated_at = ? WHERE id = 1",
            (started_on, utcnow()),
        )


def reset_warmup(conn: sqlite3.Connection) -> bool:
    """Новый номер — новый прогрев: потолок снова с DRIP_START_CAP. Стоп-лист не трогаем."""
    with transaction(conn):
        cursor = conn.execute("DELETE FROM warmup_state WHERE id = 1")
        return cursor.rowcount == 1


def mark_warmup_reported(conn: sqlite3.Connection, day_iso: str) -> None:
    now = utcnow()
    with transaction(conn):
        conn.execute(
            "UPDATE warmup_state SET last_report_on = ?, updated_at = ? WHERE id = 1",
            (day_iso, now),
        )


def count_sent_between(conn: sqlite3.Connection, campaign_id: str, start_iso: str, end_iso: str) -> int:
    row = conn.execute(
        """
        SELECT COUNT(*) AS n FROM deliveries
        WHERE campaign_id = ?
          AND message_id IS NOT NULL AND message_id != ''
          AND created_at >= ? AND created_at < ?
        """,
        (campaign_id, start_iso, end_iso),
    ).fetchone()
    return int(row["n"])


def count_accepted_since(conn: sqlite3.Connection, campaign_id: str, start_iso: str) -> int:
    row = conn.execute(
        """
        SELECT COUNT(*) AS n FROM deliveries
        WHERE campaign_id = ?
          AND status IN ('accepted', 'delivered')
          AND message_id IS NOT NULL AND message_id != ''
          AND created_at >= ?
        """,
        (campaign_id, start_iso),
    ).fetchone()
    return int(row["n"])


def count_replies_between(
    conn: sqlite3.Connection,
    campaign_id: str,
    start_iso: str,
    end_iso: str | None = None,
) -> int:
    if end_iso is None:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n FROM inbound_messages
            WHERE campaign_id = ? AND kind != 'stop' AND created_at >= ?
            """,
            (campaign_id, start_iso),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n FROM inbound_messages
            WHERE campaign_id = ? AND kind != 'stop'
              AND created_at >= ? AND created_at < ?
            """,
            (campaign_id, start_iso, end_iso),
        ).fetchone()
    return int(row["n"])


def count_stops_between(
    conn: sqlite3.Connection,
    start_iso: str,
    end_iso: str,
    reason: str = "stop",
) -> int:
    """Отказы за период. По умолчанию только Stop: «не актуально» паузу не ставит."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS n FROM stop_list
        WHERE reason = ? AND created_at >= ? AND created_at < ?
        """,
        (reason, start_iso, end_iso),
    ).fetchone()
    return int(row["n"])


def last_sent_at(conn: sqlite3.Connection, campaign_id: str) -> str | None:
    row = conn.execute(
        """
        SELECT MAX(created_at) AS t FROM deliveries
        WHERE campaign_id = ? AND message_id IS NOT NULL AND message_id != ''
        """,
        (campaign_id,),
    ).fetchone()
    if row is None or not row["t"]:
        return None
    return row["t"]


def drip_candidates(conn: sqlite3.Connection, campaign_id: str, today_start_iso: str) -> list[sqlite3.Row]:
    """Ещё не принятые WAHA. not_on_whatsapp и сегодняшний failed повторно не берём."""
    return list(
        conn.execute(
            """
            SELECT c.phone, c.name
            FROM campaign_contacts cc
            JOIN contacts c ON c.phone = cc.phone
            WHERE cc.campaign_id = ?
              AND NOT EXISTS (
                    SELECT 1 FROM stop_list s WHERE s.phone = c.phone
              )
              AND NOT EXISTS (
                    SELECT 1 FROM deliveries d
                    WHERE d.campaign_id = cc.campaign_id
                      AND d.phone = c.phone
                      AND (
                            d.status IN ('sending', 'accepted', 'delivered', 'needs_review')
                         OR (d.status = 'failed' AND d.error = 'not_on_whatsapp')
                         OR (d.status = 'failed' AND d.updated_at >= ?)
                      )
              )
              AND NOT EXISTS (
                    SELECT 1 FROM deliveries o
                    WHERE o.phone = c.phone
                      AND o.campaign_id != cc.campaign_id
                      AND o.status IN ('sending', 'accepted', 'delivered', 'needs_review')
              )
            ORDER BY cc.rowid
            """,
            (campaign_id, today_start_iso),
        )
    )
