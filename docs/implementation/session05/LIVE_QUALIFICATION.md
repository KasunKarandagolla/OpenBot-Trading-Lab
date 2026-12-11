# D82 controlled OpenBot.run qualification

**Prepared for supervisory review.** The commands in this runbook require
separate supervisory approval before any deployment, provider request or model
invocation. The run is read-only and uses confirmed free entitlements. A first
success can qualify this invocation under the recorded conditions. Repeated
operational reliability and predictive effectiveness need separate evidence.

## Pin and stage the approved build

The proposed installation commit is
`f07e188fad8942b4147741f557a267f0e10bf9d0`. Obtain explicit approval of that
source commit. The publishing commit adds the handoff and test evidence. Verify
that its source, tests and skills match the installation commit.

Use Ubuntu-24.04 in WSL. Create a separate checkout under the Researcher's
existing workspace. Keep the observed old clean checkout at
`f9a2706fd6933bc6faaea73b77aeec2f37d6e250` and export the existing skill assets
and configuration before switching. The old workflow must be idle before
the switch because process exclusion is scoped to one checkout.

```bash
set -eu
release=f07e188fad8942b4147741f557a267f0e10bf9d0
root=/mnt/c/Users/User/OpenBot/Agents/agent-ddb6c6ee-1d0d-4ed7-92a5-f97ae670d2a7/work/live-research-d82-wsl
test ! -e "$root"
git clone --no-checkout --single-branch --branch codex/d82-market-researcher https://github.com/KasunKarandagolla/OpenBot-Trading-Lab.git "$root"
cd "$root"
git checkout --detach "$release"
test "$(git rev-parse HEAD)" = "$release"
test -z "$(git status --porcelain)"
python3 -m researcher config validate
python3 -m researcher.openbot_runner --help
python3 -m researcher analytics contracts --output work/d82-preflight-contracts.json
```

Stage the [exact prepared skill](deployment/SKILL.md) with SHA-256
`189428ff44244c8a379b2d4f898550d07da62a0fd41dc7e892d2e90ea7632120`.
The repository template SHA-256 is
`a5eac7c4d809726cbb9d2a99641f14deadc921ce83550a1cb496d431ac99218c`.
On the owner-approved install, use OpenBot's skill revision/install interface
for the existing Researcher, then verify the loaded content, current turn
provider/model and effective workspace instructions. D82 governs the keyed
file research request. The older packet skill governs only its named schemas.
Resolve instructions that force a historical shortlist, private native audit,
trade verdict, or direct quantitative provider use before invocation. Use an
authorized read-only research scope with the necessary WSL and file attachment
permissions. Limit external context to approved public search and extraction
operations. Record the actual effective OpenBot access and scope.

The observed configuration of the target was `opencode` with
`opencode/mimo-v2.6-flash-free`, installed file skill revision 17 and full
access and permissions. Verify actual settings again, including no unexpected
fallback, and use the configured provider/model in the start command. The old
skill has an unkeyed start. Preserve the previous configuration for rollback.
On rollback stop or complete the D82 job, restore the previous skill revision
and instructions through OpenBot, verify the old checkout hash and leave D82
artifacts intact for review. The rollback restores the prior configuration.
Any later run still needs its own authorization.

## Source qualification and workload

1. Obtain and retain current free-use terms and permission for the exact
   OpenBot.run host, its official Binance route, Basis keyless or free-key
   scope, the actual model and the approved operation list. Confirm actual
   charged operation units, reset interval, short-window limits and whether
   the key/source can incur charges. Stop on a paywall, unclear charging
   authority, changed scopes, TLS failures or access denial. Use no alternate
   host or proxy to bypass provider restrictions. Configure no trading keys.
2. Current Basis quota metering is unavailable to the coordinator. A retained
   result recorded advertised 1,000 keyless and 10,000 free-key calls per day,
   with charging units and shared usage unverified. Recheck actual terms.
   Proposed first-attempt allocation, only after terms and exclusive workload
   are confirmed, is one separately approved source probe and one owner run
   within a provider reset period. Start with at most 100 combined physical
   requests, including initialization, tool listing, retries and diagnostics.
   Allocate explicit per-process ceilings whose sum fits within that allowance,
   reduce for other consumption or observed per-tool charging, and obtain a
   narrower scope if necessary. An HTTP allowance measures attempts. The
   provider's remaining charged quota is unknown. If free operations cannot be
   confirmed, leave Basis disabled and record the Binance complement.
3. The noninteractive runner can read an approved integer allowance from
   `work/d82-basis-http-limit`, or from `OPENBOT_D82_BASIS_HTTP_LIMIT` when
   supplied by the approved launch environment. The environment value takes
   precedence. Without either the ordinary runner does not connect to Basis.
   Example shell below is for a separately authorized diagnostic, whose
   budget counts toward the overall plan. Replace `APPROVED_PROBE_LIMIT`
   with the actual approved number. Choose exact eligible contracts for quiet,
   active and short-history cases. Use viable warm-up for arithmetic parity
   and account for short-listing exceptions in the resulting partitions.

```bash
cd /mnt/c/Users/User/OpenBot/Agents/agent-ddb6c6ee-1d0d-4ed7-92a5-f97ae670d2a7/work/live-research-d82-wsl
OPENBOT_D82_BASIS_HTTP_LIMIT=APPROVED_PROBE_LIMIT python3 -m researcher analytics qualify-d82-basis \
  --environment CODEX_LOCAL --sample-symbol BTCUSDT --sample-symbol VERIFIED_QUIET_PERPETUAL \
  --output work/d82-basis-coverage.json
```

4. For each 15M, 1H and 4H pack, compare the authoritative eligible set with
   planned, requested, returned and evaluated exact symbols and per-field
   accounting. Check partition membership, own-source close and candle cutoff,
   extra or duplicate symbols, omissions, truncation, nulls, history depth
   and Unicode contracts. Check selected formula parity with independent
   Binance closed bars using identical returned start, cutoff, warm-up,
   scale, meaning and units. Qualify only fields whose evidence supports it.
   Use `--participation` only when the remaining free allowance supports an
   independent participation sweep. A weak ATR seed or unsupported operation
   does not invalidate an independently verified neighboring column.
5. After review, the existing operator source registry can load
   `work/d82-source-qualifications.json` in the checkout. Use one certificate
   per supported pack if identities or columns differ and bind it to the
   actual artifact hash, running schema hash, registered pack contract hash
   and the approved expiry. The file schema is
   `openbot.source-qualifications.6b.1` with a `certificates` array. Each
   scalar-only certificate supplies `mode: "LIVE"`, `environment: "CODEX_LOCAL"`,
   `venue: "BINANCE_USDM"`, `source_id: "BASIS_BINANCE_FUTURES_USDT"`,
   `authorized_read_only: true`, `rights_verified: true`,
   `scalar_scope_only: true`, `independent_numeric_oracle: true`,
   `source_coverage_verified: true`, exact `exact_contracts`, `timeframes`,
   `packs`, `qualified_columns` keyed by pack, `valid_from`, `valid_until`,
   `screen_schema_sha256`, `pack_contract_hashes`, `oracle_receipt_hash`,
   and `proofs` containing `path` and `sha256` for the diagnostic output.
   Fields or identities outside the approved scope use the Binance route.
   No advanced remote chronology qualification is required for local
   historical calculations. A complete pack still does not certify a method.
6. Confirm official Binance public endpoint weights against current provider
   documentation and receipts. Verify the `REQUEST_WEIGHT` minute limit from
   exchange information, response usage headers, independent open-interest
   constraints and shared host use. Check timeout, no-retry denial, bounded
   transient retries, correct kline cutoff, listing boundaries, exact receipt
   identity and empty responses. Verify that the proposed workload fits the
   wall-time reserve using actual throughput and measured p50/p95 latency.
   No historic 80-request ceiling applies to the ordinary coordinator.
7. Use only specialists that materially change a question. Qualify M22
   returned price-bin grid, exact window and complete totals. Binance
   aggregate trades must cover the entire window, preserve price and side
   semantics and reconcile with closed-bar totals. An uncapped subset or
   bar aggressor calculation alone cannot certify a footprint. Qualify
   M26/M27 as timestamped points with field-specific units. Verify which
   funding-rate kind, cadence and mark/index inputs are actually available.
   Validate M29 against exact instrument and benchmark identities and the
   returned clock and comparison window. Use synchronized Binance closes for
   a supported local relative calculation. Neither point endpoint provides a
   historical series by extrapolation.
8. Before any contextual call, confirm the actual Researcher can access the
   specific Parallel public web search and extraction operations in its
   ordinary owner conversation. Record account entitlement, billing limits,
   charged units for search and extraction, and the evidence that this exact
   workload stays free. Check equivalent permissions and quota for any Basis
   context operations separately. Confirm the allowed public-source fallback.
   Unclear access, rights or billing leaves the affected tool disabled.
   Record tool availability, any configured ceiling and all call counts.
   Shared or standalone experiment access is insufficient for this gate.

## Run one owner invocation

1. Confirm no older job is active and the approved code, skill and configuration
   are effective in the selected host conversation. On the owner's side start a
   monotonic stopwatch at the moment they send the request. Record wall-clock
   UTC, timezone, exact authorization token and OpenBot owner conversation.
   Generate an unpredictable lowercase hexadecimal token locally. The owner
   sends `Run the complete market research now` and that token only once.
2. The main Researcher uses keyed `file-start`. Record the returned job ID,
   reported CLI monotonic elapsed and the owner stopwatch reading at the first
   status. Use `file-status` on that ID, and the displayed `file-submit` for
   each bound research request. If start or transmission is ambiguous, reuse
   the same token and prove that it resolves to the same job. A token is an
   application binding and cannot authenticate the owner in the host.
   If the host permits contextual work during quantitative acquisition,
   observe both on the same timeline. Measure owner elapsed time at the
   context start, first useful source, initial synthesis, and any selective
   freshness check. Record the actual initial acquisition and synthesis
   duration against the approximate five-minute target. Use only the
   existing Researcher and owner deadline. Proceed if context is unavailable
   and record the reason.
3. Retain source cutoff counts and exception identities in each independent
   lane, measured resource use, acquisition and response timings, and which
   fields were obtained by Basis and the Binance complement. Record model
   configuration, stage hashes and observed authoring in the invoking
   conversation. Check at least one genuine competing explanation and its
   decision-changing inquiry, answer, interpretation and any revision.
   Scripted replies only qualify the offline mechanics.
   Check that the external contribution follows from the cited original
   sources. Compare source URL and publisher, event time, original publication
   time and retrieval time against source observations. Verify upcoming
   schedules and time zones separately from expectations and outcomes.
   Record coverage gaps, stale records, competing interpretations, and any
   billing or access limitation. Check one reused record against the prior
   source and retain its original dates. If this is the first context run,
   record cross-run reuse as pending.
4. Enter finalization early enough to refresh rolled or expired dependencies,
   get the necessary AI revision, render and attach. The first attempt starts
   with 180 seconds reserved for reconciliation and delivery, including the
   last 60 seconds protected for local publication and owner access. Hand off
   earlier if measured provider/model/attachment latency requires more.
   Those values are initial operational allowances, not a live timing claim.
   Record source refresh and model decision timing separately from local
   hashing and host attachment latency. Track owner elapsed separately from
   the CLI monotonic clock. The hard stop is 60 minutes on the owner's clock.
5. Record the final report revision, Markdown SHA-256, locally verified
   publication, both timestamps and the job's exact token binding. The owner
   opens the Markdown attachment from the invoking conversation, verifies the
   hash and revision against the local publication and records elapsed
   stopwatch time at verified access. Check the matching evidence JSON and
   material current applicability. Record the result as owner-assisted
   acceptance for that job only. A successful tool return is not a trusted
   owner readback. The automated field stays `NOT_VERIFIED` unless OpenBot
   supplies supported same-job, same-revision, owner-scoped, same-boot evidence
   for accessible exact bytes by the deadline.

A qualification passes only with approved read-only and no-cost rights, exact
eligible universe accounting on all three independent lanes, methodology-aware
interpretation, material questions resolved or justified, reconciled current
findings or a supported complete-empty conclusion, one consistent final
revision, and owner-verified accessibility within 60 minutes. An incomplete,
failed, interrupted, corrupted or late attempt remains recorded as such.
Qualify external context only after observing approved free tool use,
timing, and source-linked interpretation in the ordinary Researcher. If the
context gate is skipped, record its pending status independently of
ordinary research completion.
Stop the attempt on unauthorized source/model or charging, missed material
scope, lost boot/identity, or failed access at the owner deadline. Do not send
more replies after the stop. If an active worker must be stopped before its
local watchdog expires, the owner/operator stops the verified job supervisor
and confirms the retained evidence and interrupted state. A Linux operator can
use the existing process-record verification and a PID file descriptor as
below after authorization. Never use a process name or an unverified PID.

```bash
python3 - OWNER_VERIFIED_JOB_ID <<'PY'
import os, signal, sys
from researcher.openbot_runner import _job, _read, _verified_process
folder = _job(sys.argv[1])
record = _read(folder / 'process.json')
with_fd = os.pidfd_open(record['pid'])
try:
    if not _verified_process(record):
        raise SystemExit('Supervisor identity unverified')
    signal.pidfd_send_signal(with_fd, signal.SIGTERM)
finally:
    os.close(with_fd)
PY
python3 -m researcher.openbot_runner file-status --job-id OWNER_VERIFIED_JOB_ID
```

The parent-death guard and watchdog retain durable checkpoints when the job
terminates. Verify an interrupted state and no alive worker before a subsequent
authorization. Preserve errors and original report bytes. Stop here for
supervisory review of that attempt before repeating, expanding or scheduling.
