"""Point-in-time features and independent, non-executable discovery ranks."""
from collections import Counter
from hashlib import sha256
from math import isfinite
from statistics import median

from c03_math import frozen_range_chronology, wilder_atr, window
from comp01_core import IV_MS, vwap


LANES = ("15m", "1h", "4h")
SCHEMA = "openbot-opportunity-discovery-v1"
FAMILY_INPUTS = {
    "breakout_acceptance": ("price", "reference_high", "reference_low", "atr", "closes_above", "closes_below"),
    "early_breakout": ("price", "reference_high", "reference_low", "atr", "closes_above", "closes_below"),
    "pre_expansion_pressure": ("price", "reference_high", "reference_low", "atr", "range_ratio", "prior_range_ratio", "volume_ratio"),
    "trend_continuation": ("return_pct", "efficiency"),
    "compression_release": ("range_ratio", "prior_range_ratio", "return_pct", "volume_ratio"),
    "failed_breakout": ("failed_high", "failed_low", "price", "atr", "reference_high", "reference_low"),
    "vwap_reclaim": ("price", "previous_price", "frozen_vwap", "return_pct"),
    "relative_strength": ("relative_pct", "return_pct"),
    "flow_price_divergence": ("flow_delta_fraction", "flow_return_pct"),
    "value_interaction": ("price", "profile_vah", "profile_val", "previous_price"),
    "positioning_change": ("oi_change_pct", "return_pct"),
}
FAMILY_DIRECTIONS = {
    family: ("undetermined",) if family in ("flow_price_divergence", "positioning_change") else ("long", "short")
    for family in FAMILY_INPUTS
}


def number(value):
    return type(value) in (int, float) and isfinite(value)


def ratio(a, b):
    return a / b if number(a) and number(b) and b > 0 else None


def measure_lane(bars, *, lane, cutoff_ms):
    """Use a 24-bar frozen reference and an 8-bar observation."""
    step = IV_MS[lane]
    seg, failure = window(bars, cutoff_ms, need=32)
    if failure:
        return {"status": failure["status"], "reason": failure.get("reason", "insufficient closed history")}
    end = seg[-1]["ct"]
    if end != ((cutoff_ms + 1) // step) * step - 1:
        return {"status": "insufficient", "reason": "stale closed bar", "last_close_ms": end}
    if any(row["ct"] != row["t"] + step - 1 or row["t"] % step for row in seg[-32:]):
        return {"status": "invalid", "reason": "misaligned closed bars", "last_close_ms": end}
    obs, ref = seg[-8:], seg[-32:-8]
    chron = frozen_range_chronology(seg, cutoff_ms=cutoff_ms)
    price, high, low = obs[-1]["c"], chron["ref_high"], chron["ref_low"]

    def price_range(rows):
        return max(r["h"] for r in rows) / min(r["l"] for r in rows) - 1

    ranges = [price_range(ref[i:i + 8]) for i in (0, 8, 16)]
    features = {
        "price": price, "previous_price": obs[-2]["c"],
        "return_pct": chron["obs_ret_pct"], "efficiency": chron["signed_efficiency"],
        "atr": wilder_atr(seg, cutoff_ms=cutoff_ms).get("atr"),
        "volume_ratio": ratio(sum(r["qv"] for r in obs), sum(r["qv"] for r in ref[-8:])),
        "range_ratio": ratio(price_range(obs), median(ranges)),
        "prior_range_ratio": ratio(ranges[-1], median(ranges[:2])),
        "reference_high": high, "reference_low": low, "reference_close_ms": ref[-1]["ct"],
        "closes_above": next((i for i, r in enumerate(reversed(obs)) if r["c"] <= high), len(obs)),
        "closes_below": next((i for i, r in enumerate(reversed(obs)) if r["c"] >= low), len(obs)),
        "failed_high": int(low < price < high and any(r["h"] > high for r in obs[:-1])),
        "failed_low": int(low < price < high and any(r["l"] < low for r in obs[:-1])),
    }
    if all(number(r.get("v")) for r in ref):
        features["frozen_vwap"] = vwap(ref, method="quote_base").get("vwap")
    return {"status": "evaluated", "last_close_ms": end, "features": features}


def aligned_relative_return(features, benchmark, *, close_ms, benchmark_close_ms):
    a, b = features.get("return_pct"), benchmark.get("return_pct")
    if close_ms == benchmark_close_ms and number(a) and number(b):
        return a - b
    return None


def _nomination(family, f):
    """Each family has its own witness, direction and rank."""
    if family == "breakout_acceptance":
        if f["closes_above"] >= 2 and f["price"] > f["reference_high"]:
            displacement = ratio(f["price"] - f["reference_high"], f["atr"])
            return f["closes_above"] + min(displacement or 0, 2) / 4, "long", "consecutive closes above frozen resistance"
        if f["closes_below"] >= 2 and f["price"] < f["reference_low"]:
            displacement = ratio(f["reference_low"] - f["price"], f["atr"])
            return f["closes_below"] + min(displacement or 0, 2) / 4, "short", "consecutive closes below frozen support"
        if f["atr"] > 0 and f["reference_low"] < f["price"] < f["reference_high"]:
            up = (f["reference_high"] - f["price"]) / f["atr"]
            down = (f["price"] - f["reference_low"]) / f["atr"]
            if up < down and up <= 0.5:
                return 1 - up, "long", "near frozen resistance, acceptance unconfirmed"
            if down < up and down <= 0.5:
                return 1 - down, "short", "near frozen support, acceptance unconfirmed"
    if family == "early_breakout":
        if 1 <= f["closes_above"] <= 2 and f["price"] > f["reference_high"]:
            displacement = ratio(f["price"] - f["reference_high"], f["atr"])
            return 1.0 + min(displacement or 0, 2) / 4, "long", "early breakout: 1-2 closes above frozen resistance"
        if 1 <= f["closes_below"] <= 2 and f["price"] < f["reference_low"]:
            displacement = ratio(f["reference_low"] - f["price"], f["atr"])
            return 1.0 + min(displacement or 0, 2) / 4, "short", "early breakout: 1-2 closes below frozen support"
    if family == "pre_expansion_pressure":
        if f["range_ratio"] <= 0.90 and f["prior_range_ratio"] <= 0.85 and f["atr"] > 0 and f["reference_low"] < f["price"] < f["reference_high"]:
            up = (f["reference_high"] - f["price"]) / f["atr"]
            down = (f["price"] - f["reference_low"]) / f["atr"]
            if up < down and up <= 0.5:
                return max(0.01, (1.0 - up) * (1.0 - min(f["range_ratio"], 0.99))), "long", "compressed range near resistance; pressure unconfirmed without flow/volume/positioning"
            if down < up and down <= 0.5:
                return max(0.01, (1.0 - down) * (1.0 - min(f["range_ratio"], 0.99))), "short", "compressed range near support; pressure unconfirmed without flow/volume/positioning"
    if family == "trend_continuation":
        efficiency = f["efficiency"]
        if abs(efficiency) >= 0.55 and efficiency * f["return_pct"] > 0:
            return abs(efficiency), "long" if efficiency > 0 else "short", "directional close path"
    if family == "compression_release":
        if f["prior_range_ratio"] <= 0.75 and f["range_ratio"] >= 1.25 and f["volume_ratio"] >= 1 and f["return_pct"]:
            return f["range_ratio"], "long" if f["return_pct"] > 0 else "short", "range and volume expanded after a quiet reference window"
    if family == "failed_breakout" and f["failed_high"] != f["failed_low"]:
        distance = (f["reference_high"] - f["price"]) if f["failed_high"] else (f["price"] - f["reference_low"])
        strength = ratio(distance, f["atr"])
        if strength is not None and strength > 0:
            return strength, "short" if f["failed_high"] else "long", "prior breach followed by a close inside frozen range"
    if family == "vwap_reclaim" and f["frozen_vwap"] > 0:
        if f["previous_price"] < f["frozen_vwap"] <= f["price"] and f["return_pct"] > 0:
            return f["price"] / f["frozen_vwap"] - 1, "long", "closed reclaim of frozen quote/base VWAP"
        if f["previous_price"] > f["frozen_vwap"] >= f["price"] and f["return_pct"] < 0:
            return 1 - f["price"] / f["frozen_vwap"], "short", "closed loss of frozen quote/base VWAP"
    if family == "relative_strength":
        relative = f["relative_pct"]
        if abs(relative) >= 0.25 and relative * f["return_pct"] > 0:
            return abs(relative), "long" if relative > 0 else "short", "absolute and benchmark-relative returns agree"
    if family == "flow_price_divergence":
        delta = f["flow_delta_fraction"]
        if abs(delta) >= 0.15 and delta * f["flow_return_pct"] < 0:
            return abs(delta), "undetermined", "executed aggression and displacement disagree"
    if family == "value_interaction" and 0 < f["profile_val"] < f["profile_vah"]:
        if f["previous_price"] <= f["profile_vah"] < f["price"]:
            return f["price"] / f["profile_vah"] - 1, "long", "close crossed above frozen value"
        if f["previous_price"] >= f["profile_val"] > f["price"] > 0:
            return f["profile_val"] / f["price"] - 1, "short", "close crossed below frozen value"
    if family == "positioning_change" and f["return_pct"] and abs(f["oi_change_pct"]) >= 1:
        return abs(f["oi_change_pct"]), "undetermined", "open interest changed alongside price"
    return None


def _comparison_evidence(family, direction, features):
    """Order equally ranked observations for presentation, without adding rank precision."""
    if family == "breakout_acceptance":
        side, boundary = (1, "reference_high") if direction == "long" else (-1, "reference_low")
        displacement = ratio(side * (features["price"] - features[boundary]), features["atr"])
        fields = (displacement, features.get("volume_ratio"))
    elif family == "flow_price_divergence":
        fields = (abs(features["flow_return_pct"]),)
    elif family in ("trend_continuation", "relative_strength", "positioning_change"):
        fields = (abs(features["return_pct"]),)
    else:
        fields = (features.get("volume_ratio"),)
    return tuple(-value if number(value) else float("inf") for value in fields)


def _mark_lower_lane_drift(by_symbol):
    for rows in by_symbol.values():
        reference = rows.get("4h")
        if reference is None:
            continue
        newer = max((r for lane, r in rows.items() if lane != "4h"
                     and r["last_close_ms"] > reference["last_close_ms"]),
                    key=lambda r: (r["last_close_ms"], -IV_MS[r["lane"]]), default=None)
        if newer is None:
            continue
        multiple = ratio(newer["features"].get("price"), reference["features"].get("price"))
        if multiple is not None:
            reference["lower_lane_drift"] = {
                "lane": newer["lane"], "last_close_ms": newer["last_close_ms"],
                "evidence_sha256": newer.get("evidence_sha256"),
                "return_since_4h_close_pct": 100 * (multiple - 1),
            }


def rank_population(rows, *, eligible_symbols, lanes, cutoff_ms):
    """Preserve full denominators, rank within each family/lane/direction."""
    symbols = sorted(set(eligible_symbols))
    lanes = tuple(dict.fromkeys(lanes))
    expected = {(s, lane) for s in symbols for lane in lanes}
    by_key = {}
    for row in rows:
        key = (row["symbol"], row["lane"])
        if key not in expected or key in by_key:
            raise ValueError("population rows must have unique in-scope symbol/lane pairs")
        by_key[key] = row
    out, matches, evaluated_by_symbol = [], {}, {}
    coverage = {lane: Counter() for lane in lanes}
    families = {lane: {f: Counter(eligible=0, nominated=0, unavailable=0) for f in FAMILY_INPUTS} for lane in lanes}
    for s, lane in sorted(expected):
        row = dict(by_key.get((s, lane), {"symbol": s, "lane": lane, "status": "unavailable", "reason": "missing lane"}))
        end = ((cutoff_ms + 1) // IV_MS[lane]) * IV_MS[lane] - 1
        if row["status"] == "evaluated" and row.get("last_close_ms") != end:
            row.update(status="insufficient", reason="stale, forming or unmatched close")
            row.pop("features", None)
        coverage[lane][row["status"]] += 1
        features = row.get("features", {}) if row["status"] == "evaluated" else {}
        if row["status"] == "evaluated":
            evaluated_by_symbol.setdefault(s, {})[lane] = row
        nominations = {}
        for family, fields in FAMILY_INPUTS.items():
            counts = families[lane][family]
            if not all(number(features.get(field)) for field in fields):
                counts["unavailable"] += 1
                continue
            counts["eligible"] += 1
            finding = _nomination(family, features)
            if finding is not None:
                strength, direction, reason = finding
                item = {"strength": strength, "direction": direction, "reason": reason}
                if family == "breakout_acceptance":
                    closes = features.get("closes_above", 0) if direction == "long" else features.get("closes_below", 0)
                    item["lifecycle_stage"] = (
                        "pre_expansion" if closes == 0 else
                        "early" if closes <= 2 else
                        "developing" if closes <= 5 else
                        "mature"
                    )
                elif family == "early_breakout":
                    item["lifecycle_stage"] = "early"
                elif family == "pre_expansion_pressure":
                    item["lifecycle_stage"] = "pre_expansion"
                    sup = {
                        k: features[k]
                        for k in ("volume_ratio", "flow_delta_fraction", "oi_change_pct", "relative_pct")
                        if number(features.get(k))
                    }
                    if sup:
                        item["supporting_evidence"] = sup
                nominations[family] = item
                matches.setdefault((lane, family, direction), []).append((s, item))
                counts["nominated"] += 1
        row["nominations"] = nominations
        row["investigation_status"] = ("defer_price_evidence" if row["status"] != "evaluated" else
                                       "compare_and_check_liquidity" if nominations else "no_family_match")
        out.append(row)
    _mark_lower_lane_drift(evaluated_by_symbol)
    for (lane, family, direction), peers in matches.items():
        def comparison_key(pair):
            symbol, item = pair
            features = evaluated_by_symbol[symbol][lane]["features"]
            # Exact observational ties rotate deterministically with the evidence cutoff.
            fallback = sha256(f"{cutoff_ms}|{lane}|{family}|{direction}|{symbol}".encode()).digest()
            return (-item["strength"], _comparison_evidence(family, direction, features), fallback)

        peers.sort(key=comparison_key)
        ties = Counter(item["strength"] for _, item in peers)
        previous, rank = None, 0
        for position, (_, item) in enumerate(peers, 1):
            if item["strength"] != previous:
                previous, rank = item["strength"], position
            item["rank"] = rank
            item["comparison_order"] = position
            item["peer_count"] = len(peers)
            item["tie_count"] = ties[item["strength"]]
    return {
        "schema": SCHEMA, "cutoff_ms": cutoff_ms, "eligible_symbols": len(symbols),
        "processed_symbols": len({r["symbol"] for r in out if r["status"] == "evaluated"}),
        "lane_coverage": {lane: {"requested": len(symbols), **counts} for lane, counts in coverage.items()},
        "family_coverage": {
            lane: {family: dict(counts, status=(
                "unavailable" if counts["eligible"] == 0 else "partial" if counts["unavailable"] else "observed"
            )) for family, counts in counters.items()} for lane, counters in families.items()
        },
        "rows": out,
    }


def investigation_preview(population, limit=3):
    groups = {}
    for row in population["rows"]:
        for family, nomination in row["nominations"].items():
            key = (row["lane"], family, nomination["direction"])
            groups.setdefault(key, []).append({"symbol": row["symbol"], **nomination})
    return [
        {"lane": lane, "family": family, "direction": direction,
         "leaders": sorted(items, key=lambda item: item["comparison_order"])[:limit],
         "omitted": max(0, len(items) - limit)}
        for (lane, family, direction), items in sorted(groups.items())
    ]


def preview_symbol_comparisons(population, family_preview):
    """Show overlapping nominations and lower-lane drift for the same preview symbols."""
    symbols = {entry["symbol"] for group in family_preview for entry in group["leaders"]}
    rows = [
        [row["symbol"], row["lane"], family, nomination["direction"], nomination["rank"]]
        for row in population["rows"] if row["symbol"] in symbols
        for family, nomination in row["nominations"].items()
    ]
    drift = {
        row["symbol"]: row["lower_lane_drift"]
        for row in population["rows"] if row["symbol"] in symbols and "lower_lane_drift" in row
    }
    return {"columns": ["symbol", "lane", "family", "direction", "rank"],
            "rows": rows, "drift_since_4h_close": drift}


def collector_window_facts(card, *, mode=None, observation_cutoff_ms=None, decision_ms=None):
    """Compact view of a qualified V4 aggregate and its exact proof reference."""
    timing = {key: card.get(key) for key in (
        "start_ms", "end_ms", "availability_ms", "retrieved_after_cutoff",
        "source_publication_ms", "receipt_ms", "retrieved_ms",
        "observed_minutes", "expected_minutes", "proof_sha256", "quality",
        "shard", "partial_reasons", "gaps_in_window", "degraded_row_count",
    )}
    if (card.get("status") != "evaluated" or
            card.get("source_class") != "collector_v4_binance_usdm_aggtrade" or
            not card.get("proof_sha256") or type(card.get("expected_minutes")) is not int or
            card["expected_minutes"] <= 0 or card.get("observed_minutes") != card["expected_minutes"] or
            card.get("quality") in ("partial", "missing", "unavailable", "unknown", "stale", "evicted", "quarantined") or
            card.get("multipart_complete") is False or
            card.get("partial_reasons") or card.get("cross_boot_overlap") or card.get("gaps_in_window")):
        quality = card.get("quality")
        if quality in ("stale", "evicted"):
            input_status = "expired"
        elif card.get("status") == "evaluated" and card.get("source_class") != "collector_v4_binance_usdm_aggtrade":
            input_status = "unsupported"
        elif quality not in ("unavailable", "missing", None) and (
            quality == "partial" or card.get("partial_reasons") or card.get("gaps_in_window")
            or card.get("multipart_complete") is False
        ):
            input_status = "partial"
        else:
            input_status = "unavailable"
        return {"status": "unavailable", "input_status": input_status, **timing,
                "reason": card.get("reason") or "window is incomplete or unqualified"}
    if mode not in (None, "archive_reconstruction", "strict_asof", "live_closed"):
        raise ValueError("unknown Collector V4 evidence mode")
    start, end = timing["start_ms"], timing["end_ms"]
    available, receipt = timing["availability_ms"], timing["receipt_ms"]
    timing["evidence_mode"] = mode
    timing["decision_ms"] = decision_ms
    timing["observation_cutoff_ms"] = observation_cutoff_ms
    reason = None
    if (mode is not None or decision_ms is not None or observation_cutoff_ms is not None) and (
        type(start) is not int or type(end) is not int or not 0 <= start < end
    ):
        reason = "missing or invalid observation window"
    # Native candle cutoffs are inclusive, and Collector window ends are exclusive.
    elif observation_cutoff_ms is not None and end > observation_cutoff_ms + 1:
        reason = "window contains observations after cutoff"
    elif mode == "strict_asof":
        boundary = observation_cutoff_ms if decision_ms is None else decision_ms
        if type(boundary) is not int or type(receipt) is not int or receipt < end:
            reason = "historical decision-time receipt is unproved"
        elif (receipt > boundary or (type(available) is int and available > boundary) or
              (type(timing["source_publication_ms"]) is int and timing["source_publication_ms"] > boundary)):
            reason = "evidence became available after historical decision"
    elif mode != "archive_reconstruction":
        if card.get("availability_known") is not True or type(available) is not int:
            reason = "window availability is unknown"
        elif decision_ms is not None and any(
            type(timing[key]) is int and timing[key] > decision_ms
            for key in ("availability_ms", "source_publication_ms", "receipt_ms", "retrieved_ms")
        ):
            reason = "evidence became available after live decision"
    if reason:
        return {"status": "unavailable", "input_status": "unavailable", **timing, "reason": reason}
    delta = card.get("delta_fraction")
    first, last = card.get("first_open_display"), card.get("last_close_display")
    displacement = ratio(last, first)
    return {
        "status": "evaluated", "input_status": "qualified", **timing,
        "delta_fraction": ratio(*delta) if isinstance(delta, (list, tuple)) and len(delta) == 2 else None,
        "return_pct": 100 * (displacement - 1) if displacement is not None else None,
        "executed_vwap_price": card.get("vwap_price_display"),
        "value": card.get("profile_prices_display"),
        "footprint": card.get("footprint_imbalance_summary"),
        "extreme_aggression": card.get("extreme_aggression_summary"),
        "interpretation_limit": "Observed aggregate flow. Level summaries carry no trade ordering, hidden-liquidity or execution inference.",
    }


def validate_comparison(decisions, *, symbols, load, run_id, cutoff_ms, manifest_sha256, mode=None):
    """Validate submitted comparison citations without attributing model comprehension."""
    if not isinstance(decisions, list) or len(decisions) > 48:
        raise ValueError("comparative_decisions must contain up to 48 dispositions")
    seen, checked, by_handle = set(), [], {}
    for decision in decisions:
        if not isinstance(decision, dict):
            raise ValueError("comparison disposition must be an object")
        symbol, disposition = decision.get("symbol"), decision.get("disposition")
        if not isinstance(symbol, str) or symbol not in symbols or symbol in seen:
            raise ValueError("comparison requires unique eligible symbols")
        if disposition not in ("develop", "monitor", "reserve", "reject", "defer"):
            raise ValueError("invalid comparison disposition")
        reason, rival = decision.get("reason"), decision.get("alternative")
        if not all(isinstance(text, str) and text.strip() and len(text) <= 600 for text in (reason, rival)):
            raise ValueError("comparison requires a bounded reason and alternative")
        handles = decision.get("evidence_handles")
        if not isinstance(handles, list) or not 1 <= len(handles) <= 8:
            raise ValueError("comparison requires 1 to 8 decision evidence handles")
        covers_symbol = False
        for handle in handles:
            if not isinstance(handle, str):
                raise ValueError("decision evidence handle must be text")
            if handle not in by_handle:
                artifact = load(handle)
                provenance = artifact["provenance"]
                if (provenance.get("run_id"), provenance.get("cutoff_ms"), provenance.get("manifest_sha256")) != (
                    run_id, cutoff_ms, manifest_sha256,
                ):
                    raise ValueError("comparison evidence does not match run and cutoff")
                raw_collector = provenance.get("tool") in ("collector_cards", "collector_market")
                if raw_collector:
                    by_handle[handle] = ({
                        r["symbol"] for r in artifact["rows"]
                        if collector_window_facts(
                            r, mode=mode, observation_cutoff_ms=cutoff_ms,
                            decision_ms=provenance.get("created_ms") if mode=="live_closed" else None,
                        )["status"] == "evaluated"
                    }, True)
                elif mode == "strict_asof":
                    by_handle[handle] = ({
                        r.get("symbol") for r in artifact["rows"]
                        if provenance.get("mode")==mode and r.get("status")=="evaluated"
                    }, False)
                else:
                    by_handle[handle] = ({r.get("symbol") for r in artifact["rows"] if isinstance(r, dict)}, False)
            eligible_symbols, raw_collector = by_handle[handle]
            if symbol not in eligible_symbols:
                if mode == "strict_asof":
                    raise ValueError("decision citation lacks strict historical evidence for the named symbol")
                if raw_collector:
                    raise ValueError("decision citation lacks qualified Collector V4 evidence for the named symbol")
            covers_symbol |= symbol in eligible_symbols
        if not covers_symbol:
            raise ValueError("comparison evidence must include the named symbol")
        seen.add(symbol)
        checked.append({"symbol": symbol, "disposition": disposition, "reason": reason, "alternative": rival,
                        "evidence_handles": list(dict.fromkeys(handles)),
                        "attribution": "cited by decision author; material influence not independently observed"})
    return checked


def map_nomination_lifecycle_stage(family, nomination, *, features=None):
    """Map an existing discovery nomination into canonical WP10 lifecycle stages.

    Pure projection helper; never modifies nomination scores, ranks, or counts.
    """
    nom = nomination if isinstance(nomination, dict) else {}
    f = features if isinstance(features, dict) else {}
    raw_stage = nom.get("lifecycle_stage")
    if raw_stage in (
        "early_compression", "developing_migration", "pre_expansion",
        "active_expansion", "mature_extended", "exhausted_or_failed", "unknown",
    ):
        return raw_stage
    if family == "failed_breakout" or f.get("failed_high") or f.get("failed_low"):
        return "exhausted_or_failed"
    if family == "pre_expansion_pressure":
        return "pre_expansion"
    if family in ("early_breakout", "compression_release") or raw_stage == "early":
        return "active_expansion"
    if raw_stage == "developing" or family in ("value_interaction", "vwap_reclaim", "trend_continuation"):
        return "developing_migration"
    if raw_stage == "mature":
        return "mature_extended"
    rr, prr = f.get("range_ratio"), f.get("prior_range_ratio")
    if number(rr) and number(prr) and rr <= 0.75 and prr <= 0.85:
        return "early_compression"
    return "unknown"
