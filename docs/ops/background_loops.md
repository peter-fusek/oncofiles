# Background loops reference

A reference of the lifespan loops that run with ``SYNC_ENABLED=false`` (the
APScheduler jobs do not run in production). The code is the source of truth:
``scheduled_jobs.CATALOGUE``, ``BACKGROUND_LOOP_JOBS`` / ``INTERVAL_LOOPS``,
``interval_job.py``, and each loop module (``erase_retention.py``,
``holding_loops.py``, ``inbound_loop.py``, ``access_log_loop.py``,
``oauth_cleanup_loop.py``, ``memory_check_loop.py``, ``chat_retention.py``,
``auto_extract_loop.py``, adoption retention and digest).

If this page and the code disagree, the code is right and this page needs a
fix.

## Loop table

| Job ID | Interval / UTC slot | Semaphore | Switch (default) | ``job_dryrun`` subcommand | Telemetry |
|---|---|---|---|---|---|
| ``pre_store_erase_retention`` | daily 04:35 UTC | yes | — (always runs) | none | ``/readiness.jobs.pre_store_erase_retention`` |
| ``holding_move`` | every 10 min | yes | — (always runs) | ``python -m oncofiles.job_dryrun holding_move`` | ``/readiness.jobs.holding_move`` |
| ``holding_extract`` | every 5 min | no (own lock) | — (always runs) | none (covered by ``holding_move``) | ``/readiness.jobs.holding_extract`` |
| ``inbound_queue`` | every 2 min | yes | — (always runs) | ``python -m oncofiles.job_dryrun inbound_maintenance`` | ``/readiness.jobs.inbound_queue`` |
| ``dashboard_access_log_retention`` | daily 04:25 UTC | yes | — (always runs) | ``python -m oncofiles.job_dryrun dashboard_access_log_retention`` | ``/readiness.jobs.dashboard_access_log_retention`` |
| ``oauth_token_cleanup`` | daily 04:00 UTC | yes | — (always runs) | ``python -m oncofiles.job_dryrun oauth_token_cleanup`` | ``/readiness.jobs.oauth_token_cleanup`` |
| ``chat_history_retention`` | daily 04:45 UTC | yes | ``CHAT_RETENTION_MODE`` (off) | ``python -m oncofiles.job_dryrun chat_history_retention`` | ``/readiness.jobs.chat_history_retention`` |
| ``adoption_retention`` | daily 04:55 UTC | yes | ``ADOPTION_RETENTION_MODE`` (off) | ``python -m oncofiles.job_dryrun adoption_retention`` | ``/readiness.jobs.adoption_retention`` |
| ``adoption_digest`` | daily 06:00 UTC (Mon; once more the next day after ``adoption_digest_send`` with ``rearm=true``) | yes | ``ADOPTION_DIGEST_ENABLED`` (false), ``ADOPTION_DIGEST_NAMES`` (false) | none | ``/readiness.jobs.adoption_digest`` |
| ``memory_check`` | every 5 min | no (reads only) | ``MEMORY_CHECK_RESTART`` (false) | none | ``/readiness.jobs.memory_check`` |
| ``auto_extract`` | every 2 min | no (no semaphore) | ``AUTO_EXTRACT_ENABLED`` (off), ``AUTO_EXTRACT_SINCE`` (required) | none | ``/readiness.jobs.auto_extract`` |
| ``gmail_import`` | every 15 min | yes | ``GMAIL_CALENDAR_ENABLED`` (off) | none | ``/readiness.jobs.gmail_import`` |
| ``calendar_import`` | every 30 min | yes | ``GMAIL_CALENDAR_ENABLED`` (off) | none | ``/readiness.jobs.calendar_import`` |

## Notes

- **Semaphore** column: "no" means the loop does not hold ``_sync_semaphore``
  (either it serialises itself, or it only reads the semaphore as a busy
  signal).
- **Switch (default)**: environment variables that gate the loop's real work.
  A switch set to its default value means the loop runs but touches nothing.
- **``job_dryrun`` subcommand**: the read-only ``python -m oncofiles.job_dryrun
  <job>`` command that counts what one real run would delete/move. Not every
  loop has a dryrun entry (``job_dryrun.JOBS``).
