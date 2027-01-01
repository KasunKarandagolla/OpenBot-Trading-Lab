# OpenBot Component 01 — Computational Core & Acquisition Reference (V1.2.1)
Historical computational reference: use the bound COLLECTOR_GUIDE.md for current source selection. Anonymous/remote Basis access is not an authorization or primary path.


This package provides deterministic, dependency-free Python 3 standard-library primitives for Component 01 market understanding. The computational core performs verified measurements, data integrity checks and bounded HTTP acquisition; the Researcher performs professional market reasoning.

## Modules

- `runtime/computational_core/comp01_core.py` — core time-series, cross-sectional, positioning, coverage and HTTP budget primitives.
- `runtime/computational_core/comp01_acquire.py` — reusable Binance USDⓈ-M universe parsing, dynamic-plus-pinned cohort selection, closed-bar incremental kline fetching and snapshot acquisition.
- `runtime/clients/basis_mcp_min.py` — hardened standalone anonymous Basis MCP client (strict 3xx rejection, bounded timeouts, JSON-RPC helper).

## Core Guarantees & Error Semantics

1. **Closed-bar integrity:** Kline measurement functions with `cutoff_ms` filter to `close_time_ms <= cutoff_ms`; always pass the verified cutoff when reading raw/legacy evidence. `save_klines_csv(path, rows, cutoff_ms=...)` drops unclosed forming rows before persistence. `merge_klines_closed(...)` requires `prior_cutoff_ms` for nonempty old rows and logs finalized overlap conflicts even when `allow_revision=True`. Unknown legacy cutoff: rebuild from provider, do not substitute the new cutoff. The low-level `save_klines_csv` can still write raw rows when cutoff is omitted for legacy compatibility; production history writers must pass it.
2. **Explicit invalid / insufficient signaling:** Functions never manufacture confidence from bad or short data:
   - `{"status": "invalid", "reason": ...}` when rows are non-finite, OHLC-inconsistent, have non-positive prices, duplicate timestamps, wrong cadence, or gaps inside the measurement window.
   - `{"status": "insufficient", "have": ..., "need": ...}` when closed history is shorter than the requested window or baseline minimum (`min_windows`).
3. **Interval vs candle clarity:** An `n`-interval return compares `close[-1]` against `close[-1 - n]` (requiring `n + 1` closed candles). `block_table` enforces an exact additive/compounding invariant verifiable with `blocks_invariant_ok()`.
4. **Provider fields and limits:**
   - `premium_universe_summary(rows, eligible_symbols=..., funding_info_rows=..., verified_default_interval_hours=None)` detects missing (`incomplete`) and malformed/duplicate (`invalid`) observations. `funding_by_interval` reports member symbols, raw rate quantiles and extremes for each known interval or `unknown_interval`; the raw pooled distribution is descriptive only for mixed/unknown cadence. The omitted-symbol default is never inferred unless explicitly verified and supplied. `lastFundingRate` means latest reported rate in the API reference; its upcoming-versus-settled semantics are not established by that label.
   - `oi_changes(rows, steps=..., expected_interval_ms=...)` reports both `quantity_pct` (from `sumOpenInterest`, venue-reported quantity; verify denomination for the instrument) and `usd_pct` (from `sumOpenInterestValue`), plus `cadence_matches_expected` when an expected cadence is supplied.
   - `_taker_shares` / `block_table` / `vol_split` / `episode_metrics` expose **both** `taker_buy_base_pct` and `taker_buy_quote_pct` explicitly (retaining `buy_share_pct` as a backward-compatible alias for `taker_buy_base_pct`).
5. **Thread-safe bounded HTTP:** `BoundedClient` uses a `threading.Lock` around request budgets, logs and denial state; captures per-response `X-MBX-USED-WEIGHT-1M` metadata in thread-local state for the built-in transport; the optional guard uses a conservative maximum observed over the client lifetime. Already in-flight requests cannot be cancelled. Custom transports without request-local metadata are serialized when a weight threshold is configured; a missing header is not proof of capacity; raises `ProviderDenied` on 401/403/418/429/451; and raises `HttpStatusError` (with `status`, `body_preview`, `headers`) on other non-2xx statuses instead of collapsing them into generic errors.

## Key Capabilities

### Time-Series & Episode Measurement (`comp01_core.py`)
- `closed_bars(rows, cutoff_ms)`, `continuity_report(rows, interval)`, `load_klines_csv(path)`, `save_klines_csv(path, rows, cutoff_ms=...)`, `merge_klines_closed(...)`
- `returns_at(rows, n, offset=0, cutoff_ms=None)` — `n`-interval close-to-close return
- `efficiency_at(rows, n, offset=0, cutoff_ms=None)` — directional efficiency (`|net| / sum(|step|)`)
- `block_table(rows, step, count=6, offset=0, cutoff_ms=None, with_effort=True)` — contiguous blocks with net return, efficiency, volume, and `taker_buy_base_pct` / `taker_buy_quote_pct`
- `episode_metrics(rows, start_ms, end_ms, interval, cutoff_ms=None)` — exact closed-bar return, high/low excursion, efficiency, volume and base/quote taker shares over an arbitrary time window
- `range_at(rows, n, offset=0, cutoff_ms=None)` — `n`-bar high/low range, width `%`, and close position `%`
- `rolling_range_percentile(rows, n=32, cutoff_ms=None, *, past_only=False, min_windows=None, tie_mode="le", max_history=None)` — rolling range-width percentile with explicit `past_only` (default `False` for compatibility), `tie_mode` (`"le"`, `"lt"`, `"midrank"`), `min_windows` sufficiency guard, and `all_equal` and baseline window count reporting
- `atr_pct(rows, n=14, cutoff_ms=None)` — simple mean of the last n true ranges as `%` of latest close (not Wilder smoothing)
- `vwap(rows, method="typical", cutoff_ms=None, last_n=None)` — exact quote/base VWAP or labeled HLC3 approximation
- `vol_split(rows, n, cutoff_ms=None)`, `swings(rows, k=3, cutoff_ms=None, take=None)`, `quantiles(values, method="linear")`

### Cross-Sectional & Cohort Analysis (`comp01_core.py`)
- `broad_summary(data, window=32, offsets=(0,), benchmark=None, cutoff_ms=None, pos_bands=(33.3, 66.7), interval=None, anchor_ms=None, metrics=None, group_by=None, quantile_method="linear")`:
  - Supports both 1-arg `fn(seg)` and 2-arg `fn(seg, bench_seg)` custom metric callbacks (e.g., `pearson_corr_beta`).
  - Computes full `relative_to_benchmark_pp` distribution (`median`, `p25`, `p75`, `iqr`, `min`, `max`, `outperform_count`) alongside absolute return, range position, volume, and `taker_buy_base_pct` / `taker_buy_quote_pct`.
- `population_transitions(broad_result, from_offset, to_offset)` — exact symbol-matched transition matrix across offsets, explicitly reporting `shared_bars` and `overlap_pct` so overlapping rolling windows are never misread as independent regime shifts.
- `pearson_corr_beta(sym_rows, bench_rows)` — aligned-timestamp return correlation, OLS beta (`cov / var_bench`), `r_squared`, and sample count `n`.

### Positioning, Coverage & Acquisition (`comp01_core.py`, `comp01_acquire.py`)
- `funding_summary(rows, last_n=9, expected_interval_hours=None)` — realized funding stats with explicit interval-schedule change detection (`interval_hours_observed`, `schedule_changed`).
- `premium_universe_summary(rows, eligible_symbols, funding_info_rows=None, *, verified_default_interval_hours=None)` — universe basis, `lastFundingRate` vs `interestRate`, `nextFundingTime` buckets, and `/fapi/v1/fundingInfo` join.
- `oi_changes(rows, steps=(1, 4, 8, 24), expected_interval_ms=None)` — base-quantity and USD-notional OI deltas with cadence verification.
- `coverage_report(entries, cutoff_ms)` — checks `fresh_at_cutoff`, `forming_rows_present`, `continuity`, and `closed_bars` across cohorts.
- `plan_incremental_pages(last_open_ms, interval_ms, server_ms, page_limit=99)` — multi-page incremental pagination planner.
- `parse_exchange_universe`, `select_dynamic_cohort`, `fetch_klines_incremental`, `fetch_cohort_klines`, `fetch_binance_snapshots` in `comp01_acquire.py`.
- `basis_breadth(client, timeframe, universe_size=100, manual_symbols=(), lookback=300, limit=60, rules=None)` — remote Basis screener wrapper enforcing schema-valid `lookback` (`300/500/1000/1500`) and supporting custom `rules`.

## Composable Example

```python
from comp01_core import (
    broad_summary, population_transitions, pearson_corr_beta,
    rolling_range_percentile, premium_universe_summary,
)

# 1. Cross-sectional summary with custom beta/corr metric
res = broad_summary(
    cohort_1h,
    window=32,
    offsets=(0, 3),
    benchmark="BTCUSDT",
    cutoff_ms=cutoff_ms,
    interval="1h",
    metrics={"beta": lambda seg, bseg: pearson_corr_beta(seg, bseg).get("beta")},
)
trans = population_transitions(res, from_offset=3, to_offset=0)
# trans["shared_bars"] == 29, trans["overlap_pct"] == 90.6

# 2. Past-only compression check with explicit minimum baseline
rrp = rolling_range_percentile(
    cohort_15m["TAIKOUSDT"], n=32, cutoff_ms=cutoff_ms,
    past_only=True, min_windows=30, tie_mode="midrank",
)

# 3. Universe funding/basis summary with optional fundingInfo join
prem = premium_universe_summary(
    premium_rows, eligible_symbols=coin_symbols, funding_info_rows=funding_info_rows,
)
```

### Acquisition integrity and practical usage

`fetch_klines_incremental` accepts `prior_cutoff_ms` for existing rows. The cold depth is a caller choice; cold requests use closed interval bounds and `cold_page_limit=499` (adjustable), incremental pages use `page_limit=99` (adjustable). Deep cold histories page rather than silently clip. If a listing has fewer bars than requested, use the returned `insufficient` rows only with an explicit scope decision; the cohort publisher does not overwrite a good file with a failed or partial history. A lower chosen depth or fresh cold start can be used to establish a separately scoped valid history. Missing overlap, gaps, stale tails, duplicate rows and finalized disagreements are not silently successful. `fetch_cohort_klines` returns `status`, per-lane `results` including `published` and cutoff, `unpublished`, and errors; advance watermarks only for successfully published lanes. Use a fresh output directory where practical, and never infer freshness from filename presence. `coverage_report.n_ok` is the legacy closed-series continuity count, not the number that are both fresh and forming-free. Check `n_fresh`, `n_with_forming`, and the per-lane flags separately.

The official public documentation and unresolved semantics are recorded in `verification/PROVIDER_SEMANTICS.md` (package-relative).
