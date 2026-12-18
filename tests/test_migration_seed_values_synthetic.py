"""Lock: rows the migration chain seeds into a fresh database hold only invented values.

Old migrations once seeded personal values (a display name, caregiver addresses, a
date of birth in a patient context). They were replaced with invented ones; this test
keeps a fresh database free of them. Production data is unaffected: migrations are
tracked by file name in ``schema_migrations``, so an edited, already-applied file never
runs again.
"""

import json
import re

from oncofiles.database import Database

_ADDRESS = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+)")


async def _rows(db: Database, sql: str) -> list[dict]:
    async with db.db.execute(sql) as cursor:
        return [dict(r) for r in await cursor.fetchall()]


async def test_fresh_database_seeds_only_invented_values(db: Database):
    patients = await _rows(db, "SELECT display_name, caregiver_email FROM patients")
    contexts = await _rows(db, "SELECT context_json FROM patient_context")
    assert patients, "the migration chain seeds the primary test patient"

    for row in patients:
        for domain in _ADDRESS.findall(row["caregiver_email"] or ""):
            assert domain == "example.test"
        assert (row["display_name"] or "").startswith(("Example", "Patient", "Test"))

    for row in contexts:
        text = row["context_json"] or ""
        for domain in _ADDRESS.findall(text):
            assert domain == "example.test"
        ctx = json.loads(text) if text else {}
        dob = ctx.get("date_of_birth") or ""
        if dob:
            assert int(dob[:4]) >= 2027


def test_migration_files_carry_no_birth_date_before_2027_in_seeded_context():
    from oncofiles.database._base import MIGRATIONS_DIR

    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        text = path.read_text()
        for match in re.finditer(r'"date_of_birth":"([^"]*)"', text):
            year = match.group(1)[:4]
            assert not year.isdigit() or int(year) >= 2027, path.name
        for domain in _ADDRESS.findall(text):
            # The only address-like strings allowed in migrations are invented
            # ones or the welcome@ inbound mailbox name in comments.
            assert domain == "example.test", path.name
