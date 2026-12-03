-- #1102: a person's decision on a lesion link across imaging examinations.
-- Links themselves are computed at read time (oncofiles.lesion_links: machine
-- links where the identity is printed, candidates otherwise); only the
-- confirm / reject decision is stored, so it wins over the rule. A new
-- decision on the same link soft-deletes the previous row (deleted_at,
-- deleted_by); nothing is ever deleted (#734). Additive only, no backfill.
--
--   link_uuid:            the link id (UUIDv5 over the patient and the two
--                         lesions' printed identity), stable across re-extraction.
--   earlier_key /
--   later_key:            the two lesions' printed identity (examination key,
--                         label, organ, segment, side; oncofiles.lesion_links.
--                         lesion_key). A confirmed link is rebuilt from them
--                         while both lesions exist, also when the rule no longer
--                         proposes the pair; no match = an orphaned review.
--   earlier_fact_uuid /
--   later_fact_uuid:      the stable fact ids of the two lesion rows at the time
--                         of the decision (audit; llm-clinical rows get new ids
--                         when re-extracted, the link id does not change).
--   earlier_document_id /
--   later_document_id:    their source documents (both of this patient).
--   decision:             confirmed | rejected.
--   proposed_as:          machine | candidate (what the rule had proposed).
--   match_reason:         the rule's match code (lesion_links.MATCH_REASONS).
--   decided_by:           keyed caller hash or credential kind, never an e-mail.
CREATE TABLE IF NOT EXISTS lesion_link_reviews (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id          TEXT    NOT NULL REFERENCES patients(patient_id),
    link_uuid           TEXT    NOT NULL,
    earlier_key         TEXT    NOT NULL,
    later_key           TEXT    NOT NULL,
    earlier_fact_uuid   TEXT,
    later_fact_uuid     TEXT,
    earlier_document_id INTEGER NOT NULL REFERENCES documents(id),
    later_document_id   INTEGER NOT NULL REFERENCES documents(id),
    decision            TEXT    NOT NULL CHECK (decision IN ('confirmed', 'rejected')),
    proposed_as         TEXT    NOT NULL CHECK (proposed_as IN ('machine', 'candidate')),
    match_reason        TEXT,
    decided_by          TEXT    NOT NULL,
    created_at          TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    deleted_at          TEXT,
    deleted_by          TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_lesion_link_reviews_active
    ON lesion_link_reviews(patient_id, link_uuid) WHERE deleted_at IS NULL;
