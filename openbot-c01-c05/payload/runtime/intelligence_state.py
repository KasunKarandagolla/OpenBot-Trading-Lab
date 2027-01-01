"""Evidence-bound persistent intelligence state (`state/intelligence_state.json`).

Enforces Spec §7 and independent-review Finding 1 mandatory governance:
1. Every evidence_registry entry must carry immutable artifact lineage (`archive_run_id`,
   `source_path`, 64-hex `sha256`).
2. When validating against `runs_root` (mandatory on publication), artifacts MUST exist on disk
   inside `<runs_root>/<archive_run_id>/`, match SHA-256, and yield source-DERIVED eligibility
   (never trusting self-declared registry labels like `complete_reconciled`).
3. Every active `decision_boundary` must resolve an exact numeric `field` from the immutable
   artifact whose actual value matches `boundary['level']`, with matching instrument/symbol,
   lane/scope (when carried by the source), and authoritative reconciliation status.
   Invalidated boundaries (`requires_revalidation` / `historical`) remain preservable.
4. Dependency-aware revalidation propagates `requires_revalidation` only to dependents.
5. Six explicit hypothesis states with NO automatic time-based retirement.
6. Atomic staging + revision-checked publication; failed runs preserve valid prior state;
   partial/degraded/targeted runs do NOT reset `last_complete_cutoff_ms`.
"""
import copy
import json
import math
import re
import time
from pathlib import Path

from c03_acquisition import _file_lock
from active_research_lock import (
    hold_fenced_mutation as _hold_fenced_mutation,
    verify_lease as _verify_research_lease,
)
from lane_migration import (
    append_lane_events_to_state as _append_lane_events,
    detect_authoritative_lane_events as _detect_lane_events,
    merge_append_only_lane_migrations as _merge_lane_migrations,
    revision_safe_backup as _revision_safe_backup,
)
from c03_evidence import digest, write_json

STATE_SCHEMA = 'openbot-intelligence-state-v2'
STAGING_REGISTRY_SCHEMA = 'openbot-evidence-staging-v1'
HANDLE32_RE = re.compile(r'^[a-f0-9]{32}$')
HANDLE32_IN_TEXT_RE = re.compile(r'\b[a-f0-9]{32}\b')
HYPOTHESIS_STATES = frozenset({
    'active', 'developing', 'requires_revalidation', 'invalidated', 'deprioritized', 'retired',
})
BOUNDARY_STATES = frozenset({'active', 'requires_revalidation', 'historical', 'invalidated'})
PUBLICATION_STATUSES = frozenset({'published', 'published_degraded', 'published_partial'})
SCOPES = frozenset({'complete', 'partial', 'targeted'})
PROFILE_SOURCE_TYPES = frozenset({'volume_profile', 'basis_profile', 'composed_profile'})
INELIGIBLE_STATUSES = frozenset({
    'provider_complete_discrepant', 'provider_complete_unreconciled',
    'partial', 'unavailable', 'invalid', 'discrepant', 'repaired', 'superseded',
    'requires_revalidation', 'insufficient', 'not_evaluated', 'collector_supporting_only',
})
INVALIDATION_TRIGGER_STATUSES = frozenset({'discrepant', 'repaired', 'superseded'})
HEX64_RE = re.compile(r'^[a-f0-9]{64}$')
RUN_ID_SEGMENT_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
WINDOWS_RESERVED_NAMES = frozenset({
    'CON', 'PRN', 'AUX', 'NUL',
    *(f'COM{i}' for i in range(1, 10)),
    *(f'LPT{i}' for i in range(1, 10)),
})
# Validator-controlled numeric tolerances (caller refs may NEVER override or loosen these).
DEFAULT_REL_TOL = 1e-6
DEFAULT_ABS_TOL = 1e-8
MAX_VALIDATOR_REL_TOL = 1e-6
MAX_VALIDATOR_ABS_TOL = 1e-8
FORBIDDEN_REF_TOLERANCE_KEYS = ('rel_tol', 'abs_tol')


def _trusted_numeric_tolerances(field_path, source_type=None):
    """Return validator-controlled bounded (rel_tol, abs_tol) for numeric evidence binding."""
    # Price/level/ratio/volume metrics all use tight bounded tolerance; never caller-supplied.
    rel_tol = min(DEFAULT_REL_TOL, MAX_VALIDATOR_REL_TOL)
    abs_tol = min(DEFAULT_ABS_TOL, MAX_VALIDATOR_ABS_TOL)
    return rel_tol, abs_tol


def _reject_caller_tolerances(ref, label):
    bad = [k for k in FORBIDDEN_REF_TOLERANCE_KEYS if k in ref]
    if bad:
        raise StateValidationError(
            f"{label} supplies untrusted tolerance override(s) {bad}; numeric tolerance is validator-controlled"
        )


def _validate_lineage_ids(archive_run_id, source_path):
    """Validate archive_run_id is a single safe directory segment and source_path stays relative inside it."""
    if not isinstance(archive_run_id, str) or not archive_run_id.strip():
        raise StateValidationError('evidence_registry entry missing archive_run_id')
    if (
        archive_run_id != archive_run_id.strip()
        or archive_run_id in ('.', '..')
        or '..' in archive_run_id
        or '/' in archive_run_id
        or '\\' in archive_run_id
        or ':' in archive_run_id
        or '\x00' in archive_run_id
        or not RUN_ID_SEGMENT_RE.fullmatch(archive_run_id)
        or archive_run_id.split('.', 1)[0].upper() in WINDOWS_RESERVED_NAMES
    ):
        raise StateValidationError(f"evidence_registry entry has invalid archive_run_id: {archive_run_id!r}")
    if not isinstance(source_path, str) or not source_path.strip() or '\x00' in source_path or ':' in source_path:
        raise StateValidationError(f"evidence_registry entry has invalid relative source_path: {source_path!r}")
    if source_path.startswith(('/', '\\')) or Path(source_path).is_absolute():
        raise StateValidationError(f"evidence_registry entry has invalid relative source_path: {source_path!r}")
    norm_parts = source_path.replace('\\', '/').split('/')
    if any(part in ('', '.', '..') for part in norm_parts):
        raise StateValidationError(f"evidence_registry entry has unsafe relative source_path: {source_path!r}")
    return '/'.join(norm_parts)


def _resolve_under_runs_root(runs_root, archive_run_id, source_path):
    """Resolve (archive_run_id, source_path) strictly under runs_root/<archive_run_id>/ with no traversal or symlinks."""
    clean_rel = _validate_lineage_ids(archive_run_id, source_path)
    root = Path(runs_root).resolve()
    raw_run_dir = root / archive_run_id
    if raw_run_dir.is_symlink():
        raise StateValidationError(f"archive_run_id must not be a symlink: {archive_run_id!r}")
    run_dir = raw_run_dir.resolve()
    if run_dir.parent != root:
        raise StateValidationError(f"archive_run_id escapes trusted runs_root: {archive_run_id!r}")
    cur = run_dir
    for part in clean_rel.split('/'):
        cur = cur / part
        if cur.is_symlink():
            raise StateValidationError(f"evidence artifact path traverses symlink: {archive_run_id}/{clean_rel}")
    p = cur.resolve()
    if run_dir not in p.parents or not p.is_file():
        raise StateValidationError(f"evidence artifact missing or outside run dir: {archive_run_id}/{clean_rel}")
    return p, clean_rel


def hypothesis_matches_symbol(hypothesis, symbol):
    """Match hypothesis by explicit symbol/symbols identity; fall back to ID prefix only when absent."""
    if not isinstance(hypothesis, dict) or not symbol:
        return False
    target = str(symbol).upper()
    has_explicit = False
    if 'symbol' in hypothesis and hypothesis.get('symbol') is not None:
        has_explicit = True
        if str(hypothesis.get('symbol')).upper() == target:
            return True
    if 'symbols' in hypothesis and isinstance(hypothesis.get('symbols'), (list, tuple, set)):
        has_explicit = True
        if any(str(s).upper() == target for s in hypothesis['symbols'] if s is not None):
            return True
    if has_explicit:
        return False
    return str(hypothesis.get('id', '')).upper().startswith(target + ':')


class RevisionConflictError(RuntimeError):
    """Raised when a concurrent publication advanced the state revision."""


class StateValidationError(ValueError):
    """Raised when intelligence_state.json violates schema, handle, or eligibility gates."""


def _now_ms():
    return int(time.time() * 1000)


def _walk_field(obj, field_path):
    cur = obj
    parent_row = obj if isinstance(obj, dict) else None
    for part in field_path.split('.'):
        if isinstance(cur, list):
            cur = cur[int(part)]
        elif isinstance(cur, dict):
            if 'symbol' in cur and ('lane' in cur or 'measurements' in cur or 'summary' in cur):
                parent_row = cur
            cur = cur[part]
        else:
            raise KeyError(part)
        if isinstance(cur, dict) and 'symbol' in cur and ('lane' in cur or 'measurements' in cur or 'summary' in cur):
            parent_row = cur
    return cur, parent_row


def _resolve_artifact_path(reg_entry, runs_root):
    archive_run = reg_entry.get('archive_run_id')
    source_path = reg_entry.get('source_path')
    sha_expected = reg_entry.get('sha256')
    clean_rel = _validate_lineage_ids(archive_run, source_path)
    if not isinstance(sha_expected, str) or not HEX64_RE.fullmatch(sha_expected):
        raise StateValidationError(f"evidence_registry entry missing valid 64-hex sha256: {archive_run}/{clean_rel}")
    p, _ = _resolve_under_runs_root(runs_root, archive_run, clean_rel)
    actual_sha = digest(p)
    if actual_sha != sha_expected:
        raise StateValidationError(f"evidence artifact SHA-256 mismatch: {archive_run}/{clean_rel}")
    return p


def _derive_source_status(data, reg_entry):
    """Derive actual eligibility/status strictly from immutable artifact content, never registry claims."""
    if not isinstance(data, dict):
        return 'invalid', 'non_object_artifact', False
    prov = data.get('provenance') if isinstance(data.get('provenance'), dict) else {}
    tool = str(prov.get('tool') or '')
    if tool in ('collector_market','collector_cards') or reg_entry.get('source_type') in ('collector_market','collector_cards') or prov.get('collector_dependency') is True:
        # Legacy V3/unqualified collector outputs remain supporting only.
        # Qualified Collector V4 profile/daily WAL cards with complete coverage
        # (no partial/missing/degraded rows) may serve as authoritative refs.
        if (tool == 'collector_cards' and prov.get('collector_dependency') is not True
                and prov.get('source_class') == 'collector_v4_wal' and prov.get('lane') in ('profile', 'daily')):
            _rows = data.get('rows') if isinstance(data.get('rows'), list) else []
            _bad = frozenset(('unknown', 'partial', 'missing', 'stale', 'evicted', 'unavailable', 'quarantined', 'invalid'))
            if _rows and all(
                isinstance(r, dict)
                and r.get('status') == 'evaluated'
                and r.get('quality') not in _bad
                and r.get('availability_known') is True
                and type(r.get('availability_ms')) is int
                for r in _rows
            ):
                return 'evaluated', tool or 'collector_v4_cards', False
        return 'collector_supporting_only', tool or reg_entry.get('source_type'), False
    spec_status = prov.get('specialist_status')
    top_status = data.get('status')
    is_profile = tool in PROFILE_SOURCE_TYPES or str(reg_entry.get('source_type', '')) in PROFILE_SOURCE_TYPES

    if is_profile:
        actual = spec_status if isinstance(spec_status, str) else top_status
        if actual == 'complete_reconciled':
            return 'complete_reconciled', tool or reg_entry.get('source_type'), True
        return str(actual or 'provider_complete_unreconciled'), tool or reg_entry.get('source_type'), True

    # Native / math / composed result store objects
    if isinstance(spec_status, str):
        return spec_status, tool or reg_entry.get('source_type'), False
    if isinstance(top_status, str):
        return top_status, tool or reg_entry.get('source_type'), False
    # ResultStore objects carry 'rows' + 'coverage' + 'provenance'
    if isinstance(data.get('rows'), list) and isinstance(data.get('coverage'), dict):
        if data['coverage'].get('evaluated', 0) > 0:
            return 'valid', tool or reg_entry.get('source_type'), False
        return 'insufficient', tool or reg_entry.get('source_type'), False
    # Plain verified JSON document (e.g., direct summary artifact)
    return 'valid', tool or reg_entry.get('source_type'), False


def make_registry_entry(runs_root, archive_run_id, source_path, source_type, cutoff_ms, observed_ms=None):
    """Build an honest evidence_registry entry with real SHA-256, root containment, and source-derived status."""
    p, clean_rel = _resolve_under_runs_root(runs_root, archive_run_id, source_path)
    sha = digest(p)
    derived_status = 'valid'
    if p.suffix.lower() == '.json':
        data = json.loads(p.read_text(encoding='utf-8'))
        derived_status, _, is_profile = _derive_source_status(data, {'source_type': source_type})
        elig = 'complete_reconciled' if (is_profile and derived_status == 'complete_reconciled') else (
            derived_status if derived_status in INELIGIBLE_STATUSES else 'eligible_authoritative'
        )
    else:
        elig = 'eligible_authoritative'
    return {
        'source_type': source_type,
        'archive_run_id': archive_run_id,
        'source_path': clean_rel,
        'sha256': sha,
        'cutoff_ms': int(cutoff_ms),
        'observed_ms': int(observed_ms if observed_ms is not None else _now_ms()),
        'eligibility': elig,
        'status': derived_status,
    }


def extract_artifact_dependencies(data):
    """Extract structured transitive handle dependencies from a ResultStore artifact JSON."""
    if not isinstance(data, dict):
        return []
    self_h = data.get('handle')
    prov = data.get('provenance') if isinstance(data.get('provenance'), dict) else {}
    deps = []

    def _add(val):
        if isinstance(val, str) and HANDLE32_RE.fullmatch(val) and val != self_h:
            deps.append(val)

    for h in prov.get('handles') or []:
        _add(h)
    if prov.get('tool')=='candidate_dossier':
        for h in prov.get('supporting_handles') or []:_add(h)
    for k in ('reference_handle', 'vp_handle', 'footprint_handle', 'raw_handle'):
        _add(prov.get(k))
    summary = prov.get('summary')
    if isinstance(summary, dict):
        for seg in summary.get('segments') or []:
            if isinstance(seg, dict):
                _add(seg.get('source_handle'))
    tool = prov.get('tool')
    if tool in ('batch_positioning', 'join_results', 'prepare_visual_review', 'visual_adjudication'):
        def _walk_row(row):
            if not isinstance(row, dict):
                return
            _add(row.get('raw_handle'))
            for k, v in row.items():
                if re.fullmatch(r'table[0-9]+', str(k)) and isinstance(v, dict):
                    _walk_row(v)
        for row in data.get('rows') or []:
            _walk_row(row)
    return list(dict.fromkeys(deps))


def load_staging_registry(staging_path):
    p = Path(staging_path)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding='utf-8'))


def stage_evidence_entry(
    staging_path,
    handle_id,
    artifact_path,
    *,
    run_id,
    archive_run_id,
    source_path,
    source_type,
    cutoff_ms,
    observed_ms=None,
    data=None,
    dependencies=None,
    symbol=None,
    auto_registered=True,
):
    """Atomically register an immutable artifact into the run-local staging registry (Stage 1).

    Registration records trusted lineage and source-derived qualification only; it never
    grants automatic decision eligibility or mutates state/intelligence_state.json.
    """
    art = Path(artifact_path).resolve()
    if not art.is_file():
        raise StateValidationError(f'cannot stage missing artifact on disk: {art}')
    clean_rel = _validate_lineage_ids(archive_run_id, source_path)
    sha = digest(art)
    if data is None and art.suffix.lower() == '.json':
        data = json.loads(art.read_text(encoding='utf-8'))
    if isinstance(data, dict):
        derived_status, derived_tool, is_profile = _derive_source_status(data, {'source_type': source_type})
        elig = 'complete_reconciled' if (is_profile and derived_status == 'complete_reconciled') else (
            derived_status if derived_status in INELIGIBLE_STATUSES else 'eligible_authoritative'
        )
        deps = list(dict.fromkeys(dependencies if dependencies is not None else extract_artifact_dependencies(data)))
        prov = data.get('provenance') if isinstance(data.get('provenance'), dict) else {}
        tool = prov.get('tool') or derived_tool or source_type
        if symbol is None:
            symbol = prov.get('symbol') or (prov.get('arguments', {}).get('symbol') if isinstance(prov.get('arguments'), dict) else None)
    else:
        derived_status = 'valid'
        elig = 'eligible_authoritative'
        deps = list(dict.fromkeys(dependencies or []))
        tool = source_type

    entry = {
        'source_type': source_type,
        'archive_run_id': archive_run_id,
        'source_path': clean_rel,
        'sha256': sha,
        'cutoff_ms': int(cutoff_ms),
        'observed_ms': int(observed_ms if observed_ms is not None else _now_ms()),
        'eligibility': elig,
        'status': derived_status,
        'tool': tool,
        'dependencies': deps,
        'auto_registered': bool(auto_registered),
    }
    if symbol:
        entry['symbol'] = symbol

    sp = Path(staging_path).resolve()
    sp.parent.mkdir(parents=True, exist_ok=True)
    lock_p = sp.with_name(sp.name + '.lock')
    with _file_lock(lock_p, timeout_s=30.0):
        reg = load_staging_registry(sp)
        if not isinstance(reg, dict) or reg.get('schema') != STAGING_REGISTRY_SCHEMA:
            reg = {
                'schema': STAGING_REGISTRY_SCHEMA,
                'run_id': run_id,
                'cutoff_ms': int(cutoff_ms),
                'entries': {},
            }
        prev = reg['entries'].get(handle_id)
        if prev and prev.get('sha256') == sha and prev.get('source_path') == clean_rel:
            # Idempotent update: preserve existing observed_ms if unchanged, allow source_type refinement if manual recovery.
            merged = dict(prev)
            merged.update(entry)
            merged['observed_ms'] = prev.get('observed_ms', entry['observed_ms'])
            if not auto_registered:
                merged['auto_registered'] = prev.get('auto_registered', False)
                merged['manual_recovery_verified'] = True
            reg['entries'][handle_id] = merged
        else:
            reg['entries'][handle_id] = entry
        reg['updated_ms'] = _now_ms()
        write_json(sp, reg)
    return entry


def _collect_handover_handles(handover):
    roots = []
    if not isinstance(handover, dict):
        return roots
    for tier in ('priority', 'reserve', 'controls'):
        for item in handover.get(tier) or []:
            if not isinstance(item, dict):
                continue
            for h in item.get('evidence_handles') or []:
                if isinstance(h, str) and h.strip():
                    roots.append(h)
            for h in item.get('dossier_handles') or []:
                if isinstance(h, str) and h.strip():
                    roots.append(h)
            for ref in item.get('nearby_references') or []:
                if isinstance(ref, dict) and isinstance(ref.get('handle_id'), str) and ref['handle_id'].strip():
                    roots.append(ref['handle_id'])
            liq = item.get('liquidity_positioning_summary')
            if isinstance(liq, dict):
                for sub in liq.values():
                    if isinstance(sub, dict) and isinstance(sub.get('evidence_handle'), str) and sub['evidence_handle'].strip():
                        roots.append(sub['evidence_handle'])
    wider = handover.get('wider_evidence_index')
    if isinstance(wider, dict):
        def _visit_wider(val):
            if isinstance(val, str) and HANDLE32_RE.fullmatch(val):
                roots.append(val)
            elif isinstance(val, list):
                for it in val:
                    _visit_wider(it)
            elif isinstance(val, dict):
                for kk, vv in val.items():
                    if isinstance(kk, str) and HANDLE32_RE.fullmatch(kk):
                        roots.append(kk)
                    _visit_wider(vv)
        for wk, wv in wider.items():
            if isinstance(wk, str) and HANDLE32_RE.fullmatch(wk):
                roots.append(wk)
            _visit_wider(wv)
    return roots


VALID_HYPOTHESIS_DISPOSITIONS = frozenset(('retained', 'advanced', 'superseded', 'declined', 'invalidated', 'cancelled', 'expired_entry'))
TERMINAL_PRIOR_STATUSES = frozenset((
    'invalidated', 'expired', 'expired_entry', 'cancelled', 'cancelled_missed_move',
    'closed', 'sim_closed', 'declined', 'superseded',
))


def reconcile_hypothesis_lineage(candidate_state, handover=None, prior_state=None, *, strict=False):
    """Verify upstream C03 priority/developed hypothesis lineage parity without silent drops.
    Returns an additive audit dict and optionally raises ValueError when strict=True and silent drops exist.
    """
    hyps = [h for h in (candidate_state.get('hypotheses') or []) if isinstance(h, dict)]
    disps = candidate_state.get('hypothesis_dispositions') or []
    disp_by_sym = {}
    for d in disps:
        if isinstance(d, dict) and d.get('symbol'):
            disp_val = d.get('disposition')
            if disp_val not in VALID_HYPOTHESIS_DISPOSITIONS:
                raise ValueError(f"invalid hypothesis disposition {disp_val!r} for {d.get('symbol')}")
            disp_by_sym[str(d['symbol']).upper()] = d

    hyp_syms = set()
    for h in hyps:
        sym = h.get('symbol')
        if isinstance(sym, str) and sym.strip():
            hyp_syms.add(sym.strip().upper())
        # Also honor explicit disposition on hypothesis record itself
        if h.get('disposition') is not None and h.get('disposition') not in VALID_HYPOTHESIS_DISPOSITIONS:
            raise ValueError(f"invalid hypothesis disposition {h.get('disposition')!r}")

    missing_priority = []
    if isinstance(handover, dict):
        for item in (handover.get('priority') or []):
            if not isinstance(item, dict):
                continue
            sym = str(item.get('symbol') or '').strip().upper()
            if not sym:
                continue
            if sym not in hyp_syms and sym not in disp_by_sym:
                missing_priority.append({
                    'symbol': sym,
                    'opportunity_id': item.get('opportunity_id'),
                    'horizon': item.get('horizon'),
                    'reason': 'upstream_priority_dropped_without_disposition',
                })

    missing_prior = []
    if isinstance(prior_state, dict):
        for ph in (prior_state.get('hypotheses') or []):
            if not isinstance(ph, dict):
                continue
            if str(ph.get('status') or '').strip().lower() in TERMINAL_PRIOR_STATUSES:
                continue
            sym = str(ph.get('symbol') or '').strip().upper()
            if sym and sym not in hyp_syms and sym not in disp_by_sym:
                missing_prior.append({
                    'symbol': sym,
                    'hypothesis_id': ph.get('hypothesis_id') or ph.get('id'),
                    'reason': 'prior_active_hypothesis_dropped_without_disposition',
                })

    audit = {
        'parity_ok': not missing_priority and not missing_prior,
        'missing_priority': missing_priority,
        'missing_prior': missing_prior,
        'accounted_hypothesis_symbols': sorted(hyp_syms),
        'explicit_disposition_symbols': sorted(disp_by_sym.keys()),
    }
    if strict and not audit['parity_ok']:
        syms = [m['symbol'] for m in missing_priority + missing_prior]
        raise ValueError(f"silent hypothesis lineage drop without disposition: {', '.join(syms)}")
    return audit


def resolve_and_promote_evidence(
    candidate_state,
    *,
    staging_registry=None,
    prior_state=None,
    report_evidence=None,
    handover=None,
    market_context_text=None,
    c03_report_text=None,
    runs_root=None,
    current_run_id=None,
):
    """Stage 2 publication promotion: derive consequential roots, close transitive dependencies,
    exclude dead exploratory handles, and re-verify every promoted artifact on disk.
    """
    out = copy.deepcopy(candidate_state)
    staged_entries = (staging_registry.get('entries') if isinstance(staging_registry, dict) else None) or {}
    cand_reg = out.get('evidence_registry') if isinstance(out.get('evidence_registry'), dict) else {}
    prior_reg = (prior_state.get('evidence_registry') if isinstance(prior_state, dict) else None) or {}

    required_roots = []

    def _add_req(hid):
        if isinstance(hid, str) and hid.strip():
            required_roots.append(hid)

    # 1. Roots from candidate_state benchmark claims, boundaries, and hypotheses
    bstate = out.get('benchmark_state') or {}
    for claim in bstate.get('claims') or []:
        for ref in claim.get('supporting_refs') or []:
            _add_req(ref.get('handle_id'))
    for db in bstate.get('decision_boundaries') or []:
        for ref in db.get('supporting_refs') or []:
            _add_req(ref.get('handle_id'))
    for h in out.get('hypotheses') or []:
        for sh in h.get('supporting_handles') or []:
            _add_req(sh)

    # 2. Roots from handover and report_evidence
    for hid in _collect_handover_handles(handover):
        _add_req(hid)
    if isinstance(report_evidence, dict):
        for hid in (report_evidence.get('evidence_handles') or {}).keys():
            _add_req(hid)

    # 3. Preserve historical handles needed by surviving/untargeted prior items or invalidated records
    preserved_prior_roots = []
    if isinstance(prior_state, dict):
        for hid, ent in prior_reg.items():
            if ent.get('status') in INVALIDATION_TRIGGER_STATUSES:
                preserved_prior_roots.append(hid)
        import c04_state as _c04s
        for hid in _c04s.collect_c04_preserved_handles(prior_state):
            if hid in prior_reg or hid in staged_entries or hid in cand_reg:
                preserved_prior_roots.append(hid)

    # 4. Structured report prose references (only promote tokens that match a known handle in staging or prior)
    known_pool_keys = set(staged_entries) | set(cand_reg) | set(prior_reg)
    report_cited_roots = []
    for txt in (market_context_text, c03_report_text):
        if isinstance(txt, str) and txt:
            for tok in HANDLE32_IN_TEXT_RE.findall(txt):
                if tok in known_pool_keys:
                    report_cited_roots.append(tok)

    required_set = set(required_roots)
    all_roots = list(dict.fromkeys(required_roots + preserved_prior_roots + report_cited_roots))

    # Resolve transitive closure atomically
    promoted = {}
    queue = list(all_roots)
    seen = set()
    transitive_added = 0
    preserved_prior_count = 0

    while queue:
        hid = queue.pop(0)
        if hid in seen:
            continue
        seen.add(hid)
        is_req = hid in required_set

        src_entry = staged_entries.get(hid) or cand_reg.get(hid) or prior_reg.get(hid)
        from_prior = (hid not in staged_entries and hid not in cand_reg and hid in prior_reg)
        if src_entry is None and current_run_id and runs_root is not None and HANDLE32_RE.fullmatch(hid):
            cand_rel = f"research/c03_out/results/{hid}.json"
            try:
                p_cur, _ = _resolve_under_runs_root(runs_root, current_run_id, cand_rel)
                cur_data = json.loads(p_cur.read_text(encoding='utf-8'))
                cur_pv = cur_data.get('provenance') if isinstance(cur_data.get('provenance'), dict) else {}
                cur_tool = cur_pv.get('tool') or 'native_closed_kline_math'
                src_entry = make_registry_entry(
                    runs_root, current_run_id, cand_rel, cur_tool,
                    cur_pv.get('cutoff_ms', (out.get('timestamps') or {}).get('anchor_cutoff_ms', 0)),
                    cur_pv.get('retrieved_ms') or cur_pv.get('created_ms'),
                )
            except (StateValidationError, OSError, ValueError, TypeError):
                src_entry = None
        if src_entry is None:
            if is_req:
                raise StateValidationError(f"unresolved required evidence handle during publication promotion: '{hid}'")
            continue

        _validate_lineage_ids(src_entry.get('archive_run_id'), src_entry.get('source_path'))
        if not isinstance(src_entry.get('sha256'), str) or not HEX64_RE.fullmatch(src_entry['sha256']):
            raise StateValidationError(f"evidence handle '{hid}' missing valid 64-hex sha256")

        deps = list(src_entry.get('dependencies') or [])
        if runs_root is not None:
            rebuilt = make_registry_entry(
                runs_root,
                src_entry['archive_run_id'],
                src_entry['source_path'],
                src_entry['source_type'],
                src_entry['cutoff_ms'],
                src_entry.get('observed_ms'),
            )
            if rebuilt['sha256'] != src_entry['sha256']:
                raise StateValidationError(
                    f"evidence handle '{hid}' SHA-256 mismatch against immutable artifact: "
                    f"recorded={src_entry['sha256']} vs disk={rebuilt['sha256']}"
                )
            # Preserve explicit prior invalidation metadata so invalidated entries never un-invalidate
            prior_ent = prior_reg.get(hid) if isinstance(prior_reg, dict) else None
            if prior_ent and prior_ent.get('status') in INVALIDATION_TRIGGER_STATUSES and prior_ent.get('sha256') == rebuilt['sha256']:
                inv_src = prior_ent
            elif src_entry.get('status') in INVALIDATION_TRIGGER_STATUSES:
                inv_src = src_entry
            else:
                inv_src = None
            if inv_src is not None:
                rebuilt['status'] = inv_src['status']
                rebuilt['eligibility'] = inv_src.get('eligibility', 'requires_revalidation')
                for k in ('invalidated_reason', 'invalidated_ms'):
                    if k in inv_src:
                        rebuilt[k] = inv_src[k]
            if src_entry.get('symbol'):
                rebuilt['symbol'] = src_entry['symbol']
            # Inspect on-disk JSON to guarantee transitive dependency closure even if staging metadata omitted links
            p = _resolve_artifact_path(rebuilt, runs_root)
            if p.suffix.lower() == '.json':
                try:
                    disk_obj = json.loads(p.read_text(encoding='utf-8'))
                    for d in extract_artifact_dependencies(disk_obj):
                        if d not in deps:
                            deps.append(d)
                except (OSError, ValueError, TypeError):
                    pass
            promoted_entry = rebuilt
        else:
            promoted_entry = {
                k: v for k, v in src_entry.items()
                if k not in ('dependencies', 'auto_registered', 'manual_recovery_verified', 'tool')
            }

        promoted[hid] = promoted_entry
        if from_prior:
            preserved_prior_count += 1
        if hid not in all_roots:
            transitive_added += 1

        for dep in deps:
            if dep not in seen:
                if dep in known_pool_keys:
                    queue.append(dep)
                elif current_run_id and src_entry.get('archive_run_id') == current_run_id and runs_root is not None:
                    # Dependency declared by a current-run artifact must exist on disk!
                    cand_rel = f"research/c03_out/results/{dep}.json"
                    try:
                        p_dep, _ = _resolve_under_runs_root(runs_root, current_run_id, cand_rel)
                        dep_data = json.loads(p_dep.read_text(encoding='utf-8'))
                        dep_tool = (dep_data.get('provenance') or {}).get('tool') or 'native_closed_kline_math'
                        staged_entries = dict(staged_entries)
                        staged_entries[dep] = make_registry_entry(
                            runs_root, current_run_id, cand_rel, dep_tool,
                            (dep_data.get('provenance') or {}).get('cutoff_ms', src_entry['cutoff_ms']),
                            (dep_data.get('provenance') or {}).get('created_ms'),
                        )
                        known_pool_keys.add(dep)
                        queue.append(dep)
                    except StateValidationError as exc:
                        raise StateValidationError(
                            f"unresolved transitive dependency '{dep}' referenced by '{hid}'"
                        ) from exc

    out['evidence_registry'] = promoted
    staged_total = len(staged_entries)
    promoted_from_staging = sum(1 for h in promoted if h in staged_entries)
    summary = {
        'promoted_count': len(promoted),
        'staged_total': staged_total,
        'promoted_from_staging': promoted_from_staging,
        'excluded_exploratory_count': max(0, staged_total - promoted_from_staging),
        'required_roots_count': len(required_set),
        'report_cited_roots_count': len(set(report_cited_roots)),
        'transitive_added_count': transitive_added,
        'preserved_prior_count': preserved_prior_count,
    }
    return out, summary


def _check_boundary_source_and_value(boundary, ref, reg_entry, runs_root):
    """Verify authoritative boundary against the real immutable artifact on disk."""
    bid = boundary.get('id', '<unnamed>')
    p = _resolve_artifact_path(reg_entry, runs_root)
    if p.suffix.lower() != '.json':
        raise StateValidationError(f"decision_boundary '{bid}' must reference a JSON artifact, got {p.suffix}")
    data = json.loads(p.read_text(encoding='utf-8'))
    derived_status, derived_tool, is_profile = _derive_source_status(data, reg_entry)

    # Reject ineligible source regardless of self-declared registry label!
    if is_profile and derived_status != 'complete_reconciled':
        raise StateValidationError(
            f"decision_boundary '{bid}' source artifact status is '{derived_status}' (not complete_reconciled)"
        )
    if derived_status in INELIGIBLE_STATUSES:
        raise StateValidationError(
            f"decision_boundary '{bid}' source artifact is ineligible (derived status='{derived_status}')"
        )

    # Check cutoff consistency when provenance carries cutoff_ms
    prov = data.get('provenance') if isinstance(data.get('provenance'), dict) else {}
    if isinstance(prov.get('cutoff_ms'), int) and isinstance(reg_entry.get('cutoff_ms'), int):
        if prov['cutoff_ms'] != reg_entry['cutoff_ms']:
            raise StateValidationError(
                f"decision_boundary '{bid}' cutoff mismatch: registry={reg_entry['cutoff_ms']} vs artifact={prov['cutoff_ms']}"
            )

    # Resolve exact required field path
    field = ref.get('field')
    if not isinstance(field, str) or not field.strip():
        raise StateValidationError(f"decision_boundary '{bid}' supporting_ref requires exact 'field' path")
    try:
        actual, parent_row = _walk_field(data, field)
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise StateValidationError(f"decision_boundary '{bid}' field '{field}' absent in {reg_entry['source_path']}") from exc

    # Verify actual numeric value matches boundary['level'] using trusted validator-controlled tolerances!
    _reject_caller_tolerances(ref, f"decision_boundary '{bid}' supporting_ref")
    level = boundary.get('level')
    if not isinstance(level, (int, float)) or isinstance(level, bool) or not math.isfinite(float(level)):
        raise StateValidationError(f"decision_boundary '{bid}' requires finite numeric 'level'")
    if not isinstance(actual, (int, float)) or isinstance(actual, bool) or not math.isfinite(float(actual)):
        raise StateValidationError(f"decision_boundary '{bid}' referenced field '{field}' is not a finite number: {actual!r}")
    rel_tol, abs_tol = _trusted_numeric_tolerances(field, reg_entry.get('source_type'))
    if not math.isclose(float(actual), float(level), rel_tol=rel_tol, abs_tol=abs_tol):
        raise StateValidationError(
            f"decision_boundary '{bid}' level mismatch against artifact '{field}': boundary={level}, artifact={actual}"
        )

    # Instrument / symbol identity binding
    b_sym = boundary.get('symbol')
    src_sym = (
        (parent_row.get('symbol') if isinstance(parent_row, dict) else None)
        or prov.get('symbol')
        or (prov.get('arguments', {}).get('symbol') if isinstance(prov.get('arguments'), dict) else None)
        or data.get('symbol')
    )
    if src_sym and b_sym and src_sym != b_sym:
        raise StateValidationError(
            f"decision_boundary '{bid}' symbol mismatch: boundary='{b_sym}' vs artifact='{src_sym}'"
        )

    # Lane / scope binding (when artifact specifies a lane)
    b_lane = boundary.get('lane')
    src_lane = (
        (parent_row.get('lane') if isinstance(parent_row, dict) else None)
        or (prov.get('arguments', {}).get('lane') if isinstance(prov.get('arguments'), dict) else None)
        or (data.get('lane') if isinstance(data.get('lane'), str) else None)
    )
    if src_lane and b_lane and src_lane != b_lane:
        raise StateValidationError(
            f"decision_boundary '{bid}' lane mismatch: boundary='{b_lane}' vs artifact='{src_lane}'"
        )
    if isinstance(parent_row, dict) and parent_row.get('status') in INELIGIBLE_STATUSES:
        raise StateValidationError(
            f"decision_boundary '{bid}' references non-evaluated row status='{parent_row.get('status')}'"
        )


def _is_registry_entry_invalidated(reg_entry):
    return (
        str(reg_entry.get('status', '')) in INELIGIBLE_STATUSES
        or str(reg_entry.get('eligibility', '')) in INELIGIBLE_STATUSES
        or str(reg_entry.get('eligibility', '')) == 'scoped_observation_only'
    )


def validate_intelligence_state(state, runs_root=None, *, require_disk_verification=False):
    """Strict validator for Spec §7 intelligence_state schema, immutable lineage, and source-derived eligibility."""
    if not isinstance(state, dict):
        raise StateValidationError('state must be a JSON object')
    if state.get('schema') != STATE_SCHEMA:
        raise StateValidationError(f"invalid schema: expected {STATE_SCHEMA}")
    if type(state.get('revision')) is not int or state['revision'] < 1:
        raise StateValidationError('revision must be integer >= 1')
    if not isinstance(state.get('run_id'), str) or not state['run_id'].strip():
        raise StateValidationError('non-empty run_id required')
    if state.get('publication_status') not in PUBLICATION_STATUSES:
        raise StateValidationError(f"invalid publication_status: {state.get('publication_status')}")
    if state.get('scope_executed') not in SCOPES:
        raise StateValidationError(f"invalid scope_executed: {state.get('scope_executed')}")

    ts = state.get('timestamps') or {}
    for tk in ('anchor_cutoff_ms', 'decision_ms', 'published_ms'):
        if type(ts.get(tk)) is not int or ts[tk] < 0:
            raise StateValidationError(f"timestamp '{tk}' must be integer >= 0")
    if ts.get('last_complete_cutoff_ms') is not None and (type(ts['last_complete_cutoff_ms']) is not int or ts['last_complete_cutoff_ms'] < 0):
        raise StateValidationError('last_complete_cutoff_ms must be null or integer >= 0')
    if ts.get('latest_live_observation_ms') is not None and (type(ts['latest_live_observation_ms']) is not int or ts['latest_live_observation_ms'] < 0):
        raise StateValidationError('latest_live_observation_ms must be null or integer >= 0')

    if require_disk_verification and runs_root is None:
        raise StateValidationError('runs_root is required for authoritative evidence-binding verification')

    reg = state.get('evidence_registry')
    if not isinstance(reg, dict):
        raise StateValidationError('evidence_registry must be an object')
    for hid, entry in reg.items():
        if not isinstance(entry, dict) or not entry.get('source_type') or not entry.get('eligibility') or not entry.get('status'):
            raise StateValidationError(f"invalid evidence_registry entry: {hid}")
        # Finding 1 & 2: ALWAYS require safe immutable lineage fields even without runs_root.
        _validate_lineage_ids(entry.get('archive_run_id'), entry.get('source_path'))
        if not isinstance(entry.get('sha256'), str) or not HEX64_RE.fullmatch(entry['sha256']):
            raise StateValidationError(f"evidence_registry entry '{hid}' missing valid 64-hex sha256")
        if runs_root is not None:
            _resolve_artifact_path(entry, runs_root)

    bstate = state.get('benchmark_state') or {}
    claim_ids = set()

    for claim in bstate.get('claims', []):
        cid = claim.get('id')
        if not cid or cid in claim_ids:
            raise StateValidationError(f"duplicate or missing claim id: {cid}")
        claim_ids.add(cid)
        c_state = claim.get('state', 'active')
        refs = claim.get('supporting_refs') or []
        if not refs:
            raise StateValidationError(f"claim '{cid}' has no supporting_refs")
        for ref in refs:
            hid = ref.get('handle_id')
            if hid not in reg:
                raise StateValidationError(f"claim '{cid}' cites unknown handle '{hid}'")
            _reject_caller_tolerances(ref, f"claim '{cid}' supporting_ref")
            entry = reg[hid]
            if claim.get('requires_full_period_profile'):
                if c_state == 'active' and _is_registry_entry_invalidated(entry):
                    raise StateValidationError(f"claim '{cid}' binds active full-period profile claim to ineligible handle '{hid}'")
                if runs_root is not None and c_state == 'active':
                    data = json.loads(_resolve_artifact_path(entry, runs_root).read_text(encoding='utf-8'))
                    ds, _, _ = _derive_source_status(data, entry)
                    if ds != 'complete_reconciled':
                        raise StateValidationError(f"claim '{cid}' artifact derived status is '{ds}', not complete_reconciled")
            elif runs_root is not None and ref.get('field'):
                _reject_caller_tolerances(ref, f"claim '{cid}' supporting_ref")
                data = json.loads(_resolve_artifact_path(entry, runs_root).read_text(encoding='utf-8'))
                try:
                    actual, _ = _walk_field(data, ref['field'])
                except (KeyError, IndexError, ValueError, TypeError) as exc:
                    raise StateValidationError(f"claim '{cid}' field '{ref['field']}' absent in {entry['source_path']}") from exc
                if 'expected_value' in ref:
                    exp = ref['expected_value']
                    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
                        rel_tol, abs_tol = _trusted_numeric_tolerances(ref['field'], entry.get('source_type'))
                        if not isinstance(actual, (int, float)) or isinstance(actual, bool) or not math.isclose(float(actual), float(exp), rel_tol=rel_tol, abs_tol=abs_tol):
                            raise StateValidationError(f"numeric identity mismatch for '{ref['field']}' in {entry['source_path']}: expected={exp}, actual={actual}")
                    elif actual != exp:
                        raise StateValidationError(f"value identity mismatch for '{ref['field']}' in {entry['source_path']}: expected={exp!r}, actual={actual!r}")

    for db in bstate.get('decision_boundaries', []):
        bid = db.get('id', '<unnamed>')
        b_state = db.get('state', 'active')
        if b_state not in BOUNDARY_STATES:
            raise StateValidationError(f"decision_boundary '{bid}' invalid state: {b_state}")
        refs = db.get('supporting_refs') or []
        if not refs:
            raise StateValidationError(f"decision_boundary '{bid}' has no supporting_refs")
        ref_type = db.get('reference_type', 'fixed_causal')
        if ref_type not in ('fixed_causal', 'rolling'):
            raise StateValidationError(f"decision_boundary '{bid}' invalid reference_type: {ref_type}")
        if ref_type == 'rolling' and not (db.get('lane') and db.get('window')):
            raise StateValidationError(f"rolling decision_boundary '{bid}' must declare lane and window")

        # Historical / requires_revalidation / invalidated boundaries stay preservable!
        if b_state != 'active':
            for ref in refs:
                if ref.get('handle_id') not in reg:
                    raise StateValidationError(f"decision_boundary '{bid}' cites unknown handle '{ref.get('handle_id')}'")
            continue

        # Active authoritative decision boundary: strict verification!
        for ref in refs:
            hid = ref.get('handle_id')
            if hid not in reg:
                raise StateValidationError(f"decision_boundary '{bid}' cites unknown handle '{hid}'")
            entry = reg[hid]
            if _is_registry_entry_invalidated(entry):
                raise StateValidationError(
                    f"active decision_boundary '{bid}' binds to ineligible handle '{hid}' "
                    f"(status={entry.get('status')}, eligibility={entry.get('eligibility')})"
                )
            if not isinstance(ref.get('field'), str) or not ref['field'].strip():
                raise StateValidationError(f"active decision_boundary '{bid}' supporting_ref requires exact 'field' path")
            _reject_caller_tolerances(ref, f"decision_boundary '{bid}' supporting_ref")
            if runs_root is not None:
                _check_boundary_source_and_value(db, ref, entry, runs_root)
            elif require_disk_verification:
                raise StateValidationError(f"active decision_boundary '{bid}' cannot be verified without runs_root")

    hyp_ids = set()
    for h in state.get('hypotheses', []):
        hid_id = h.get('id')
        if not hid_id or hid_id in hyp_ids:
            raise StateValidationError(f"duplicate or missing hypothesis id: {hid_id}")
        hyp_ids.add(hid_id)
        if h.get('state') not in HYPOTHESIS_STATES:
            raise StateValidationError(f"hypothesis '{hid_id}' has invalid state: {h.get('state')}")
        if h.get('state') == 'retired' and not str(h.get('retirement_reason', '')).strip():
            raise StateValidationError(f"hypothesis '{hid_id}' retired without explicit retirement_reason")
        sup = h.get('supporting_handles') or []
        if not sup:
            raise StateValidationError(f"hypothesis '{hid_id}' has no supporting_handles")
        for sh in sup:
            if sh not in reg:
                raise StateValidationError(f"hypothesis '{hid_id}' cites unknown handle '{sh}'")
        for dcid in h.get('dependent_claim_ids') or []:
            if dcid not in claim_ids:
                raise StateValidationError(f"hypothesis '{hid_id}' references unknown dependent_claim_id '{dcid}'")

    ext_clock = state.get('external_clock', [])
    if not isinstance(ext_clock, list) or any(not isinstance(ev, dict) for ev in ext_clock):
        raise StateValidationError('external_clock must be a list of event objects')

    cont = state.get('continuation_recommendation') or {}
    disc = str(cont.get('monitoring_disclaimer', '')).lower()
    if 'no monitoring' not in disc and 'invocation' not in disc:
        raise StateValidationError('continuation_recommendation must include explicit invocation-driven / no-monitoring disclaimer')

    import c04_state as _c04s
    if _c04s.C04_STATE_KEY in state and state[_c04s.C04_STATE_KEY] is not None:
        _c04s.validate_c04_section(state[_c04s.C04_STATE_KEY], reg, err_cls=StateValidationError)
    return True


def invalidate_evidence_handle(state, handle_id, new_status, reason, at_ms=None, *, runs_root=None):
    """Mark an evidence handle invalid/discrepant/repaired/superseded and propagate
    `requires_revalidation` strictly to dependent claims, boundaries, and hypotheses.
    """
    if new_status not in INVALIDATION_TRIGGER_STATUSES:
        raise ValueError(f'new_status must be one of {sorted(INVALIDATION_TRIGGER_STATUSES)}')
    ts = at_ms if at_ms is not None else _now_ms()
    out = copy.deepcopy(state)
    reg = out.get('evidence_registry', {})
    if handle_id not in reg:
        raise KeyError(f'handle not in evidence_registry: {handle_id}')
    reg[handle_id]['status'] = new_status
    reg[handle_id]['eligibility'] = 'requires_revalidation'
    reg[handle_id]['invalidated_reason'] = reason
    reg[handle_id]['invalidated_ms'] = ts

    bstate = out.setdefault('benchmark_state', {})
    affected_claims = set()
    for claim in bstate.get('claims', []):
        if any(r.get('handle_id') == handle_id for r in claim.get('supporting_refs', [])):
            prev_state = claim.get('state', 'active')
            if prev_state != 'requires_revalidation':
                claim['state'] = 'requires_revalidation'
                claim.setdefault('transition_history', []).append({
                    'from': prev_state, 'to': 'requires_revalidation',
                    'trigger_handle': handle_id, 'reason': f'evidence_{new_status}: {reason}', 'at_ms': ts,
                })
            affected_claims.add(claim['id'])

    affected_boundaries = []
    for db in bstate.get('decision_boundaries', []):
        if any(r.get('handle_id') == handle_id for r in db.get('supporting_refs', [])):
            prev_state = db.get('state', 'active')
            if prev_state != 'requires_revalidation':
                db['state'] = 'requires_revalidation'
                db.setdefault('transition_history', []).append({
                    'from': prev_state, 'to': 'requires_revalidation',
                    'trigger_handle': handle_id, 'reason': f'evidence_{new_status}: {reason}', 'at_ms': ts,
                })
            affected_boundaries.append(db.get('id'))

    affected_hyps = []
    for h in out.get('hypotheses', []):
        direct = handle_id in (h.get('supporting_handles') or [])
        transitive = bool(set(h.get('dependent_claim_ids') or []) & affected_claims)
        if direct or transitive:
            prev_state = h.get('state')
            if prev_state not in ('invalidated', 'retired', 'requires_revalidation'):
                h['state'] = 'requires_revalidation'
                h.setdefault('transition_history', []).append({
                    'from': prev_state, 'to': 'requires_revalidation',
                    'trigger_handle': handle_id,
                    'reason': f'dependency_{new_status}: {reason}',
                    'at_ms': ts,
                })
                affected_hyps.append(h['id'])

    import c04_state as _c04s
    if _c04s.C04_STATE_KEY in out and isinstance(out[_c04s.C04_STATE_KEY], dict):
        out = _c04s.propagate_c04_review(
            state, out,
            ineligible_statuses=INELIGIBLE_STATUSES,
            hypothesis_matches_symbol=hypothesis_matches_symbol,
            extra_invalidated_handles=(handle_id,),
            runs_root=runs_root,
            extract_deps=_extract_disk_deps_helper if runs_root is not None else None,
        )
        affected_c04 = sorted(out[_c04s.C04_STATE_KEY].get('requires_review', {}))
    else:
        affected_c04 = []

    return out, {
        'handle_id': handle_id,
        'new_status': new_status,
        'affected_claims': sorted(affected_claims),
        'affected_boundaries': affected_boundaries,
        'affected_hypotheses': affected_hyps,
        'affected_c04_opportunities': affected_c04,
    }


def invalidate_symbols_after_repair(state, repaired_symbols, reason, at_ms=None):
    """Transition any claims/boundaries/hypotheses touching repaired symbols to requires_revalidation."""
    sym_set = set(repaired_symbols or ())
    if not state or not sym_set:
        return state, {'repaired_symbols': [], 'affected_handles': [], 'affected_hypotheses': []}
    ts = at_ms if at_ms is not None else _now_ms()
    out = copy.deepcopy(state)
    affected_handles = set()
    for hid, entry in out.get('evidence_registry', {}).items():
        if entry.get('symbol') in sym_set or any(s in str(entry.get('source_path', '')) for s in sym_set):
            affected_handles.add(hid)
    affected_hyps = []
    for h in out.get('hypotheses', []):
        sym_hit = any(hypothesis_matches_symbol(h, s) for s in sym_set)
        if sym_hit or bool(set(h.get('supporting_handles') or []) & affected_handles):
            prev = h.get('state')
            if prev not in ('invalidated', 'retired', 'requires_revalidation'):
                h['state'] = 'requires_revalidation'
                h.setdefault('transition_history', []).append({
                    'from': prev, 'to': 'requires_revalidation',
                    'reason': f'cache_repair:{reason}', 'symbols': sorted(sym_set), 'at_ms': ts,
                })
                affected_hyps.append(h['id'])
    for db in (out.get('benchmark_state') or {}).get('decision_boundaries', []):
        if db.get('symbol') in sym_set and db.get('state', 'active') == 'active':
            db['state'] = 'requires_revalidation'
            db.setdefault('transition_history', []).append({
                'from': 'active', 'to': 'requires_revalidation',
                'reason': f'cache_repair:{reason}', 'symbols': sorted(sym_set), 'at_ms': ts,
            })
    import c04_state as _c04s
    if _c04s.C04_STATE_KEY in out and isinstance(out[_c04s.C04_STATE_KEY], dict):
        out = _c04s.propagate_c04_review(
            state, out,
            ineligible_statuses=INELIGIBLE_STATUSES,
            hypothesis_matches_symbol=hypothesis_matches_symbol,
            repaired_symbols=sym_set,
        )
        affected_c04 = sorted(out[_c04s.C04_STATE_KEY].get('requires_review', {}))
    else:
        affected_c04 = []
    return out, {
        'repaired_symbols': sorted(sym_set),
        'affected_handles': sorted(affected_handles),
        'affected_hypotheses': affected_hyps,
        'affected_c04_opportunities': affected_c04,
    }


def merge_targeted_update(prior_state, targeted_patch, at_ms=None):
    """Merge validated scoped targeted updates into prior state without overwriting unrelated items."""
    ts = at_ms if at_ms is not None else _now_ms()
    merged = copy.deepcopy(prior_state)
    merged['revision'] = prior_state['revision'] + 1
    merged['run_id'] = targeted_patch['run_id']
    merged['scope_executed'] = 'targeted'
    merged['publication_status'] = targeted_patch.get('publication_status', 'published_partial')
    # Never reset last_complete_cutoff_ms on a targeted run!
    merged['timestamps']['anchor_cutoff_ms'] = targeted_patch['timestamps']['anchor_cutoff_ms']
    merged['timestamps']['latest_live_observation_ms'] = targeted_patch['timestamps'].get('latest_live_observation_ms')
    merged['timestamps']['decision_ms'] = targeted_patch['timestamps'].get('decision_ms', ts)
    merged['timestamps']['published_ms'] = targeted_patch['timestamps'].get('published_ms', ts)
    merged['evidence_registry'].update(targeted_patch.get('evidence_registry', {}))
    by_id = {h['id']: h for h in merged.get('hypotheses', [])}
    for h in targeted_patch.get('hypotheses', []):
        by_id[h['id']] = h
    merged['hypotheses'] = list(by_id.values())
    if targeted_patch.get('continuation_recommendation'):
        merged['continuation_recommendation'] = targeted_patch['continuation_recommendation']
    import c04_state as _c04s
    if _c04s.C04_STATE_KEY in targeted_patch and targeted_patch[_c04s.C04_STATE_KEY] != prior_state.get(_c04s.C04_STATE_KEY):
        raise StateValidationError('upstream targeted patch cannot overwrite c04_intelligence')
    merged = _c04s.propagate_c04_review(
        prior_state,
        merged,
        ineligible_statuses=INELIGIBLE_STATUSES,
        hypothesis_matches_symbol=hypothesis_matches_symbol,
    )
    return merged


def load_intelligence_state(state_path):
    p = Path(state_path)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding='utf-8'))


def _extract_disk_deps_helper(entry, runs_root):
    p = _resolve_artifact_path(entry, runs_root)
    if p.suffix.lower() != '.json':
        return ()
    return extract_artifact_dependencies(json.loads(p.read_text(encoding='utf-8')))


def publish_intelligence_state(
    state_path,
    candidate_state,
    *,
    expected_revision=None,
    runs_root=None,
    prior_state_fallback=None,
    require_disk_verification=True,
    changed_dependency_refs=(),
    repaired_symbols=(),
    lease_token=None,
    fencing_generation=None,
    run_id=None,
    require_lease=False,
):
    """Atomically stage, validate against immutable disk artifacts, revision-check, and publish."""
    target = Path(state_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + '.lock')
    staging_path = target.with_name('intelligence_state.staging.json')

    import c04_state as _c04s
    with _file_lock(lock_path, timeout_s=30.0):
        _verify_research_lease(
            target.parent,
            lease_token=lease_token,
            fencing_generation=fencing_generation,
            run_id=run_id,
            require_active=require_lease,
        )
        current = load_intelligence_state(target) if target.is_file() else prior_state_fallback
        cur_rev = current['revision'] if isinstance(current, dict) and type(current.get('revision')) is int else 0
        if expected_revision is not None and cur_rev != expected_revision:
            raise RevisionConflictError(f'expected revision {expected_revision}, actual {cur_rev}')

        to_publish = copy.deepcopy(candidate_state)
        if to_publish.get(_c04s.C04_STATE_KEY) is not None and not (isinstance(current,dict) and isinstance(current.get(_c04s.C04_STATE_KEY),dict)):
            raise StateValidationError('only C04 publisher may introduce authoritative C04 intelligence')
        if isinstance(current, dict) and _c04s.C04_STATE_KEY in current and isinstance(current[_c04s.C04_STATE_KEY], dict):
            cur_c04 = current[_c04s.C04_STATE_KEY]
            if _c04s.C04_STATE_KEY in to_publish:
                cand_c04 = to_publish[_c04s.C04_STATE_KEY]
                if not isinstance(cand_c04, dict):
                    raise StateValidationError('upstream publication cannot replace c04_intelligence directly')
                immutable_keys = ('schema', 'history', 'checkpoints', 'confirmations', 'handle_dependencies', 'last_c04_publication', 'opportunity_publications')
                if any(cand_c04.get(k) != cur_c04.get(k) for k in immutable_keys):
                    raise StateValidationError('upstream publication cannot alter c04_intelligence history or checkpoints')
                cur_rr = cur_c04.get('requires_review') or {}
                cand_rr = cand_c04.get('requires_review') if isinstance(cand_c04.get('requires_review'), dict) else None
                if cand_rr is None or any(not set(cur_rr.get(oid, ())) <= set(cand_rr.get(oid, ())) for oid in cur_rr):
                    raise StateValidationError('upstream publication cannot clear c04_intelligence review markers')
                # Merge upstream-added review reasons (e.g. from invalidate_symbols_after_repair) before propagating.
                base_for_c04 = copy.deepcopy(current)
                base_for_c04[_c04s.C04_STATE_KEY]['requires_review'] = copy.deepcopy(cand_rr)
            else:
                base_for_c04 = current
            to_publish = _c04s.propagate_c04_review(
                base_for_c04,
                to_publish,
                ineligible_statuses=INELIGIBLE_STATUSES,
                hypothesis_matches_symbol=hypothesis_matches_symbol,
                repaired_symbols=repaired_symbols,
                changed_dependency_refs=changed_dependency_refs,
                runs_root=runs_root,
                extract_deps=_extract_disk_deps_helper if runs_root is not None else None,
            )

        if to_publish.get('scope_executed') != 'complete' or to_publish.get('publication_status') != 'published':
            prev_complete = (current or {}).get('timestamps', {}).get('last_complete_cutoff_ms')
            to_publish.setdefault('timestamps', {})['last_complete_cutoff_ms'] = prev_complete
        else:
            to_publish.setdefault('timestamps', {})['last_complete_cutoff_ms'] = to_publish['timestamps']['anchor_cutoff_ms']

        if to_publish.get('revision') is None:
            to_publish['revision'] = cur_rev + 1
        elif to_publish['revision'] != cur_rev + 1:
            if expected_revision is None and current is not None:
                raise RevisionConflictError(f'candidate revision {to_publish["revision"]} does not follow current revision {cur_rev}')

        if isinstance(current, dict):
            to_publish['lane_migrations'] = _merge_lane_migrations(
                current.get('lane_migrations'),
                to_publish.get('lane_migrations'),
            )
            cutoff_for_lane = (to_publish.get('timestamps') or {}).get('anchor_cutoff_ms') or _now_ms()
            detected = _detect_lane_events(
                current.get('hypotheses') or [],
                to_publish.get('hypotheses') or [],
                cutoff_ms=int(cutoff_for_lane),
                run_id=run_id or to_publish.get('last_run_id'),
                predecessor_revision=current.get('revision'),
                successor_revision=to_publish.get('revision'),
            )
            if detected:
                _append_lane_events(to_publish, detected)
        write_json(staging_path, to_publish)
        try:
            validate_intelligence_state(
                to_publish,
                runs_root=runs_root,
                require_disk_verification=require_disk_verification,
            )
        except BaseException:
            staging_path.unlink(missing_ok=True)
            raise

        # Strict lock order: state.lock (held) -> lease.mutex (held across final fencing check + replace).
        try:
            with _hold_fenced_mutation(
                target.parent,
                lease_token=lease_token,
                fencing_generation=fencing_generation,
                run_id=run_id,
            ):
                _revision_safe_backup(target)
                staging_path.replace(target)
        except BaseException:
            staging_path.unlink(missing_ok=True)
            raise
        return to_publish


def publish_c04_intelligence(
    state_path,
    draft,
    context,
    *,
    runs_root,
    expected_revision,
    chart_dir=None,
    snapshot=None,
    authorized_handles=(),
    authorized_registry_entries=None,
    at_ms=None,
    lease_token=None,
    fencing_generation=None,
    run_id=None,
    require_lease=False,
):
    """Atomically validate and publish C04 opportunity intelligence under the single state revision owner."""
    target = Path(state_path).resolve()
    if runs_root is None:
        raise StateValidationError('runs_root required for authoritative C04 publication')
    lock_path = target.with_name(target.name + '.lock')
    staging_path = target.with_name('intelligence_state.staging.json')
    ts = _now_ms() if at_ms is None else at_ms

    import c04_state as _c04s
    with _file_lock(lock_path, timeout_s=30.0):
        _verify_research_lease(
            target.parent,
            lease_token=lease_token,
            fencing_generation=fencing_generation,
            run_id=run_id,
            require_active=require_lease,
        )
        current = load_intelligence_state(target)
        if current is None:
            raise StateValidationError('cannot publish C04 intelligence before base intelligence_state.json exists')
        to_publish, receipt = _c04s.prepare_c04_state_update(
            current,
            draft,
            context,
            runs_root=runs_root,
            expected_revision=expected_revision,
            chart_dir=chart_dir,
            snapshot=snapshot,
            authorized_handles=authorized_handles,
            authorized_registry_entries=authorized_registry_entries,
            at_ms=ts,
            err_cls=StateValidationError,
            rev_err_cls=RevisionConflictError,
        )
        to_publish.setdefault('timestamps', {})['last_complete_cutoff_ms'] = (current.get('timestamps') or {}).get('last_complete_cutoff_ms')
        prior_c04_sec = (current.get(_c04s.C04_STATE_KEY) or {}) if isinstance(current, dict) else {}
        prior_opps = list(_c04s.latest_dossiers_by_id(prior_c04_sec).values()) if isinstance(prior_c04_sec, dict) else []
        new_opps = (draft.get('opportunities') or []) if isinstance(draft, dict) else []
        to_publish['lane_migrations'] = _merge_lane_migrations(
            current.get('lane_migrations') if isinstance(current, dict) else None,
            to_publish.get('lane_migrations'),
        )
        detected_c04 = _detect_lane_events(
            prior_opps,
            new_opps,
            cutoff_ms=int(draft.get('source_cutoff_ms') or ts),
            run_id=draft.get('c04_run_id'),
            predecessor_revision=current.get('revision') if isinstance(current, dict) else None,
            successor_revision=to_publish.get('revision'),
        )
        if detected_c04:
            _append_lane_events(to_publish, detected_c04)
        write_json(staging_path, to_publish)
        try:
            validate_intelligence_state(
                to_publish,
                runs_root=runs_root,
                require_disk_verification=True,
            )
        except BaseException:
            staging_path.unlink(missing_ok=True)
            raise
        try:
            with _hold_fenced_mutation(
                target.parent,
                lease_token=lease_token,
                fencing_generation=fencing_generation,
                run_id=run_id,
            ):
                _revision_safe_backup(target)
                staging_path.replace(target)
        except BaseException:
            staging_path.unlink(missing_ok=True)
            raise
        return to_publish, receipt


def publish_c04_reassessment(state_path, opportunity_id, *, runs_root, expected_revision,
                             expected_opportunity_revision, now_ms, observation_receipts,
                             confirmation_requests=(), authorized_handles=(), at_ms=None,
                             lease_token=None, fencing_generation=None, run_id=None):
    """Host-only atomic reassessment; no acquisition or model-facing write access.

    `observation_receipts` and authorized handles must be supplied by the trusted
    host from its own acquisition/evidence records, not by an untrusted model.
    """
    from c04_refresh import prepare_authoritative_reassessment
    target=Path(state_path).resolve()
    if runs_root is None: raise StateValidationError('runs_root required')
    staging=target.with_name('intelligence_state.staging.json')
    with _file_lock(target.with_name(target.name+'.lock'),timeout_s=30.0):
        current=load_intelligence_state(target)
        if current is None: raise StateValidationError('missing authoritative state')
        validate_intelligence_state(current,runs_root=runs_root,require_disk_verification=True)
        updated,receipt=prepare_authoritative_reassessment(current,opportunity_id,runs_root=runs_root,
             expected_revision=expected_revision,expected_opportunity_revision=expected_opportunity_revision,
             now_ms=now_ms,observation_receipts=observation_receipts,confirmation_requests=confirmation_requests,
             authorized_handles=authorized_handles)
        updated['timestamps']['published_ms']=_now_ms() if at_ms is None else at_ms
        try:
            write_json(staging,updated)
            validate_intelligence_state(updated,runs_root=runs_root,require_disk_verification=True)
            with _hold_fenced_mutation(
                target.parent,
                lease_token=lease_token,
                fencing_generation=fencing_generation,
                run_id=run_id,
            ):
                _revision_safe_backup(target)
                staging.replace(target)
        except BaseException:
            staging.unlink(missing_ok=True)
            raise
        return updated,receipt
