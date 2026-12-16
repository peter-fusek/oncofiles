"""Migration 136 rebuilds outreach_leads / outreach_messages (new CHECK values).

Lock: rows built on the pre-136 schema keep their ids, every message's lead_id
and every event's lead_id / message_id still name the same rows, indexes are
back, and a new insert gets an id above the old maximum (and above an
AUTOINCREMENT counter that was ahead of it). Invented values only.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
TARGET = "136_outreach_vocabulary"
PID = "00000000-0000-4000-8000-000000000001"
# ids with gaps on purpose: a copy without ids would renumber them
LEAD_A = 4
LEAD_B = 9
MSG_A = 7
MSG_B = 12


def _apply(conn: sqlite3.Connection, *, before: bool) -> None:
    for f in sorted(MIGRATIONS.glob("*.sql")):
        if (f.stem < TARGET) == before and (before or f.stem == TARGET):
            conn.executescript(f.read_text())


def _lead(conn, lead_id, name):
    conn.execute(
        "INSERT INTO outreach_leads (id, patient_id, institution, lead_type, stage, "
        "updated_by, updated_via) VALUES (?, ?, ?, 'expert', 'candidate', 'h', 'agent')",
        (lead_id, PID, name),
    )


def _msg(conn, msg_id, lead_id, ext):
    conn.execute(
        "INSERT INTO outreach_messages (id, patient_id, lead_id, external_id, message_date, "
        "direction, created_by, created_via) VALUES (?, ?, ?, ?, '2031-01-02', 'sent', 'h', "
        "'agent')",
        (msg_id, PID, lead_id, ext),
    )


def test_rebuild_keeps_ids_links_indexes_and_sequence():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    _apply(conn, before=True)
    assert conn.execute("SELECT 1 FROM patients WHERE patient_id = ?", (PID,)).fetchone()
    _lead(conn, LEAD_A, "Invented Centre Four")
    _lead(conn, LEAD_B, "Invented Centre Nine")
    _msg(conn, MSG_A, LEAD_B, "K-07")
    _msg(conn, MSG_B, LEAD_A, "K-12")
    conn.execute(
        "INSERT INTO outreach_events (patient_id, lead_id, message_id, action, actor, "
        "actor_hash) VALUES (?, ?, ?, 'message_added', 'agent', 'h')",
        (PID, LEAD_B, MSG_A),
    )
    # the lead counter is ahead of max(id) (a row that once took id 15)
    conn.execute("UPDATE sqlite_sequence SET seq = 15 WHERE name = 'outreach_leads'")
    conn.commit()
    indexes_before = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('index', 'trigger') "
            "AND tbl_name IN ('outreach_leads', 'outreach_messages') AND sql IS NOT NULL"
        )
    }

    _apply(conn, before=False)

    leads = {r["id"]: r["institution"] for r in conn.execute("SELECT * FROM outreach_leads")}
    assert leads == {LEAD_A: "Invented Centre Four", LEAD_B: "Invented Centre Nine"}
    msgs = {r["id"]: (r["lead_id"], r["external_id"])
            for r in conn.execute("SELECT * FROM outreach_messages")}  # fmt: skip
    expected = {MSG_A: (LEAD_B, "K-07"), MSG_B: (LEAD_A, "K-12")}
    assert msgs == expected
    event = conn.execute("SELECT lead_id, message_id FROM outreach_events").fetchone()
    assert event["lead_id"] == LEAD_B
    assert event["message_id"] == MSG_A
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    indexes_after = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('index', 'trigger') "
            "AND tbl_name IN ('outreach_leads', 'outreach_messages') AND sql IS NOT NULL"
        )
    }
    assert indexes_after == indexes_before
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '%v136%'").fetchall()
    # new rows continue above the old counter / max, with the new values allowed
    cur = conn.execute(
        "INSERT INTO outreach_leads (patient_id, institution, lead_type, stage, channel, "
        "updated_by, updated_via) VALUES (?, 'Invented Board', 'tumor_board', 'candidate', "
        "'linkedin', 'h', 'agent')",
        (PID,),
    )
    assert cur.lastrowid == 16
    cur = conn.execute(
        "INSERT INTO outreach_messages (patient_id, lead_id, message_date, direction, channel, "
        "created_by, created_via) VALUES (?, 16, '2031-01-03', 'received', 'linkedin', 'h', "
        "'agent')",
        (PID,),
    )
    assert cur.lastrowid == 13
