"""Bounded, local-only emerging opportunity discovery and focused-run claims."""
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from c03_acquisition import _file_lock
from c03_evidence import write_json

STEP_MS = 300_000
LOOKBACK_STEPS = 9
MAX_AGE_MS = 4 * STEP_MS
EXPIRY_MS = 12 * STEP_MS
MIN_SCAN_MS = 60_000
MAX_PENDING = 12
MAX_BOOK = 96
MAX_DEFERRED = MAX_BOOK - MAX_PENDING
STATE_FILE = "dynamic_opportunities.json"


def _witnesses(rows):
    """Compare disjoint three-interval windows on one unchanged collector grid."""
    first, current = rows[:3], rows[3:]
    prior_high = max(r["high_u"] for r in first)
    prior_low = min(r["low_u"] for r in first)
    start, close = current[0]["open_u"], current[-1]["close_u"]
    change = close / start - 1
    prior_change = first[-1]["close_u"] / first[0]["open_u"] - 1
    buy = sum(r["buy_u"] for r in current)
    sell = sum(r["sell_u"] for r in current)
    delta = (buy - sell) / (buy + sell) if buy + sell else None
    prior_quote = sum(r["quote_u"] for r in first)
    current_quote = sum(r["quote_u"] for r in current)
    volume_ratio = current_quote / prior_quote if prior_quote else None
    hits = {}
    if prior_high > prior_low:
        if close > prior_high and current[-2]["close_u"] > prior_high:
            hits["closed_breakout:long"] = close / prior_high - 1
        if close < prior_low and current[-2]["close_u"] < prior_low:
            hits["closed_breakout:short"] = prior_low / close - 1
        if prior_low < close < prior_high:
            upper_breach = any(r["high_u"] > prior_high for r in current[:-1])
            lower_breach = any(r["low_u"] < prior_low for r in current[:-1])
            if upper_breach != lower_breach:
                hits["failed_breakout:short" if upper_breach else "failed_breakout:long"] = abs(change)
    if delta is not None and abs(delta) >= 0.20 and abs(change) >= 0.001 and delta * change < 0:
        hits["flow_price_divergence:undetermined"] = abs(delta)
    prior_range = (prior_high - prior_low) / first[0]["open_u"]
    current_range = (max(r["high_u"] for r in current) - min(r["low_u"] for r in current)) / start
    if prior_range > 0 and current_range >= 1.5 * prior_range and volume_ratio is not None and volume_ratio >= 1.5 and abs(change) >= 0.003:
        hits["range_expansion:long" if change > 0 else "range_expansion:short"] = current_range / prior_range
    return hits, {
        "start_ms": first[0]["start_ms"], "end_ms": current[-1]["end_ms"],
        "availability_ms": max(r["available_ms"] for r in rows),
        "return_pct": 100 * change, "prior_return_pct": 100 * prior_change, "delta_fraction": delta,
        "quote_volume_ratio": volume_ratio, "prior_range_fraction": prior_range,
        "observed_range_fraction": current_range, "proof_sha256": hashlib.sha256(
            json.dumps([(r["start_ms"], r["revision"], r["receipt_sha256"]) for r in rows],
                       separators=(",", ":")).encode()
        ).hexdigest(),
    }


def qualified_population(result, *, now_ms):
    """An ambiguous or incomplete tile produces no negative observation."""
    if result.get("truncated"):
        return {}, "truncated"
    grouped = defaultdict(lambda: defaultdict(list))
    for row in result.get("rows", []):
        grouped[row["symbol"]][row["start_ms"]].append(row)
    population = {}
    for symbol, by_start in grouped.items():
        latest = max(by_start)
        for start in sorted(by_start, reverse=True):
            end = start + STEP_MS
            if now_ms - end > MAX_AGE_MS:
                break
            starts = range(start - 5 * STEP_MS, end, STEP_MS)
            tiles = [by_start.get(t, []) for t in starts]
            if any(len(tile) != 1 for tile in tiles):
                continue
            rows = [tile[0] for tile in tiles]
            if any(r.get("quality") not in ("observed_contiguous", "complete", "correction", "verified_zero_trade") or
                   r.get("interval_ms") != STEP_MS or r.get("observed_minutes") != 5 or
                   not r.get("multipart_complete") or not r.get("availability_known") or
                   not r.get("receipt_sha256") or r.get("off_tick_count") != 0 or
                   not all(type(r.get(k)) is int and r[k] > 0 for k in ("open_u", "high_u", "low_u", "close_u")) or
                   r["end_ms"] != r["start_ms"] + STEP_MS or not r["end_ms"] <= r["available_ms"] <= now_ms
                   for r in rows):
                continue
            grid = {(r["shard"], r["boot_id"], r["price_scale"], r["qty_scale"], r["tick_units"], r["metadata_epoch"]) for r in rows}
            if len(grid) != 1:
                continue
            hits, evidence = _witnesses(rows)
            evidence["later_tile_unqualified"] = start != latest
            population[symbol] = {"hits": hits, "evidence": evidence}
            break
    btc = population.get("BTCUSDT")
    if btc is not None:
        for symbol, observed in population.items():
            evidence, benchmark = observed["evidence"], btc["evidence"]
            if symbol == "BTCUSDT" or evidence["end_ms"] != benchmark["end_ms"]:
                continue
            relative = evidence["return_pct"] - benchmark["return_pct"]
            prior = evidence["prior_return_pct"] - benchmark["prior_return_pct"]
            evidence["btc_relative_pct"] = relative
            if abs(relative) >= 0.5 and relative * evidence["return_pct"] > 0 and abs(relative - prior) >= 0.5:
                observed["hits"]["relative_rotation:long" if relative > 0 else "relative_rotation:short"] = abs(relative)
    return population, "evaluated" if population else "no_qualified_windows"


def read_queue(state_dir):
    path = Path(state_dir) / STATE_FILE
    if not path.is_file():
        return {"schema": 1, "cursors": {}, "active": {}, "candidates": {}}
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("schema") != 1:
        raise ValueError("unsupported dynamic opportunity queue schema")
    return state


def _expire(state, now_ms):
    for candidate in state["candidates"].values():
        if candidate["expires_ms"] <= now_ms and candidate["status"] in ("pending_investigation", "investigating"):
            candidate["status"] = "expired"


def _advance(state, population, *, now_ms, retention):
    _expire(state, now_ms)
    queue = state["candidates"]
    active = state["active"]
    cursors = state["cursors"]
    deferred = defaultdict(dict)
    for lead in state.get("deferred", []):
        if now_ms - lead["evidence"]["end_ms"] > MAX_AGE_MS:
            retention["deferred_expired"] += 1
        else:
            deferred[lead["symbol"]][lead["key"]] = lead
    for symbol, observation in population.items():
        evidence = observation["evidence"]
        end = evidence["end_ms"]
        old_end = cursors.get(symbol, 0)
        if end <= old_end:
            continue
        cursors[symbol] = end
        active_families = active.setdefault(symbol, {})
        hits = observation["hits"]
        if not evidence["later_tile_unqualified"]:
            for key in list(active_families):
                if key not in hits:
                    active_families.pop(key)
            for key in list(deferred.get(symbol, {})):
                comparable = not key.startswith("relative_rotation:") or "btc_relative_pct" in evidence
                if comparable and key not in hits:
                    del deferred[symbol][key]
                    retention["deferred_disconfirmed"] += 1
        for key, strength in hits.items():
            previous = active_families.get(key)
            if previous and strength <= previous["strength"] * 1.3:
                continue
            if previous and queue.get(previous["id"], {}).get("status") in ("investigating", "pending_investigation"):
                continue
            lead = deferred[symbol].get(key)
            if lead is None or strength > lead["strength"] * 1.3:
                deferred[symbol][key] = {"symbol": symbol, "key": key, "strength": strength, "evidence": evidence}
    groups = defaultdict(list)
    for leads in deferred.values():
        for key, item in leads.items():
            groups[key].append(item)
    for items in groups.values():
        items.sort(key=lambda item: (-item["strength"], item["symbol"]))
    # Round-robin across incomparable families, with at most two new investigations per poll.
    already = sum(c["status"] in ("investigating", "pending_investigation") for c in queue.values())
    slots = max(0, min(2, MAX_PENDING - already))
    created = 0
    group_order = sorted(groups)
    if group_order:
        offset = state.get("next_family_offset", 0) % len(group_order)
        group_order = group_order[offset:] + group_order[:offset]
        state["next_family_offset"] = (offset + slots) % len(group_order)
    # Fill the existing admission slots first. Keep the next best bounded set
    # using the same cross-family rotation, without latching unadmitted leads.
    ordered = []
    for level in range(max(map(len, groups.values()), default=0)):
        for key in group_order:
            if level < len(groups[key]):
                ordered.append(groups[key][level])
    for lead in ordered[:slots]:
        symbol, key, strength, evidence = (lead[k] for k in ("symbol", "key", "strength", "evidence"))
        event_id = hashlib.sha256(f"{symbol}|{key}|{evidence['end_ms']}".encode()).hexdigest()[:32]
        family, direction = key.split(":")
        queue[event_id] = {
            "id": event_id, "symbol": symbol, "family": family, "direction_hint": direction,
            "status": "pending_investigation", "evidence": evidence, "strength": strength,
            "expires_ms": evidence["end_ms"] + EXPIRY_MS, "execution_authorized": False,
        }
        active[symbol][key] = {"strength": strength, "id": event_id}
        created += 1
    state["deferred"] = ordered[created:created + MAX_DEFERRED]
    retention["deferred"] = len(state["deferred"])
    retention["deferred_evicted_capacity"] = max(0, len(ordered) - created - MAX_DEFERRED)
    for symbol, end in list(cursors.items()):
        if now_ms - end > 2 * EXPIRY_MS:
            del cursors[symbol]
            active.pop(symbol, None)
    for key in sorted(queue, key=lambda k: (queue[k]["expires_ms"], k)):
        if len(queue) <= MAX_BOOK:
            break
        if queue[key]["status"] not in ("investigating", "pending_investigation"):
            del queue[key]
    return created


def poll(state_dir, reader, *, now_ms, stop_event=None):
    """Read one bounded local batch after checking the existing research lease."""
    from active_research_lock import inspect_lease

    root = Path(state_dir)
    def stopped():
        return stop_event is not None and stop_event.is_set()

    if stopped():
        return {"status": "cancelled"}
    lease = inspect_lease(root, current_ms=now_ms)
    if lease["locked"] or lease["corrupt"]:
        return {"status": "research_active"}
    with _file_lock(root / "dynamic_opportunities.lock", timeout_s=1):
        if stopped():
            return {"status": "cancelled"}
        state = read_queue(root)
        if now_ms - state.get("last_scan_ms", -MIN_SCAN_MS) < MIN_SCAN_MS:
            return {"status": "rate_limited"}
        end = now_ms // STEP_MS * STEP_MS
        start = max(0, end - LOOKBACK_STEPS * STEP_MS)
        if end <= start:
            return {"status": "insufficient_clock"}
        result = reader.query_flow(start_ms=start, end_ms=end, cutoff_ms=now_ms, now_ms=now_ms, limit=9_000)
        if stopped():
            return {"status": "cancelled"}
        population, status = qualified_population(result, now_ms=now_ms)
        retention = dict(deferred_expired=0, deferred_disconfirmed=0)
        created = _advance(state, population, now_ms=now_ms, retention=retention)
        state["last_scan_ms"] = now_ms
        state["last_scan"] = {"status": status, "qualified": len(population), "created": created, "rows": len(result.get("rows", [])), **retention}
        lease = inspect_lease(root, current_ms=now_ms)
        if lease["locked"] or lease["corrupt"]:
            return {"status": "research_active"}
        if stopped():
            return {"status": "cancelled"}
        write_json(root / STATE_FILE, state)
        return state["last_scan"]


def claim(state_dir, event_id, *, run_id, now_ms):
    """Reserve one live candidate for an already-fenced targeted run."""
    root = Path(state_dir)
    with _file_lock(root / "dynamic_opportunities.lock", timeout_s=1):
        state = read_queue(root)
        candidate = state["candidates"].get(event_id)
        if not candidate or candidate["status"] != "pending_investigation" or candidate["expires_ms"] <= now_ms:
            raise ValueError("dynamic candidate is absent, expired or already investigated")
        candidate.update(status="investigating", run_id=run_id, claimed_ms=now_ms)
        write_json(root / STATE_FILE, state)
        return candidate


def complete(state_dir, event_id, *, run_id, status, now_ms):
    if status not in ("monitor_only", "promoted", "rejected", "pending_investigation"):
        raise ValueError("invalid dynamic decision")
    root = Path(state_dir)
    with _file_lock(root / "dynamic_opportunities.lock", timeout_s=1):
        state = read_queue(root)
        candidate = state["candidates"].get(event_id)
        if not candidate or candidate["status"] != "investigating" or candidate.get("run_id") != run_id:
            return False
        if status != "promoted" and candidate["expires_ms"] <= now_ms:
            status = "expired"
        candidate.update(status=status, decided_ms=now_ms)
        if status == "pending_investigation":
            candidate.pop("run_id", None)
        write_json(root / STATE_FILE, state)
        return True
