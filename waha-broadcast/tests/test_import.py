from pathlib import Path

from openpyxl import Workbook

from broadcast.db import connect
from broadcast.importer import import_workbook
from broadcast.template import load_template

TEMPLATE = load_template(Path(__file__).resolve().parents[1] / "templates" / "message.en.txt")


def _workbook(path, rows):
    book = Workbook()
    sheet = book.active
    sheet.append(["Lead Name", "Phone"])
    for row in rows:
        sheet.append(list(row))
    book.save(path)
    book.close()


def test_lead_name_number_and_plus_string_collapse_to_one_contact(tmp_path):
    source = tmp_path / "leads.xlsx"
    _workbook(
        source,
        [
            ("Amina Karim", 971501234567),
            (None, "+971501234567"),
            ("Nobody", "abc"),
        ],
    )
    report = import_workbook(source, tmp_path / "broadcast.db", TEMPLATE)
    assert report.contacts == [("971501234567", "Amina Karim")]
    assert len(report.skipped) == 1
    assert report.conflicts == []
    assert report.previews[0].startswith("Hi👋\n")

    conn = connect(tmp_path / "broadcast.db")
    try:
        deliveries = conn.execute("SELECT COUNT(*) AS n FROM deliveries").fetchone()["n"]
        stored = conn.execute("SELECT name FROM contacts").fetchone()["name"]
    finally:
        conn.close()
    assert deliveries == 0
    assert stored == "Amina Karim"


def test_two_names_keep_the_first(tmp_path):
    source = tmp_path / "leads.xlsx"
    _workbook(
        source,
        [
            ("Amina Karim", 971501234567),
            ("Other Person", "+971501234567"),
        ],
    )
    report = import_workbook(source, tmp_path / "broadcast.db", TEMPLATE)
    assert report.contacts == [("971501234567", "Amina Karim")]
    assert len(report.conflicts) == 1
    assert report.conflicts[0].kept == "Amina Karim"
    assert report.conflicts[0].ignored == "Other Person"
