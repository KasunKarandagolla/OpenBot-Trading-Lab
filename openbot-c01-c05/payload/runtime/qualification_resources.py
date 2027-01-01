"""Read-only qualification budget policy for the local mobile connection."""
from __future__ import annotations

from shared_evidence import DAY_MS, DEFAULT_DAILY_TARGET_BYTES


# Preserve the existing 135 MB local application ceiling within the 150 MB
# mobile allowance. The 15 MB difference is a policy reserve, not measured
# TLS, retransmission, provider communication, or protective traffic.
PAYLOAD_CEILING_BYTES = 135_000_000
# Temporary HF2 qualification-profile limits (matching qualification-budget.json).
TEMP_HF2_SOFT_BYTES = 220_000_000
TEMP_HF2_HARD_BYTES = 235_000_000
TEMP_HF2_RESERVE_BYTES = 15_000_000
CHECKPOINT_MS = 10 * 60_000
MIN_RATE_SAMPLE_MS = 5 * 60_000


def assess_observation(*, now_ms, start_ms, end_ms, rolling_summary, measure_payload,
                       accounting_usable, open_positions, work_in_flight,
                       interface_run_bytes=None, metered_rolling_24h_bytes=None,
                       mobile_limit_bytes=None, payload_ceiling_bytes=None):
    """Assess an authorized observation without starting or stopping any process.

    ``measure_payload`` reads inclusive [start, end] intervals from the same
    staged sources as ``rolling_summary``. Interface deltas belong to the whole
    host and are advisory. A separate, verified 24h mobile-link reading can
    establish exhaustion, even when part of that consumption came from other
    apps. Neither reading is added to Jackal payload.
    """
    eff_limit = DEFAULT_DAILY_TARGET_BYTES if mobile_limit_bytes is None else mobile_limit_bytes
    eff_ceiling = PAYLOAD_CEILING_BYTES if payload_ceiling_bytes is None else payload_ceiling_bytes
    if type(eff_limit) is not int or type(eff_ceiling) is not int or not (0 < eff_ceiling <= eff_limit):
        raise ValueError('invalid mobile_limit_bytes/payload_ceiling_bytes bounds')
    if not (max(0, now_ms - DAY_MS) <= start_ms <= now_ms and start_ms < end_ms <= start_ms + DAY_MS):
        raise ValueError('observation must have started and span at most 24 hours')
    for label, value in (('interface_run_bytes', interface_run_bytes),
                         ('metered_rolling_24h_bytes', metered_rolling_24h_bytes)):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f'invalid {label}')

    rolling_payload = (rolling_summary or {}).get('measured_payload_bytes')
    run_payload = historical_payload = None
    checkpoint_payload = end_payload = None
    rate = None
    sample_span_ms = min(now_ms - start_ms, CHECKPOINT_MS * 2)
    checkpoint_ms = max(now_ms, min(end_ms, now_ms + CHECKPOINT_MS))

    def payload_at(horizon_ms):
        # The expired interval is disjoint from all bytes retained at horizon.
        expiring = measure_payload(max(0, now_ms - DAY_MS), horizon_ms - DAY_MS - 1)
        consumed = rolling_payload - expiring
        added = (rate[0] * (horizon_ms - now_ms) + rate[1] - 1) // rate[1]
        return max(0, consumed) + added

    if accounting_usable and rolling_payload is not None:
        run_payload = measure_payload(start_ms, now_ms)
        historical_payload = rolling_payload - run_payload
        if historical_payload < 0:
            accounting_usable = False
            historical_payload = None
        elif sample_span_ms >= MIN_RATE_SAMPLE_MS and checkpoint_ms > now_ms:
            sample_start = now_ms - sample_span_ms + 1
            recent_payload = measure_payload(sample_start, now_ms)
            rate = (recent_payload, sample_span_ms)
            if sample_span_ms > CHECKPOINT_MS:
                latest_payload = measure_payload(now_ms - CHECKPOINT_MS + 1, now_ms)
                if latest_payload * sample_span_ms > recent_payload * CHECKPOINT_MS:
                    rate = (latest_payload, CHECKPOINT_MS)
            checkpoint_payload = payload_at(checkpoint_ms)
            end_payload = checkpoint_payload if end_ms == checkpoint_ms else payload_at(end_ms)

    else:
        accounting_usable = False

    if metered_rolling_24h_bytes is not None and metered_rolling_24h_bytes >= eff_limit:
        reason = 'metered_mobile_link_exhausted'
    elif rolling_payload is not None and rolling_payload >= eff_limit:
        reason = 'measured_payload_at_mobile_limit'
    elif rolling_payload is not None and rolling_payload >= eff_ceiling:
        reason = 'unmeasured_traffic_reserve_reached'
    elif not accounting_usable:
        reason = 'accounting_unavailable'
    elif checkpoint_payload is not None and checkpoint_payload >= eff_ceiling:
        reason = 'checkpoint_payload_forecast_reaches_reserve'
    elif now_ms >= end_ms:
        reason = 'observation_elapsed'
    else:
        reason = None

    action = 'continue_observation'
    if reason:
        action = 'preserve_protection_and_in_flight' if open_positions or work_in_flight else 'pause_observation'

    return {
        'action': action,
        'reason': reason,
        'accounting_usable': accounting_usable,
        'mobile_limit_bytes': eff_limit,
        'payload_ceiling_bytes': eff_ceiling,
        'unmeasured_traffic_reserve_bytes': eff_limit - eff_ceiling,
        'scope': 'local_collector_sync_and_jackal_native_and_measured_model_payload',
        'excluded_or_uncertain': [
            'hosted_only_traffic_excluded', 'shared_interface_traffic_unattributed',
            'wire_protocol_and_retransmission_overhead_unmeasured',
            'application_transfers_may_be_buffered_or_aggregated',
            *((rolling_summary or {}).get('unmeasured_sources') or ()),
            *((rolling_summary or {}).get('unmeasured_directions') or ()),
            *((rolling_summary or {}).get('native_direction_gaps') or ()),
        ],
        'metered_mobile_rolling_24h_bytes': metered_rolling_24h_bytes,
        'advisory_whole_host_interface_run_bytes': interface_run_bytes,
        'rolling_24h_measured_payload_bytes': rolling_payload,
        'payload_headroom_to_reserve_bytes': eff_ceiling - rolling_payload if rolling_payload is not None else None,
        'prior_payload_still_in_rolling_24h_bytes': historical_payload,
        'observation_measured_payload_bytes': run_payload,
        'remaining_observation_ms': max(0, end_ms - now_ms),
        'forecast_sample_ms': rate[1] if rate is not None else None,
        'forecast_sample_payload_bytes': rate[0] if rate is not None else None,
        'checkpoint_ms': checkpoint_ms,
        'checkpoint_projected_rolling_payload_bytes': checkpoint_payload,
        'advisory_observation_end_projected_rolling_payload_bytes': end_payload,
    }
