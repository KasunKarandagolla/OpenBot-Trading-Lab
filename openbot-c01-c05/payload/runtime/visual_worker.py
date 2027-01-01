"""Neutral context-isolated visual worker packet builder & C2 disagreement adjudication helper.

Ensures:
- C1 receives ONLY neutral factual chart metadata + VISUAL_ANALYST_SKILL.md + chart image paths.
- Upstream thesis, directional bias, ranking, entry/stop/target, and C01 prose are stripped.
- C2 adjudication records exact verdict ('confirmed' | 'refuted_by_exact_math' | 'preserved_as_unresolved_tension')
  bound to retained numerical handles.
- Visual worker failure is never fatal when numerical evidence suffices.
"""
import hashlib
import re
from pathlib import Path

SKILL_FILENAME = 'VISUAL_ANALYST_SKILL.md'
ADJUDICATION_VERDICTS = frozenset({'confirmed', 'refuted_by_exact_math', 'preserved_as_unresolved_tension'})

ALLOWED_NEUTRAL_KEYS = frozenset({
    'path', 'sha256', 'width', 'height', 'display_symbol', 'timeframe',
    'bar_count', 'cutoff_ms', 'cutoff_utc', 'venue_market', 'oi_unit',
    'oi_pct_chg', 'vp_rendered', 'vp_status', 'vp_window', 'indicator_legend',
    'footprint_rendered', 'footprint_status', 'footprint_window',
    'footprint_bin_width', 'footprint_truncated', 'footprint_capped',
    'footprint_units', 'multi_candle_supported',
    'renderer_version', 'grid', 'qualification_banner', 'missing_inputs',
    'capabilities_rendered', 'historical_resting_l2_reconstructed',
    'execution_authorized', 'sidecar_path',
})

FORBIDDEN_THESIS_KEYS = frozenset({
    'thesis', 'bias', 'direction', 'ranking', 'rank', 'score', 'tier',
    'priority', 'entry', 'stop', 'target', 'invalidation', 'market_context',
    'c01_prose', 'c02_output', 'recommendation', 'verdict', 'rationale',
    'scenario_geometry', 'scenario', 'obstacle', 'destination', 'future_return',
    'outcome', 'pnl',
})

EXPECTED_C1_SECTIONS = (
    'Visual Regime',
    'Stage, Maturity',
    'Participation, Auction',
    'Cross-Timeframe Tension',
    'Primary Visual Interpretation',
    'Visual Limits',
)


def load_visual_analyst_skill():
    p = Path(__file__).resolve().parent / SKILL_FILENAME
    return p.read_text(encoding='utf-8')


def build_neutral_c1_packet(chart_records, *, mask_tickers=None, extra_neutral_legend=None):
    """Construct a thesis-free packet for independent C1 visual worker invocation.

    Refuses/strips any thesis-bearing or ranking metadata.
    """
    if not chart_records:
        raise ValueError('at least one rendered chart is required')
    sanitized_charts = []
    stripped_keys = set()
    for rec in chart_records:
        if not isinstance(rec, dict):
            raise ValueError('chart record must be a dict')
        for k in rec:
            if k.lower() in FORBIDDEN_THESIS_KEYS:
                stripped_keys.add(k)
        sym = rec.get('display_symbol') or rec.get('symbol')
        if mask_tickers and rec.get('symbol') in mask_tickers:
            sym = mask_tickers[rec['symbol']]
        elif mask_tickers and sym in mask_tickers:
            sym = mask_tickers[sym]
        vp_meta = rec.get('vp_meta') or {}
        vp_window = vp_meta.get('price_range') if rec.get('vp_rendered') else None
        legend = [p.get('name') for p in rec.get('panels', []) if isinstance(p, dict) and p.get('name')]
        if extra_neutral_legend:
            legend.extend(extra_neutral_legend)
        item = {
            'path': str(rec['path']),
            'sha256': rec.get('sha256'),
            'width': rec.get('width'),
            'height': rec.get('height'),
            'display_symbol': sym,
            'timeframe': rec.get('timeframe'),
            'bar_count': rec.get('bar_count'),
            'cutoff_ms': rec.get('cutoff_ms'),
            'cutoff_utc': rec.get('cutoff_utc'),
            'venue_market': rec.get('venue_market', 'Binance USD-M Perpetual'),
            'oi_unit': rec.get('oi_unit'),
            'vp_rendered': bool(rec.get('vp_rendered')),
            'vp_status': rec.get('vp_status'),
            'vp_window': vp_window,
            'footprint_rendered': bool(rec.get('footprint_rendered')),
            'footprint_status': rec.get('footprint_status'),
            'footprint_window': rec.get('footprint_window'),
            'footprint_bin_width': rec.get('footprint_bin_width'),
            'footprint_truncated': bool(rec.get('footprint_truncated')) if rec.get('footprint_rendered') else None,
            'footprint_capped': bool(rec.get('footprint_capped')) if rec.get('footprint_rendered') else None,
            'footprint_units': rec.get('footprint_units'),
            'multi_candle_supported': False if rec.get('footprint_rendered') else None,
            'renderer_version': rec.get('renderer_version'),
            'grid': rec.get('grid'),
            'qualification_banner': (rec.get('qualification') or {}).get('banner_status') if isinstance(rec.get('qualification'), dict) else rec.get('qualification_banner'),
            'missing_inputs': list(rec.get('missing_inputs')) if isinstance(rec.get('missing_inputs'), (list, tuple)) else None,
            'capabilities_rendered': dict(rec.get('capabilities_rendered')) if isinstance(rec.get('capabilities_rendered'), dict) else None,
            'historical_resting_l2_reconstructed': False,
            'execution_authorized': False,
            'indicator_legend': legend,
        }
        if rec.get('sidecar_sha256') and rec.get('thesis_free') is True and not mask_tickers and not rec.get('masked'):
            item['sidecar_path'] = rec['sidecar_path']
            item['sidecar_sha256'] = rec['sidecar_sha256']
        sanitized_charts.append(item)

    skill_text = load_visual_analyst_skill()
    return {
        'schema': 'openbot-c1-neutral-packet-v1',
        'skill_name': 'openbot-visual-structure-analyst',
        'skill_sha256': hashlib.sha256(skill_text.encode('utf-8')).hexdigest(),
        'skill_text': skill_text,
        'charts': sanitized_charts,
        'isolation_guarantees': {
            'thesis_omitted': True,
            'ranking_omitted': True,
            'c01_prose_omitted': True,
            'scenario_geometry_omitted': True,
            'outcomes_omitted': True,
            'stripped_forbidden_keys': sorted(stripped_keys),
        },
        'instruction': 'Interpret only the provided neutral closed-bar charts using the skill structure. Separate direct visual observation from hypothesis.',
    }


def validate_c1_output(markdown_text):
    """Verify structural completeness of a C1 response (proportional; no word cap)."""
    if not isinstance(markdown_text, str) or not markdown_text.strip():
        return {'valid': False, 'reason': 'empty_output', 'missing_sections': list(EXPECTED_C1_SECTIONS)}
    lower = markdown_text.lower()
    missing = [s for s in EXPECTED_C1_SECTIONS if s.lower() not in lower]
    return {
        'valid': not missing,
        'missing_sections': missing,
        'chars': len(markdown_text),
    }


def build_blind_analyst_receipt(c1_packet, raw_output, *, observations=None, inferences=None, disagreements=None):
    """Record a blind visual analyst receipt separating direct observations from inferences.

    The visual analyst remains free to disagree with any upstream thesis because
    thesis/ranking/outcome/scenario fields are stripped from `c1_packet`.
    """
    validation = validate_c1_output(raw_output)
    iso = c1_packet.get('isolation_guarantees') if isinstance(c1_packet, dict) else {}
    return {
        'schema': 'openbot-blind-visual-receipt-v1',
        'blind_to_thesis': bool(iso.get('thesis_omitted', False)),
        'blind_to_outcomes': bool(iso.get('outcomes_omitted', True)),
        'blind_to_scenario_geometry': bool(iso.get('scenario_geometry_omitted', True)),
        'free_to_disagree': True,
        'observations': list(observations or []),
        'inferences': list(inferences or []),
        'disagreements': list(disagreements or []),
        'validation': validation,
        'chart_sha256s': [
            c.get('sha256') for c in (c1_packet.get('charts') or []) if isinstance(c, dict)
        ],
        'historical_resting_l2_reconstructed': False,
        'execution_authorized': False,
    }


def record_c2_adjudication(topic, c1_observation, numerical_checks, verdict, handles, notes=None):
    """Record main researcher (C2) adjudication of a C1 visual disagreement against exact handles."""
    if verdict not in ADJUDICATION_VERDICTS:
        raise ValueError(f'invalid adjudication verdict: {verdict!r}; expected one of {sorted(ADJUDICATION_VERDICTS)}')
    if not handles or not isinstance(handles, list) or not all(isinstance(h, str) and re.fullmatch(r'[A-Za-z0-9_:\-]{4,128}', h) for h in handles):
        raise ValueError('adjudication requires at least one retained handle reference')
    if not isinstance(numerical_checks, list) or not numerical_checks:
        raise ValueError('adjudication requires at least one targeted numerical check')
    return {
        'topic': str(topic),
        'c1_observation': str(c1_observation),
        'numerical_checks': numerical_checks,
        'verdict': verdict,
        'supporting_handles': handles,
        'notes': notes,
    }


def run_visual_worker_safe(packet, invoke_fn):
    """Non-fatal wrapper: returns structured degraded status if isolated visual worker fails."""
    try:
        raw = invoke_fn(packet)
        check = validate_c1_output(raw)
        return {
            'status': 'ok' if check['valid'] else 'degraded_format',
            'output': raw,
            'validation': check,
            'non_fatal': True,
        }
    except Exception as exc:
        return {
            'status': 'unavailable_fallback_numerical',
            'error': f'{type(exc).__name__}: {str(exc)[:200]}',
            'output': None,
            'non_fatal': True,
        }
