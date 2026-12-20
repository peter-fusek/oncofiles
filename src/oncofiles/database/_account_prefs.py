"""Account language preferences (migration 119): one row per account.

Keyed only by ``account_hash`` (a keyed hash of the canonical e-mail, see
:func:`oncofiles.secrets_keys.account_pref_hash`); no address, no patient.
Nothing is ever deleted (#734).
"""

from __future__ import annotations

from ._base import DatabaseBase

ACCOUNT_LANGS = ("sk", "en")
LANG_SOURCES = ("domain", "accept_language", "explicit")
_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"


def _check(lang: str, source: str) -> None:
    if lang not in ACCOUNT_LANGS:
        raise ValueError(f"unknown language: {lang!r}")
    if source not in LANG_SOURCES:
        raise ValueError(f"unknown language source: {source!r}")


class AccountPrefsMixin(DatabaseBase):
    async def get_account_pref(self, account_hash: str) -> dict | None:
        """``{lang, lang_source, updated_at, is_lifecycle_mail_opted_out,
        lifecycle_mail_opt_out_at}`` of one account, or None."""
        if not account_hash:
            return None
        async with self.db.execute(
            "SELECT lang, lang_source, updated_at, is_lifecycle_mail_opted_out, "
            "lifecycle_mail_opt_out_at, is_tips_opted_in, tips_opt_in_at "
            "FROM account_preferences WHERE account_hash = ?",
            (account_hash,),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def set_account_pref(
        self, account_hash: str, lang: str, source: str, *, only_if_missing: bool = False
    ) -> bool:
        """Store the account's language. ``only_if_missing`` (the initial
        guess) never touches an existing row. True when a row was written."""
        _check(lang, source)
        if not account_hash:
            return False
        if only_if_missing:
            sql = (
                "INSERT INTO account_preferences (account_hash, lang, lang_source) "
                "VALUES (?, ?, ?) ON CONFLICT (account_hash) DO NOTHING"
            )
        else:
            sql = (
                "INSERT INTO account_preferences (account_hash, lang, lang_source) "
                "VALUES (?, ?, ?) ON CONFLICT (account_hash) DO UPDATE SET "
                f"lang = excluded.lang, lang_source = excluded.lang_source, updated_at = {_NOW}"
            )
        async with self.db.execute(sql, (account_hash, lang, source)) as cursor:
            written = cursor.rowcount > 0
        await self.db.commit()
        return written

    async def set_lifecycle_mail_opt_out(self, account_hash: str, opted_out: bool) -> bool:
        """#1136 phase 2: turn the account's lifecycle mails off (True) or on.
        Only an existing row is changed (the caller stores the account's
        language first); True when a row was updated."""
        if not account_hash:
            return False
        async with self.db.execute(
            "UPDATE account_preferences SET is_lifecycle_mail_opted_out = ?, "
            f"lifecycle_mail_opt_out_at = {_NOW}, updated_at = {_NOW} WHERE account_hash = ?",
            (1 if opted_out else 0, account_hash),
        ) as cursor:
            written = cursor.rowcount > 0
        await self.db.commit()
        return written

    async def set_tips_opt_in(self, account_hash: str, opted_in: bool) -> bool:
        """#1136 tips series: the account's opt-in (True) or out. Only an
        existing row is changed; True when a row was updated."""
        if not account_hash:
            return False
        async with self.db.execute(
            "UPDATE account_preferences SET is_tips_opted_in = ?, "
            f"tips_opt_in_at = {_NOW}, updated_at = {_NOW} WHERE account_hash = ?",
            (1 if opted_in else 0, account_hash),
        ) as cursor:
            written = cursor.rowcount > 0
        await self.db.commit()
        return written
