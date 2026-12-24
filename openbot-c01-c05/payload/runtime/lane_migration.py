"""Authoritative structured lane-migration detection and revision-safe state backup.

Fixes Finding 05:
- Structural lane extraction inspects ONLY explicit structural timeframe fields
  (`horizon_profile.structural_lane`, `structural_lane`, `primary_lane`) — NEVER
  infers structural lane from scenario `invalidation.lane` or confirmation predicates.
- Reads authoritative C04 predecessor dossiers from `c04_intelligence.history`
  (via `latest_dossiers_by_id`), not a non-existent `opportunities` field.
- Preserves append-only `state['lane_migrations']` across all subsequent publications;
  an empty candidate list can never overwrite or drop prior lane events.
- Revision-safe backup recovery never restores an older snapshot over a newer valid revision.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import uuid


VALID_LANES = ('15m', '1h', '4h', '1d')
LANE_EVENT_SCHEMA = 'openbot-lane-event-v1'


def extract_structured_lane(item: dict) -> tuple[str | None, str]:
    """Return `(lane_or_none, lane_status)` from explicit structural timeframe fields ONLY.

    Never guesses from free-text `horizon` prose and NEVER infers structural lane
    from a scenario's `invalidation.lane` or confirmation predicate timeframe.
    """
    if not isinstance(item, dict):
        return None, 'unknown'
    hp = item.get('horizon_profile')
    if isinstance(hp, dict):
        sl = hp.get('structural_lane')
        if isinstance(sl, str) and sl in VALID_LANES:
            return sl, 'structured_horizon_profile'
    for key in ('structural_lane', 'primary_lane'):
        val = item.get(key)
        if isinstance(val, str) and val in VALID_LANES:
            return val, 'structured'
    return None, 'unknown'


def make_lane_event(
    *,
    kind: str,
    opportunity_id: str,
    symbol: str,
    from_lane: str | None,
    to_lane: str | None,
    reason: str,
    cutoff_ms: int,
    predecessor_id: str | None = None,
    predecessor_revision: int | None = None,
    successor_revision: int | None = None,
    supporting_handles: list[str] | tuple[str, ...] = (),
    run_id: str | None = None,
    preserved_prior_thesis: bool = True,
) -> dict:
    """Create a validated, append-only lane lineage event bound to revisions and evidence."""
    if kind not in ('lane_migration', 'thesis_split'):
        raise ValueError(f'unsupported lane event kind: {kind}')
    if not opportunity_id or not isinstance(opportunity_id, str):
        raise ValueError('opportunity_id must be a non-empty string')
    if not symbol or not isinstance(symbol, str):
        raise ValueError('symbol must be a non-empty string')
    if kind == 'lane_migration':
        if from_lane not in VALID_LANES or to_lane not in VALID_LANES:
            raise ValueError(f'lane_migration requires structured lanes in {VALID_LANES}')
        if from_lane == to_lane:
            raise ValueError('from_lane and to_lane must differ for a lane_migration')
    else:
        if from_lane is not None and from_lane not in VALID_LANES:
            raise ValueError(f'invalid from_lane: {from_lane}')
        if to_lane is not None and to_lane not in VALID_LANES:
            raise ValueError(f'invalid to_lane: {to_lane}')
    if not reason or not isinstance(reason, str) or not reason.strip():
        raise ValueError('lane event reason must be non-empty')
    if type(cutoff_ms) is not int or cutoff_ms <= 0:
        raise ValueError('cutoff_ms must be a positive integer')
    return {
        'schema': LANE_EVENT_SCHEMA,
        'kind': kind,
        'opportunity_id': opportunity_id,
        'predecessor_id': predecessor_id,
        'predecessor_revision': predecessor_revision,
        'successor_revision': successor_revision,
        'symbol': symbol,
        'from_lane': from_lane,
        'to_lane': to_lane,
        'reason': reason.strip(),
        'cutoff_ms': cutoff_ms,
        'supporting_handles': list(dict.fromkeys(supporting_handles or ())),
        'run_id': run_id,
        'preserved_prior_thesis': bool(preserved_prior_thesis),
    }


def detect_authoritative_lane_events(
    prior_items: list[dict] | None,
    new_items: list[dict] | None,
    *,
    cutoff_ms: int,
    run_id: str | None = None,
    predecessor_revision: int | None = None,
    successor_revision: int | None = None,
) -> list[dict]:
    """Detect structured lane migrations and thesis splits without inventing ambiguity."""
    prior_by_id: dict[str, dict] = {}
    for item in (prior_items or ()):
        if isinstance(item, dict):
            oid = item.get('opportunity_id') or item.get('id')
            if isinstance(oid, str) and oid:
                prior_by_id[oid] = item

    by_pred: dict[str, list[dict]] = {}
    for item in (new_items or ()):
        if not isinstance(item, dict):
            continue
        pred_id = item.get('predecessor_id')
        if isinstance(pred_id, str) and pred_id in prior_by_id:
            by_pred.setdefault(pred_id, []).append(item)

    events: list[dict] = []
    for pred_id, successors in by_pred.items():
        prior = prior_by_id[pred_id]
        if prior.get('disposition') == 'invalidated' or prior.get('state') == 'invalidated':
            continue
        from_lane, _ = extract_structured_lane(prior)
        is_split = len(successors) > 1
        for succ in successors:
            oid = succ.get('opportunity_id') or succ.get('id')
            sym = succ.get('symbol') or prior.get('symbol')
            if not oid or not sym:
                continue
            to_lane, _ = extract_structured_lane(succ)
            reason = succ.get('evolution_reason') or 'structured_lane_transition'
            handles = succ.get('supporting_handles') or ()
            if is_split:
                events.append(make_lane_event(
                    kind='thesis_split',
                    opportunity_id=oid,
                    predecessor_id=pred_id,
                    predecessor_revision=prior.get('revision') if type(prior.get('revision')) is int else None,
                    successor_revision=succ.get('revision') if type(succ.get('revision')) is int else None,
                    symbol=sym,
                    from_lane=from_lane,
                    to_lane=to_lane,
                    reason=reason,
                    cutoff_ms=cutoff_ms,
                    supporting_handles=handles,
                    run_id=run_id,
                    preserved_prior_thesis=True,
                ))
            elif from_lane in VALID_LANES and to_lane in VALID_LANES and from_lane != to_lane:
                events.append(make_lane_event(
                    kind='lane_migration',
                    opportunity_id=oid,
                    predecessor_id=pred_id,
                    predecessor_revision=prior.get('revision') if type(prior.get('revision')) is int else None,
                    successor_revision=succ.get('revision') if type(succ.get('revision')) is int else None,
                    symbol=sym,
                    from_lane=from_lane,
                    to_lane=to_lane,
                    reason=reason,
                    cutoff_ms=cutoff_ms,
                    supporting_handles=handles,
                    run_id=run_id,
                    preserved_prior_thesis=True,
                ))
    if predecessor_revision is not None or successor_revision is not None:
        for ev in events:
            if predecessor_revision is not None and ev.get('predecessor_revision') is None:
                ev['predecessor_revision'] = predecessor_revision
            if successor_revision is not None and ev.get('successor_revision') is None:
                ev['successor_revision'] = successor_revision
    return events


def merge_append_only_lane_migrations(
    prior_events: list[dict] | None,
    candidate_events: list[dict] | None = None,
    new_events: list[dict] | None = None,
) -> list[dict]:
    """Always preserve all prior lane_migrations append-only; never allow empty overwrite."""
    merged: list[dict] = []
    seen = set()
    for source in (prior_events or (), candidate_events or (), new_events or ()):
        if not isinstance(source, list) and not isinstance(source, tuple):
            continue
        for ev in source:
            if not isinstance(ev, dict):
                continue
            key = (
                ev.get('kind'),
                ev.get('opportunity_id'),
                ev.get('predecessor_id'),
                ev.get('from_lane'),
                ev.get('to_lane'),
                ev.get('cutoff_ms'),
            )
            if key not in seen:
                seen.add(key)
                merged.append(dict(ev))
    return merged


def append_lane_events_to_state(state: dict, events: list[dict]) -> list[dict]:
    """Append validated lane events into authoritative `state['lane_migrations']` (deduplicated)."""
    if not isinstance(state, dict):
        raise ValueError('state must be a dict')
    if not events:
        return []
    for ev in events:
        if ev.get('schema') != LANE_EVENT_SCHEMA:
            raise ValueError('invalid lane event schema')
    prior = state.get('lane_migrations') if isinstance(state.get('lane_migrations'), list) else []
    before = len(prior)
    state['lane_migrations'] = merge_append_only_lane_migrations(prior, None, events)
    return state['lane_migrations'][before:]


def revision_safe_backup(target_path: str | Path) -> Path | None:
    target = Path(target_path).resolve()
    if not target.is_file():
        return None
    backup = target.with_suffix(target.suffix + '.bak')
    # Short independent temp sibling: never extend the (possibly long) target name.
    tmp = backup.with_name(f'.{uuid.uuid4().hex[:12]}.tmp')
    try:
        shutil.copy2(target, tmp)
        os.replace(tmp, backup)
    finally:
        tmp.unlink(missing_ok=True)
    return backup


def revision_safe_recover(
    target_path: str | Path,
    *,
    expected_min_revision: int | None = None,
) -> dict:
    """Recover `target_path` from `.bak` ONLY if target is missing/corrupt AND backup is revision-safe."""
    target = Path(target_path).resolve()
    backup = target.with_suffix(target.suffix + '.bak')

    target_valid = False
    target_rev = None
    if target.is_file():
        try:
            t_obj = json.loads(target.read_text(encoding='utf-8'))
            if isinstance(t_obj, dict) and type(t_obj.get('revision')) is int:
                target_valid = True
                target_rev = t_obj['revision']
        except (OSError, ValueError, TypeError):
            target_valid = False

    if target_valid:
        return {
            'recovered': False,
            'reason': 'target_valid_refused_rollback',
            'current_revision': target_rev,
        }
    if not backup.is_file():
        return {'recovered': False, 'reason': 'no_backup_available'}
    try:
        b_obj = json.loads(backup.read_text(encoding='utf-8'))
        b_rev = b_obj.get('revision') if isinstance(b_obj, dict) else None
    except (OSError, ValueError, TypeError):
        return {'recovered': False, 'reason': 'backup_corrupt'}
    if type(b_rev) is not int:
        return {'recovered': False, 'reason': 'backup_missing_integer_revision'}
    if expected_min_revision is not None and b_rev < expected_min_revision:
        return {
            'recovered': False,
            'reason': 'backup_revision_older_than_expected_min',
            'backup_revision': b_rev,
            'expected_min_revision': expected_min_revision,
        }
    tmp = target.with_name(f'.{uuid.uuid4().hex[:12]}.tmp')
    try:
        shutil.copy2(backup, tmp)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return {'recovered': True, 'reason': 'restored_corrupt_or_missing_target', 'restored_revision': b_rev}
