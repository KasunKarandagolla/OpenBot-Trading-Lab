"""Offline retrospective price and flow export using qualified Collector V4 rows."""
import argparse
from collections import defaultdict
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from collector_v4 import CollectorV4Reader, HARD_MAX_ROWS, V4_LANES, scale_decimal

STEP = V4_LANES['flow']


def qualified_slots(rows, as_of_ms):
    """Discard unqualified and ambiguous slots, including different physical partitions."""
    slots = defaultdict(list)
    for row in rows:
        slots[row['symbol'], row['start_ms']].append(row)
    return {key: group[0] for key, group in slots.items()
            if len(group) == 1 and group[0]['end_ms'] <= as_of_ms
            and CollectorV4Reader.qualified_flow_row(group[0], cutoff_ms=as_of_ms)}


def horizon_summary(slots, symbol, *, start_ms, end_ms, observed_through_ms, reference):
    expected = list(range(start_ms, end_ms, STEP))
    rows = [slots[symbol, ts] for ts in expected if (symbol, ts) in slots]
    complete = observed_through_ms >= end_ms and bool(expected) and len(rows) == len(expected)
    buy = sell = None
    if complete:
        buy = sum(scale_decimal(item['buy_u'], item['qty_scale']) for item in rows)
        sell = sum(scale_decimal(item['sell_u'], item['qty_scale']) for item in rows)
    last = Decimal(rows[-1]['close']) if rows else None
    high = max(Decimal(row['high']) for row in rows) if rows else None
    low = min(Decimal(row['low']) for row in rows) if rows else None

    def bps(price):
        return float((price / reference - 1) * 10_000) if reference and price is not None else None

    return {
        'symbol': symbol, 'window_start_ms': start_ms, 'window_end_ms': end_ms,
        'observed_through_ms': observed_through_ms, 'window_complete': complete,
        'bars_observed': len(rows), 'bars_expected': len(expected),
        'last_observed_end_ms': rows[-1]['end_ms'] if rows else None,
        'return_bps': bps(last), 'upside_excursion_bps': bps(high), 'downside_excursion_bps': bps(low),
        'buy_base_quantity': str(buy) if buy is not None else None,
        'sell_base_quantity': str(sell) if sell is not None else None,
        'imbalance_base_quantity': str(buy - sell) if buy is not None else None,
        'imbalance_ratio': float((buy - sell) / (buy + sell)) if buy is not None and buy + sell else None,
        'flow_status': ('qualified_zero' if buy == sell == 0 else 'qualified') if complete else 'unobserved_or_incomplete',
    }


def export_retrospective(db, *, decision_ms, observed_through_ms, windows_min, publication_ms=None, intake_ms=None):
    anchors = {'decision': decision_ms}
    if publication_ms is not None:
        anchors['publication'] = publication_ms
    if intake_ms is not None:
        anchors['intake'] = intake_ms
    if list(anchors.values()) != sorted(anchors.values()) or max(anchors.values()) > observed_through_ms:
        raise ValueError('Ordered stage times must be within the observation cutoff')
    if not windows_min or any(type(n) is not int or n <= 0 or n % 5 for n in windows_min):
        raise ValueError('Horizons must be positive multiples of five minutes')
    reader = CollectorV4Reader(db, max_rows=HARD_MAX_ROWS)
    uri = Path(db).resolve().as_uri() + '?mode=ro'
    conn = sqlite3.connect(uri, uri=True)
    try:
        symbols = [r[0] for r in conn.execute('SELECT DISTINCT symbol FROM flow_rows ORDER BY symbol')]
    finally:
        conn.close()

    def load(first, end, as_of):
        output = []
        # Query narrow slices so the retained full universe is never truncated silently.
        for start in range(first, end, STEP):
            data = reader.query_flow(start_ms=start, end_ms=start + STEP, cutoff_ms=as_of, now_ms=as_of,
                                     limit=HARD_MAX_ROWS, deduplicate_boots=False)
            if data['truncated']:
                raise ValueError(f'Collector evidence truncated for slot {start}')
            output.extend(data['rows'])
        return qualified_slots(output, as_of)

    stages = {}
    for stage, clock in anchors.items():
        boundary = (clock // STEP) * STEP
        # Exclude a bar spanning the anchor from both input and forward outcome.
        start = ((clock + STEP - 1) // STEP) * STEP
        prior = load(max(0, boundary - max(windows_min) * 60_000), boundary, clock)
        end = min(start + max(windows_min) * 60_000, observed_through_ms // STEP * STEP)
        forward = load(start, end, observed_through_ms)
        references = {}
        for (symbol, _), row in prior.items():
            if symbol not in references or references[symbol]['end_ms'] < row['end_ms']:
                references[symbol] = row
        inputs, outcomes = [], []
        for symbol in symbols:
            reference_row = references.get(symbol)
            reference = Decimal(reference_row['close']) if reference_row else None
            inputs.append({'symbol': symbol, 'reference_close': str(reference) if reference is not None else None,
                           'reference_end_ms': reference_row['end_ms'] if reference_row else None,
                           'reference_available_ms': reference_row['available_ms'] if reference_row else None})
            for minutes in windows_min:
                outcomes.append(horizon_summary(forward, symbol, start_ms=start, end_ms=start + minutes * 60_000,
                                                observed_through_ms=observed_through_ms, reference=reference))
        stages[stage] = {'anchor_ms': clock, 'inputs_as_of_anchor': inputs, 'forward_outcomes': outcomes}
    return {'schema': 'jackal-retrospective-v1', 'symbols': symbols, 'stages': stages,
            'provider_tokens': None, 'provider_usd': None, 'os_wire_bytes': None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--collector-db', required=True, type=Path)
    parser.add_argument('--decision-ms', required=True, type=int)
    parser.add_argument('--publication-ms', type=int)
    parser.add_argument('--intake-ms', type=int)
    parser.add_argument('--observation-ms', required=True, type=int)
    parser.add_argument('--windows-min', nargs='+', type=int, default=(30, 60, 120, 180, 240))
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    result = export_retrospective(args.collector_db, decision_ms=args.decision_ms,
                                  publication_ms=args.publication_ms, intake_ms=args.intake_ms,
                                  observed_through_ms=args.observation_ms, windows_min=args.windows_min)
    with args.output.open('x', encoding='utf-8') as out:
        json.dump(result, out, allow_nan=False)
        out.write('\n')


if __name__ == '__main__':
    main()
