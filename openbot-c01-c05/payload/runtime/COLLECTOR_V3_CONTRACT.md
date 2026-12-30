# Collector V3 Contract — SUPERSEDED BY COLLECTOR V4

> **SUPERSEDED BY COLLECTOR V4:** Collector V3 (`collector_admin.py sync`, DELETE-journal V3 SQLite databases) is permanently retired and superseded by **Hosted Collector V4 + Local Rust Plugin V1** (`collector_v4.sqlite3`, WAL mode).

Legacy `collector_admin.py` refuses V4 databases (exit 2). Follow `COLLECTOR_GUIDE.md` for active Collector V4 lanes (`benchmark` `1m`, `flow` `5m`, `profile` `15m`, `daily` `14d`), read-only WAL access, and dev8 observation-level qualification semantics.
