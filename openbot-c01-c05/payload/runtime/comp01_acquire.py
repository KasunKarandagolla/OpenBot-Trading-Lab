"""Component 01 reusable read-only acquisition utilities — V1.2.1.

Provides clean, bounded, closed-only acquisition helpers for Binance USD-M
public REST endpoints and optional Basis MCP screening:
- Explicit universe eligibility with underlyingType / onboardDate metadata.
- Closed-only kline persistence via comp01_core.merge_klines_closed (never
  writes forming candles into closed-history CSVs).
- Multi-page incremental pagination via comp01_core.plan_incremental_pages.
- Single-call /fapi/v1/fundingInfo retrieval alongside /fapi/v1/premiumIndex.
- Optional bounded thread-pool concurrency sharing one thread-safe BoundedClient
  and stopping immediately on HTTP 401/403/418/429/451 or weight threshold.
- Separate exact watermarks per scope (never conflating candle cutoff with
  ticker/premium/OI/Basis collection times).
"""
import concurrent.futures
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path

import comp01_core as core

BINANCE_FAPI_BASE = "https://fapi.binance.com"
LANES = {"4h": 14_400_000, "1h": 3_600_000, "15m": 900_000}


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def parse_exchange_universe(exchange_info_payload, include_index=True):
    """Extract eligible trading Binance USD-M USDT perpetuals with metadata.

    Separates `COIN` contracts from `INDEX` / non-COIN contracts explicitly so
    downstream calculations never silently conflate them.
    """
    eligible = []
    coin_symbols = []
    non_coin_symbols = []
    metadata = {}
    seen = set()
    for s in exchange_info_payload.get("symbols", []):
        if (
            s.get("status") == "TRADING"
            and s.get("contractType") == "PERPETUAL"
            and s.get("quoteAsset") == "USDT"
            and s.get("marginAsset") == "USDT"
        ):
            sym = s["symbol"]
            if not isinstance(sym, str) or not sym.endswith("USDT") or not sym.isalnum():
                raise ValueError(f"invalid eligible symbol: {sym!r}")
            if sym in seen:
                raise ValueError(f"duplicate eligible exchange symbol: {sym}")
            seen.add(sym)
            utype = s.get("underlyingType", "UNKNOWN")
            if utype != "COIN" and not include_index:
                continue
            eligible.append(sym)
            if utype == "COIN":
                coin_symbols.append(sym)
            else:
                non_coin_symbols.append(sym)
            metadata[sym] = {
                "underlyingType": utype,
                "underlyingSubType": s.get("underlyingSubType", []),
                "onboardDate": s.get("onboardDate"),
            }
    return {
        "eligible": sorted(eligible),
        "coin_symbols": sorted(coin_symbols),
        "non_coin_symbols": sorted(non_coin_symbols),
        "metadata": metadata,
    }


def select_dynamic_cohort(ticker_rows, eligible_symbols, top_n=50, pinned=("BTCUSDT", "ETHUSDT"), prior_cohort=()):
    """Select a turnover-ranked cohort plus pinned symbols, reporting turnover drift.

    This is a practical helper, not a mandatory fixed cohort size. Researchers
    may pass any `top_n`, pinned set, or custom symbol list.
    """
    elig = set(eligible_symbols)
    vols = []
    seen = set()
    for r in ticker_rows:
        sym = r.get("symbol")
        if sym in elig:
            if sym in seen:
                raise ValueError(f"duplicate eligible ticker symbol: {sym}")
            seen.add(sym)
            try:
                v = float(r["quoteVolume"])
                if math.isfinite(v) and v >= 0:
                    vols.append((sym, v))
            except (KeyError, TypeError, ValueError):
                continue
    vols.sort(key=lambda kv: kv[1], reverse=True)
    top_syms = [s for s, _ in vols[:top_n]]
    selected = list(dict.fromkeys([s for s in (*pinned, *top_syms) if s in elig]))
    prior_set = set(prior_cohort)
    sel_set = set(selected)
    valid_ticker_symbols = {sym for sym, _ in vols}
    return {
        "status": "ok" if valid_ticker_symbols == elig and elig else "incomplete",
        "missing_or_invalid_ticker_symbols": sorted(elig - valid_ticker_symbols),
        "cohort": selected,
        "n_cohort": len(selected),
        "paired_with_prior": sorted(sel_set & prior_set),
        "entered": sorted(sel_set - prior_set),
        "exited": sorted(prior_set - sel_set),
    }


def fetch_klines_incremental(
    client,
    symbol,
    interval,
    cutoff_ms,
    existing_rows=(),
    prior_cutoff_ms=None,
    cold_start_bars=168,
    page_limit=99,
    allow_revision=False,
    cold_page_limit=499,
):
    """Fetch closed klines incrementally (multi-page) or cold-start, returning merged closed rows.

    Never returns or persists forming candles (close_time > cutoff_ms).
    """
    if interval not in LANES:
        raise ValueError(f"unknown interval {interval!r}")
    step = LANES[interval]
    core._integer(cutoff_ms, "cutoff_ms", 0)
    raw_new = []
    def ingest(payload, start, end):
        if not isinstance(payload, list):
            raise ValueError("kline response must be an array")
        try:
            parsed = core.parse_api_klines(payload)
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise ValueError("malformed kline response") from exc
        if any(r["t"] < start or r["t"] > end or r["t"] % step or r["ct"] != r["t"] + step - 1 or core._row_error(r) for r in parsed):
            raise ValueError("invalid or out-of-page kline response")
        raw_new.extend(parsed)

    def validate(merged, report, requested_bars=None):
        cont = core.continuity_report(merged, interval)
        expected_open = ((cutoff_ms + 1) // step - 1) * step
        fresh = bool(merged) and merged[-1]["t"] == expected_open
        report.update(cutoff_ms=cutoff_ms, prior_cutoff_ms=prior_cutoff_ms, continuity=cont, fresh_at_cutoff=fresh, expected_last_open_ms=expected_open,
                      requested_closed_bars=requested_bars)
        if report["status"] == "ok":
            if not merged or not fresh:
                report["status"] = "incomplete"
                report["reason"] = "missing expected latest closed bar"
            elif not cont["present"]:
                report["status"] = "invalid"
                report["reason"] = "invalid or discontinuous closed history"
            elif requested_bars is not None and len(merged) < requested_bars:
                report["status"] = "insufficient"
                report["reason"] = "fewer closed bars than requested"
        return merged, report

    if existing_rows:
        if prior_cutoff_ms is None:
            raise ValueError("prior_cutoff_ms required for retained rows; rebuild from source if unknown")
        if prior_cutoff_ms > cutoff_ms:
            raise ValueError("prior cutoff exceeds current cutoff")
        closed_old = core.closed_bars(existing_rows, prior_cutoff_ms)
        if closed_old:
            core._integer(cold_start_bars, "cold_start_bars")
            core._integer(cold_page_limit, "cold_page_limit")
            last = ((cutoff_ms + 1) // step - 1) * step
            target_start = max(0, last - (cold_start_bars - 1) * step)
            # Non-destructive bidirectional fill: fetch missing head bars if retained history is shorter
            # than requested depth, without wiping valid short/new-listing histories.
            if closed_old[0]["t"] > target_start:
                head_start = target_start
                head_end_open = closed_old[0]["t"] - step
                while head_start <= head_end_open:
                    count = min(cold_page_limit, (head_end_open - head_start) // step + 1)
                    end = head_start + count * step - 1
                    payload = client.get(
                        "/fapi/v1/klines",
                        {"symbol": symbol, "interval": interval, "startTime": head_start, "endTime": end, "limit": count},
                        tag=f"klines_{symbol}_{interval}_head",
                    )
                    ingest(payload, head_start, end)
                    head_start += count * step
            last_open = closed_old[-1]["t"]
            pages = core.plan_incremental_pages(last_open, step, cutoff_ms, page_limit=page_limit)
            for page in pages:
                payload = client.get(
                    "/fapi/v1/klines",
                    {
                        "symbol": symbol,
                        "interval": interval,
                        "startTime": page["startTime"],
                        "endTime": page["endTime"],
                        "limit": page["limit"],
                    },
                    tag=f"klines_{symbol}_{interval}",
                )
                ingest(payload, page["startTime"], page["endTime"])
            merged, report = core.merge_klines_closed(
                closed_old,
                raw_new,
                cutoff_ms=cutoff_ms,
                prior_cutoff_ms=prior_cutoff_ms,
                allow_revision=allow_revision,
            )
            report["old_forming_dropped"] = len(existing_rows) - len(closed_old)
            expected = set(range(max(pages[0]["startTime"], closed_old[0]["t"]), ((cutoff_ms + 1) // step) * step, step))
            received = {r["t"] for r in raw_new if r["ct"] <= cutoff_ms}
            missing = expected - received
            report["missing_requested_closed_opens"] = sorted(missing)
            if missing and report["status"] == "ok":
                report.update(status="incomplete", reason="requested closed bars missing, including overlap audit")
            return validate(merged, report, cold_start_bars if len(merged) < cold_start_bars else None)

    # Request exact closed interval bounds; page deep cold histories explicitly.
    core._integer(cold_start_bars, "cold_start_bars")
    core._integer(cold_page_limit, "cold_page_limit")
    if cold_page_limit > 1500:
        raise ValueError("cold_page_limit must be <= 1500")
    last = ((cutoff_ms + 1) // step - 1) * step
    start = max(0, last - (cold_start_bars - 1) * step)
    while start <= last:
        count = min(cold_page_limit, (last - start) // step + 1)
        end = start + count * step - 1
        payload = client.get("/fapi/v1/klines", {"symbol": symbol, "interval": interval,
            "startTime": start, "endTime": end, "limit": count}, tag=f"klines_{symbol}_{interval}_cold")
        ingest(payload, start, end)
        start += count * step
    merged, report = core.merge_klines_closed([], raw_new, cutoff_ms=cutoff_ms)
    return validate(merged, report, cold_start_bars)


def fetch_cohort_klines(
    client,
    symbols,
    lanes,
    cutoff_ms,
    history_dir,
    prior_history_dir=None,
    prior_cutoff_ms=None,
    cold_start_by_lane=None,
    page_limit=99,
    max_workers=1,
    allow_revision=False,
    cold_page_limit=499,
    publish_partial_valid=False,
    reuse_unchanged=False,
):
    """Fetch and persist closed-only kline CSVs for symbols x lanes.

    Supports sequential (`max_workers=1`) or bounded concurrent execution
    (`max_workers=2..4`) sharing one thread-safe `BoundedClient`. Stops cleanly
    if `client.stopped` is triggered by a provider denial or weight threshold.
    """
    out_dir = Path(history_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cold_defaults = cold_start_by_lane or {"4h": 168, "1h": 240, "15m": 288}
    tasks = [(sym, lane) for sym in symbols for lane in lanes]
    if len(tasks) != len(set(tasks)):
        raise ValueError("duplicate acquisition task")
    results = {}
    errors = []

    def _run_one(sym, lane):
        if client.stopped:
            return None
        fname = f"klines_{sym}_{lane}.csv"
        existing = []
        if prior_history_dir:
            prior_path = Path(prior_history_dir) / fname
            if prior_path.is_file():
                existing = core.load_klines_csv(str(prior_path))
        requested_depth = cold_defaults.get(lane, 120)
        if reuse_unchanged and existing and prior_cutoff_ms is not None:
            closed = core.closed_bars(existing, prior_cutoff_ms)
            step = LANES[lane]
            expected = ((cutoff_ms + 1) // step - 1) * step
            if prior_cutoff_ms <= cutoff_ms and len(closed) >= requested_depth and closed[-1]["t"] == expected and core.continuity_report(closed, lane)["present"]:
                save_rep = core.save_klines_csv(str(out_dir / fname), closed, cutoff_ms=cutoff_ms)
                return {"status": "ok", "published": True, "reused_unchanged": True, "cutoff_ms": cutoff_ms,
                        "prior_cutoff_ms": prior_cutoff_ms, "requested_closed_bars": requested_depth,
                        "fresh_at_cutoff": True, "revision_audit": "not repeated on unchanged lane", **save_rep}
            # G5: Preserve valid short histories; fetch_klines_incremental performs non-destructive bidirectional fill.
        merged, rep = fetch_klines_incremental(
            client,
            sym,
            lane,
            cutoff_ms=cutoff_ms,
            existing_rows=existing,
            prior_cutoff_ms=prior_cutoff_ms,
            cold_start_bars=cold_defaults.get(lane, 120),
            page_limit=page_limit,
            allow_revision=allow_revision,
            cold_page_limit=cold_page_limit,
        )
        if rep["status"] != "ok":
            if (publish_partial_valid and rep["status"] == "insufficient" and merged
                    and rep.get("fresh_at_cutoff") and rep.get("continuity", {}).get("present")):
                rep = {**rep, "status": "partial_valid", "actual_closed_bars": len(merged)}
            else:
                return {**rep, "published": False, "written": 0}
        save_rep = core.save_klines_csv(str(out_dir / fname), merged, cutoff_ms=cutoff_ms)
        return {**rep, **save_rep, "published": True}

    workers = max(1, min(int(max_workers), 6))
    if workers == 1:
        for sym, lane in tasks:
            if client.stopped:
                break
            try:
                results[(sym, lane)] = _run_one(sym, lane)
            except (core.ProviderDenied, core.BudgetExhausted) as exc:
                errors.append({"symbol": sym, "lane": lane, "error": str(exc)})
                break
            except (core.HttpStatusError, OSError, ValueError) as exc:
                errors.append({"symbol": sym, "lane": lane, "error": str(exc)})
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_run_one, sym, lane): (sym, lane) for sym, lane in tasks}
            for fut in concurrent.futures.as_completed(futs):
                sym, lane = futs[fut]
                try:
                    res = fut.result()
                    if res is not None:
                        results[(sym, lane)] = res
                except (core.ProviderDenied, core.BudgetExhausted, core.HttpStatusError, OSError, ValueError) as exc:
                    errors.append({"symbol": sym, "lane": lane, "error": str(exc)})

    unpublished = [{"symbol": sym, "lane": lane, "reason": (results.get((sym, lane)) or {}).get("status", "not_completed")}
                   for sym, lane in tasks if not (results.get((sym, lane)) or {}).get("published")]
    return {"status": "ok" if not unpublished and not errors else "incomplete", "results": results,
            "errors": errors, "unpublished": unpublished, "stopped": client.stopped, "attempts": client.attempts}


def fetch_binance_snapshots(client, raw_dir):
    """Fetch lightweight universe snapshots with distinct watermarks.

    Acquires: serverTime, exchangeInfo, ticker/24hr, premiumIndex, and fundingInfo
    (the latter returns adjusted contracts only; unadjusted contracts are omitted
    by Binance and handled explicitly by comp01_core.premium_universe_summary).
    """
    out = Path(raw_dir)
    out.mkdir(parents=True, exist_ok=True)
    watermarks = {}

    def _get_save(path, params, tag):
        payload = client.get(path, params, tag=tag)
        watermarks[tag] = utc_now_iso()
        (out / f"{tag}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        return payload

    server_time = _get_save("/fapi/v1/time", {}, "server_time")
    exchange_info = _get_save("/fapi/v1/exchangeInfo", {}, "exchange_info")
    ticker24h = _get_save("/fapi/v1/ticker/24hr", {}, "ticker24h")
    premium_all = _get_save("/fapi/v1/premiumIndex", {}, "premium_all")
    funding_info = _get_save("/fapi/v1/fundingInfo", {}, "funding_info")

    return {
        "cutoff_ms": int(server_time["serverTime"]),
        "watermarks_utc": watermarks,
        "exchange_info": exchange_info,
        "ticker24h": ticker24h,
        "premium_all": premium_all,
        "funding_info": funding_info,
    }
