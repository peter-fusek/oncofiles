# Disaster recovery

Production runs on a self-hosted server with a local SQLite database. The backup schedule, the restore steps, the hosts and the key locations are in the maintainer's private RUNBOOK, on purpose: this repository is public.

What the RUNBOOK covers:

- encrypted `restic` snapshots, local and off-site, and how long they are kept;
- how to restore the database, the encrypted local files and the environment;
- the last restore test.

What this repository covers:

- `docs/architecture/store_map.md`: where each kind of data is authoritative and what can be rebuilt from Google Drive;
- `src/oncofiles/pre_store.py`: the verified database copy made before a write job.

The earlier plan (Railway, Turso Cloud, Google Cloud Storage) and its scripts were removed in December 2026: none of those services is used any more. They remain in the git history.
