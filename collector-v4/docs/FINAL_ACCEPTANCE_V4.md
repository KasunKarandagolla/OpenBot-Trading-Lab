# Hosted Collector V4 + Local Rust Plugin V1 — Final Consolidated Acceptance

Date: 2026-12-23 ~13:25 UTC (18:55 Colombo). Decision recorded by standalone qualification close-out.
**Decision: GO for immediate OpenBot C01–C05 integration** (as a data source; see integration requirements).

## Deployed versions (exact)
- Hosted collector source: commit `ffba3b0` on branch `collector-v4-local`
  (includes capacity minute-block `4f7bca6` and hosted watchdog auto-restart).
  - Shard 0 `openbot-connectivity-test`: Northflank build `lively-cannon-8793`,
    boot `0000000001a2a128dcf600000374dd66`, 260 symbols, shard_sha256 `fbcae296…ebe9bafa6`.
  - Shard 1 `openbot-market-collector`: Northflank build `august-form-8688`,
    boot `0000000001a2a125111500000347c79b`, 257 symbols, shard_sha256 `de1d2da0…d6b690f`.
  - Universe 517 symbols, universe_sha256 `dd64cf1d22b6a0359136280084fadcf307ca55673ebe9dd459b96c7315046252`, schema `jackal-data-v4`.
- Local Windows plugin: `C:\OpenBotCollectorV4\bin\collector-plugin.exe`
  SHA-256 `6fc352949f40d1af46262403f1730fce35363b45dbb27990d57b69b25d1cf877`,
  scheduled task `OpenBot-CollectorPlugin-V1` (Running at close-out), config `C:\OpenBotCollectorV4\plugin.config.json`.
  Prior binaries backed up in `C:\OpenBotCollectorV4\bin\backup\`.
- Local DB: `C:\OpenBotCollectorV4\data\collector_v4.sqlite3` (standalone; not an OpenBot production DB).

## Outstanding source fix (not deployed, not a blocker)
- Commit `95ddcc2` "Accept known-level trades during capacity-blocked minute" is pushed on `collector-v4-local`
  but NOT deployed to Northflank (live shards stay on verified `ffba3b0`).
  Effect if a 5,000-level capacity event recurs: trades at already-known price levels in that blocked
  symbol-minute are currently dropped (row marked `partial`); `95ddcc2` would count them exactly.
  Capacity events on current boots: 0 on both shards. Deploy `95ddcc2` at the next planned deploy only;
  no restart is justified for it alone. Symbol-level isolation (block only the affected symbol-minute)
  is verified sufficient; bounded fragmentation was rejected as schema-breaking.

## Measured final state (2026-12-23 13:23 UTC, both shards independently)
- `phase=running`, `halt_reason=null`, `restart_count=0`, report age 2.2 s (shard0) / 4.1 s (shard1).
- CPU: observer p95 27.4% / 27.2% of 0.1 vCPU (gate ≤70%); instantaneous peak samples 49% / 45%.
  Memory ~22.6 MB each = 8.8% of 256 MB (gate ≤80%). Hosted disk: ~4.90 GB free, 0 evictions.
- Events (current boots): rejected=0, quarantined=0, capacity_exceeded=0, gap_events=0, missing_id=0.
  Event conservation exact (`accepted_ids == processed`): shard0 9,294,832; shard1 6,103,397.
- Lanes enabled and progressing: benchmark (1-min), flow (5-min), profile (15-min);
  focus lane disabled (`focus=0`, config `focus_enabled:false`). Optional feeds remain disabled.
- Billing (Northflank Kasun's Team, Team Free, checked live): metered spend $0.00 over 24h and 30d
  ("No usage in this range", subtotal $0.00, updated seconds before reading). No paid infrastructure added.
  Note: the $50 figure is Northflank's default invoice threshold, not a cap/credit; spend is $0 because
  both services are on the free Sandbox tier. Egress has accrued $0.00 to date.
- Network: plugin rolling-24h used 68.3 MB (includes pre-fix waste still in window; hard cap 135 MB,
  soft 120 MB, neither exceeded). Post-fix steady rate from 04:30 UTC: ~48.5 + ~48.4 MB/day ≈ 97 MB/day
  combined plugin, ~0 HTTP 400s post-fix, max pull request 4,899 B (was 35,894 B pre-fix).
  Observer overhead ~1.6 MB total. Combined steady ≈ 99 MB/day ≤ 150 MB/day mobile requirement.
- Plugin errors post-fix: 10 halted/backoff cycles 03:20–03:29 UTC (pre-redeploy old Shard 1 boot) and
  5 transient connect errors (06:04, 09:08, 09:15 UTC) that self-recovered next cycle with receipts
  still contiguous. Zero errors after 09:15 UTC in the checked window.

## Database integrity & continuity
- `PRAGMA integrity_check = ok`, foreign_key_check clean, duplicate segment_ids = 0,
  quarantine_events = 0 (table empty), receipts within every boot/lane exactly contiguous.
- Laptop shutdown/sleep: Shard 0 receipts are contiguous across the whole shutdown window
  (benchmark/flow/profile all present for 18:30Z–03:24Z) — hosted sealing continued and the plugin
  backfilled on resume. Plugin process restart at 16:58 Colombo resumed cleanly (WAL ok).
- Hosted restart recovery: watchdog proven by local mock-feed fault injection against the real binary
  (fault → halted with reason → auto-restart → collecting, same process, no laptop).
  Live `restart_count=0` since deployment, so a live watchdog firing is not yet observed (residual, below).

## Previously quarantined symbols (root cause: valid trades finer than PRICE_FILTER.tickSize)
All four now assigned, producing exact flow/profile rows with off-tick trades preserved, 0 quarantines:
- `AGTUSDT` (shard0): flow 228 rows, off-tick 285; profile 77 rows, off-tick 317. Current to 13:15Z/13:00Z.
- `BRUSDT` (shard0): flow 228 / off-tick 54; profile 77 / off-tick 61.
- `QUSDT` (shard1): flow 142 / off-tick 2; profile 49 / off-tick 2. (Lower counts = Shard 1 halt gap below.)
- `币安人生USDT` (shard1): flow 143 / off-tick 207; profile 49 / off-tick 215.
Hosted `quarantine_records=[]`, `quarantined_count=0` on both shards.

## Unresolved gaps — historical/explicit, none current
- Shard 1 halt (pre-watchdog boot, capacity bail 2026-12-22 20:28 UTC): benchmark
  [1797971280000,1797996540000) 421 min, flow [1797971100000,1797996300000) 420 min (84×5m),
  profile [1797970500000,1797995700000) 420 min (28×15m). No hosted segments ever existed; not replayed
  from Binance REST (would fabricate provenance). Stands explicitly in `coverage_intervals`/`gaps`.
- Shard 0 watchdog-redeploy seam: benchmark [1798000080000,1798000140000) 1 min only.
- All other intervals contiguous per boot. Zero unresolved gaps overlapping the post-fix window
  (`ts_ms>=1797996006952`); zero gaps recorded after 2026-12-23 04:30 UTC.
  Older `gaps` rows (unresolved, pre-coverage `server_unavailable`/`not_received` from 2026-12-15/19)
  predate the live coverage start (2026-12-22 18:15Z) and are not current defects.
- Profile segments carry segment-level quality `partial` (code 4) by conservative design
  (any non-exact row in a 15-min/260-symbol segment marks the segment partial), while most
  profile_rows are row-level exact (28,749 code-1 vs 5,704 code-4). Integration must use row-level
  quality and not discard whole profile segments as missing.

## Actual defects vs historical vs unverified vs future improvements
- Actual current defects: none material. No HTTP 400 recurrence, no data loss post-fix, no billing.
- Historical (fixed, evidence recorded): 256-`exclude_ids` > 32 KiB request-body HTTP 400 loop;
  capacity bail halting Shard 1; silent halt (now watchdog + `halt_reason` + stale-report surfacing);
  ~200 MB/day waste from empty pulls (now ~97 MB/day).
- Unverified long-term behavior (accepted residual risks, not blockers):
  live watchdog firing (mock-proven only, restart_count=0); a second capacity event on the live build
  (0 so far; isolation unit/integration-proven at production cap 5,000); sustained >24h post-fix window
  (closed per instruction on consolidated offline + ~19h live + ~9h post-fix watchdog evidence,
  no extended testing); Northflank egress billing beyond the observed $0.00.
- Justified future improvements (non-blocking): deploy `95ddcc2` at next planned deploy;
  add a $1–$5 Northflank billing alert if desired; C01–C05 to implement its own freshness/stale-report
  monitoring (temporary observer stopped at close-out) and billing watch.

## Integration requirements for OpenBot C01–C05
1. Read from the standalone plugin DB/API at `C:\OpenBotCollectorV4\data\collector_v4.sqlite3`
   (tables: receipts, coverage_intervals, flow_rows, profile_rows, daily_lineage, gaps, bandwidth_journal).
   Do not modify OpenBot production DBs, research leases, or trading functionality for this source.
2. Keep `production_routable=false` semantics: this is a market-data source only, never an execution route.
3. Honor explicit coverage: exclude/flag the Shard 1 halt intervals and the 1-min Shard 0 seam above;
   use row-level `quality_code` (profile segment-level `partial` ≠ missing).
4. Expect normal plugin cadence 60 s; treat report age >15 min or `phase=halted` as an alarm condition
   (implement in C01–C05 monitoring; the temporary qualification observer is stopped).
5. Bandwidth budget already enforced by the plugin (soft 120 MB / hard 135 MB per 24h); keep mobile sync as-is.
6. Tokens stay in User env vars `OPENBOT_V4_SHARD0_DATA_TOKEN` / `OPENBOT_V4_SHARD1_DATA_TOKEN`; never embed in OpenBot code/config.

## Close-out actions taken
- Temporary observer stopped (PID 3624 was already stopped at close-out; last sample 2026-12-23 11:10 UTC, 95 samples).
- Outstanding 24h qualification checkpoint routine cancelled/deleted; the completed 12h checkpoint is inactive.
- Both hosted collectors and the automatic local Rust plugin left running normally. No redeployment, no new infrastructure.
- Evidence preserved: this file, `live_qual_24h.jsonl`, `live_qual_summary.json`, `plugin_daemon.jsonl`,
  `bandwidth_journal` in the DB, prior plugin binaries in `bin\backup\`, git history on `collector-v4-local`.
