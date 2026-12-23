"""OS-mutex-synchronized, fenced, session-scoped global research lease (v1.3 hardened).

Fixes Finding 01 & Finding 02:
- Atomic Commit Boundary: `hold_fenced_mutation()` holds `active_research.lease.mutex`
  across final fencing verification AND authoritative state replacement (`os.replace`),
  eliminating any race where Session B reclaims while Session A commits.
- Consistent Lock Order: Callers always acquire `intelligence_state.json.lock` BEFORE
  `active_research.lease.mutex` (never reverse) to prevent deadlocks.
- Fail-Closed Corrupt Metadata: Malformed or unreadable `active_research.lease.json`
  or `active_research.fencing.json` NEVER silently resets to unlocked or generation 1.
  Recovery requires explicit `owner_override=True`, `override_reason`, and a positive
  `min_fencing_generation` recovery floor.
- Explicit Lifecycle States: Distinguishes `active`, `awaiting_owner_review`,
  `released_c03_only`, `released_c04_published`, `aborted_owner`,
  `aborted_quota_exhausted`, `failed_confirmed`, and `interrupted_recoverable`.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import time
import uuid

from c03_acquisition import _file_lock


LEASE_SCHEMA = 'openbot-research-lease-v1'
LEASE_FILENAME = 'active_research.lease.json'
FENCING_FILENAME = 'active_research.fencing.json'
MUTEX_FILENAME = 'active_research.lease.mutex'
DEFAULT_TTL_MS = 45 * 60 * 1000

ACTIVE_LEASE_STATES = frozenset({'active', 'awaiting_owner_review', 'interrupted_recoverable'})
TERMINAL_LEASE_STATES = frozenset({
    'released_c03_only',
    'released_c04_published',
    'aborted_owner',
    'aborted_quota_exhausted',
    'failed_confirmed',
    'released',  # backward-compatible alias
})
ALL_LEASE_STATES = ACTIVE_LEASE_STATES | TERMINAL_LEASE_STATES


class ActiveResearchLockError(RuntimeError):
    """Raised on lease contention, fencing mismatch, or fail-closed metadata corruption."""

    def __init__(self, message: str, holder: dict | None = None, code: str = 'lease_error'):
        super().__init__(message)
        self.holder = holder or {}
        self.code = code


def _now_ms() -> int:
    return int(time.time() * 1000)


def _windows_pid_alive(pid: int) -> bool | None:
    """Read-only Windows liveness check. Never signal or terminate a process."""
    import ctypes
    from ctypes import wintypes

    # Reject values that cannot be represented by DWORD rather than truncating.
    if type(pid) is not int or not 0 < pid <= 0xffffffff:
        return None
    try:
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        open_process = kernel.OpenProcess
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        open_process.restype = wintypes.HANDLE
        wait = kernel.WaitForSingleObject
        wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        wait.restype = wintypes.DWORD
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        close.restype = wintypes.BOOL

        # SYNCHRONIZE only: sufficient to observe a process object's signaled state.
        handle = open_process(0x00100000, False, pid)
        if not handle:
            # For a valid positive PID, invalid parameter is the absent-PID
            # result. Access denied and every other error are inconclusive.
            return False if ctypes.get_last_error() == 87 else None
        try:
            result = wait(handle, 0)  # zero timeout, not a signal
            if result == 0:         # WAIT_OBJECT_0: process terminated
                return False
            if result == 0x102:     # WAIT_TIMEOUT: process still running
                return True
            return None             # WAIT_FAILED/unexpected: fail closed
        finally:
            close(handle)
    except (OSError, AttributeError, OverflowError, ValueError):
        return None


def _pid_alive(pid: int | None) -> bool | None:
    if type(pid) is not int or pid <= 0:
        return None
    if os.name == 'nt':
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError, ValueError):
        # Unknown must never authorize automatic lease reclaim.
        return None


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{uuid.uuid4().hex[:12]}.tmp')
    try:
        with open(tmp, 'x', encoding='utf-8', newline='\n') as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write('\n')
            fh.flush()
            os.fsync(fh.fileno())
        last_err = None
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.05 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        tmp.unlink(missing_ok=True)


def _read_json_strict(path: Path, label: str) -> tuple[dict | None, str | None]:
    """Return `(data, error_reason)`. Missing file => `(None, None)`. Corrupt => `(None, reason)`."""
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return None, f'{label}_not_json_object'
        return data, None
    except (OSError, ValueError, TypeError) as exc:
        return None, f'{label}_corrupt:{type(exc).__name__}'


def _paths(state_dir: str | Path) -> tuple[Path, Path, Path]:
    sd = Path(state_dir).resolve()
    return sd / LEASE_FILENAME, sd / FENCING_FILENAME, sd / MUTEX_FILENAME


def _validate_authority_files(
    lease_path: Path,
    fencing_path: Path,
    *,
    allow_corrupt_override: bool = False,
) -> tuple[dict | None, int, str | None]:
    """Fail-closed reader for lease and fencing metadata."""
    lease_obj, lease_err = _read_json_strict(lease_path, 'lease')
    fencing_obj, fencing_err = _read_json_strict(fencing_path, 'fencing')

    if lease_obj is not None:
        if lease_obj.get('schema') != LEASE_SCHEMA or lease_obj.get('state') not in ALL_LEASE_STATES:
            lease_err = 'lease_schema_or_state_invalid'
        elif type(lease_obj.get('fencing_generation')) is not int or lease_obj['fencing_generation'] < 1:
            lease_err = 'lease_fencing_generation_invalid'

    if fencing_obj is not None:
        fg = fencing_obj.get('fencing_generation')
        if type(fg) is not int or fg < 1:
            fencing_err = 'fencing_counter_invalid'

    corrupt_reason = '; '.join(x for x in (lease_err, fencing_err) if x) or None
    if corrupt_reason and not allow_corrupt_override:
        raise ActiveResearchLockError(
            f'corrupt authority metadata ({corrupt_reason}); fail-closed until controlled owner override recovery',
            code='corrupt_authority_metadata_requires_owner_override',
        )

    cur_gen = 0
    if isinstance(fencing_obj, dict) and type(fencing_obj.get('fencing_generation')) is int:
        cur_gen = max(cur_gen, fencing_obj['fencing_generation'])
    if isinstance(lease_obj, dict) and type(lease_obj.get('fencing_generation')) is int:
        cur_gen = max(cur_gen, lease_obj['fencing_generation'])
    return lease_obj, cur_gen, corrupt_reason


def _write_next_fencing(fencing_path: Path, cur_gen: int, *, min_floor: int | None = None) -> int:
    base = cur_gen
    if type(min_floor) is int and min_floor > base:
        base = min_floor
    nxt = base + 1
    _atomic_write_json(fencing_path, {'fencing_generation': nxt, 'updated_ms': _now_ms()})
    return nxt


def _evaluate_reclaimability(
    meta: dict | None,
    *,
    current_ms: int,
    current_host: str,
    owner_override: bool = False,
) -> tuple[bool, str]:
    if not meta or meta.get('state') not in ACTIVE_LEASE_STATES:
        return True, 'no_active_lease'
    if owner_override:
        return True, 'owner_override'
    if meta.get('state') == 'awaiting_owner_review':
        return False, 'awaiting_owner_review_requires_owner_action'

    hb_ms = meta.get('heartbeat_ms') or meta.get('acquired_ms') or 0
    ttl_ms = meta.get('ttl_ms') or DEFAULT_TTL_MS
    heartbeat_expired = (type(hb_ms) is int and type(ttl_ms) is int and (current_ms - hb_ms) >= ttl_ms)

    holder_host = meta.get('host')
    ctrl_pid = meta.get('controlling_pid')
    if holder_host == current_host and type(ctrl_pid) is int and ctrl_pid > 0:
        alive = _pid_alive(ctrl_pid)
        if alive is False:
            return True, 'controlling_pid_dead'
        if alive is True:
            if heartbeat_expired:
                return False, 'heartbeat_stale_but_controlling_pid_alive'
            return False, 'active'

    if heartbeat_expired:
        if holder_host == current_host and ctrl_pid is None:
            pids = [p for p in (meta.get('invoker_pid'), meta.get('renewed_by_pid')) if type(p) is int and p > 0]
            if pids and all(_pid_alive(p) is False for p in pids):
                return True, 'heartbeat_stale_and_holder_pid_dead'
        return False, 'heartbeat_stale_requires_owner_override_or_dead_pid'
    return False, 'active'


def inspect_lease(state_dir: str | Path, *, current_ms: int | None = None) -> dict:
    """Read-only lease inspection; reports fail-closed corruption explicitly."""
    lease_path, fencing_path, mutex_path = _paths(state_dir)
    if not lease_path.is_file() and not fencing_path.is_file():
        return {
            'locked': False,
            'corrupt': False,
            'reclaimable': False,
            'reason': 'unlocked',
            'fencing_generation': 0,
            'path': str(lease_path),
            'holder': None,
        }
    with _file_lock(mutex_path, timeout_s=15.0):
        meta, cur_gen, corrupt_reason = _validate_authority_files(
            lease_path, fencing_path, allow_corrupt_override=True
        )
    if corrupt_reason:
        return {
            'locked': True,
            'corrupt': True,
            'reclaimable': False,
            'reason': f'corrupt_authority_metadata:{corrupt_reason}',
            'fencing_generation': cur_gen,
            'path': str(lease_path),
            'holder': meta,
        }
    now = _now_ms() if current_ms is None else current_ms
    if not meta or meta.get('state') not in ACTIVE_LEASE_STATES:
        return {
            'locked': False,
            'corrupt': False,
            'reclaimable': False,
            'reason': (meta or {}).get('state', 'unlocked'),
            'fencing_generation': cur_gen,
            'path': str(lease_path),
            'holder': meta,
        }
    reclaimable, reason = _evaluate_reclaimability(
        meta, current_ms=now, current_host=socket.gethostname(), owner_override=False
    )
    return {
        'locked': True,
        'corrupt': False,
        'reclaimable': reclaimable,
        'reason': reason,
        'fencing_generation': cur_gen,
        'path': str(lease_path),
        'holder': meta,
    }


def acquire_lease(
    state_dir: str | Path,
    *,
    owner: str = 'market_researcher',
    run_id: str,
    phase: str = 'c01_acquiring',
    controlling_pid: int | None = None,
    ttl_ms: int = DEFAULT_TTL_MS,
    mode: str = 'production',
    owner_override: bool = False,
    override_reason: str | None = None,
    min_fencing_generation: int | None = None,
    current_ms: int | None = None,
) -> dict | None:
    """Acquire a fenced session-scoped research lease under OS-level mutex (fail-closed on corruption)."""
    if mode == 'read_only':
        raise ActiveResearchLockError(
            'read_only mode cannot acquire a production research lease',
            code='read_only_cannot_acquire',
        )
    if mode not in ('production', 'isolated_dev'):
        raise ValueError(f'unsupported lock mode: {mode}')
    if not run_id or not isinstance(run_id, str):
        raise ValueError('run_id must be a non-empty string')

    lease_path, fencing_path, mutex_path = _paths(state_dir)
    if mode == 'isolated_dev':
        if lease_path.is_file() or fencing_path.is_file():
            existing_ro, _, corrupt_err = _validate_authority_files(
                lease_path, fencing_path, allow_corrupt_override=True
            )
            if corrupt_err or (existing_ro and existing_ro.get('state') in ACTIVE_LEASE_STATES):
                raise ActiveResearchLockError(
                    'isolated_dev mode cannot bypass an active or corrupt lease in this state directory',
                    holder=existing_ro,
                    code='isolated_dev_bypass_blocked',
                )
        return None

    now = _now_ms() if current_ms is None else current_ms
    host = socket.gethostname()
    with _file_lock(mutex_path, timeout_s=15.0):
        existing, cur_gen, corrupt_reason = _validate_authority_files(
            lease_path, fencing_path, allow_corrupt_override=owner_override
        )
        if corrupt_reason:
            if not owner_override or not override_reason or not str(override_reason).strip():
                raise ActiveResearchLockError(
                    f'corrupt authority metadata ({corrupt_reason}); requires owner_override=True and override_reason',
                    code='corrupt_authority_metadata_requires_owner_override',
                )
            if type(min_fencing_generation) is not int or min_fencing_generation < 1:
                raise ActiveResearchLockError(
                    'corrupt authority recovery requires explicit positive min_fencing_generation floor',
                    code='corrupt_recovery_requires_fencing_floor',
                )

        reclaimed_from = None
        if corrupt_reason:
            reclaimed_from = {
                'reason': f'corrupt_metadata_recovery:{corrupt_reason}',
                'override_reason': str(override_reason).strip(),
                'reclaimed_ms': now,
                'min_fencing_generation_floor': min_fencing_generation,
            }
        elif existing and existing.get('state') in ACTIVE_LEASE_STATES:
            can_reclaim, reason = _evaluate_reclaimability(
                existing, current_ms=now, current_host=host, owner_override=owner_override
            )
            if not can_reclaim:
                raise ActiveResearchLockError(
                    f"active research lease already held (owner={existing.get('owner')} "
                    f"run_id={existing.get('run_id')} phase={existing.get('phase')} "
                    f"gen={existing.get('fencing_generation')} reason={reason})",
                    holder=existing,
                    code=reason,
                )
            reclaimed_from = {
                'reason': reason,
                'override_reason': override_reason if owner_override else None,
                'reclaimed_ms': now,
                'previous_owner': existing.get('owner'),
                'previous_run_id': existing.get('run_id'),
                'previous_phase': existing.get('phase'),
                'previous_state': existing.get('state'),
                'previous_controlling_pid': existing.get('controlling_pid'),
                'previous_fencing_generation': existing.get('fencing_generation'),
            }

        gen = _write_next_fencing(fencing_path, cur_gen, min_floor=min_fencing_generation)
        payload = {
            'schema': LEASE_SCHEMA,
            'state': 'active',
            'lease_token': uuid.uuid4().hex,
            'fencing_generation': gen,
            'owner': owner,
            'run_id': run_id,
            'phase': phase,
            'controlling_pid': controlling_pid,
            'invoker_pid': os.getpid(),
            'host': host,
            'acquired_ms': now,
            'heartbeat_ms': now,
            'ttl_ms': int(ttl_ms),
        }
        if reclaimed_from is not None:
            payload['reclaimed_from'] = reclaimed_from
        _atomic_write_json(lease_path, payload)
        return payload


def _verify_unlocked(
    lease_path: Path,
    fencing_path: Path,
    *,
    lease_token: str | None,
    fencing_generation: int | None,
    run_id: str | None = None,
    require_active: bool = True,
) -> dict | None:
    """Internal verification helper — caller MUST already hold `active_research.lease.mutex`."""
    current, cur_gen, _ = _validate_authority_files(lease_path, fencing_path, allow_corrupt_override=False)
    if current is None or current.get('state') not in ACTIVE_LEASE_STATES:
        if require_active:
            raise ActiveResearchLockError(
                'no active research lease held for authoritative mutation',
                holder=current,
                code='no_active_lease',
            )
        return None
    if not lease_token or current.get('lease_token') != lease_token:
        raise ActiveResearchLockError(
            f"lease ownership mismatch (active run_id={current.get('run_id')} gen={current.get('fencing_generation')})",
            holder=current,
            code='lease_displaced_or_token_mismatch',
        )
    if type(fencing_generation) is not int or current.get('fencing_generation') != fencing_generation or fencing_generation < cur_gen:
        raise ActiveResearchLockError(
            f"stale fencing generation {fencing_generation} (current={current.get('fencing_generation')}, max={cur_gen})",
            holder=current,
            code='fencing_generation_stale',
        )
    if run_id is not None and current.get('run_id') != run_id:
        raise ActiveResearchLockError(
            f"lease run_id mismatch (expected={run_id}, active={current.get('run_id')})",
            holder=current,
            code='lease_run_mismatch',
        )
    return current


def verify_lease(
    state_dir: str | Path,
    *,
    lease_token: str | None,
    fencing_generation: int | None,
    run_id: str | None = None,
    require_active: bool = True,
) -> dict | None:
    lease_path, fencing_path, mutex_path = _paths(state_dir)
    with _file_lock(mutex_path, timeout_s=15.0):
        return _verify_unlocked(
            lease_path, fencing_path,
            lease_token=lease_token,
            fencing_generation=fencing_generation,
            run_id=run_id,
            require_active=require_active,
        )


@contextmanager
def hold_fenced_mutation(
    state_dir: str | Path,
    *,
    lease_token: str | None,
    fencing_generation: int | None,
    run_id: str | None = None,
    require_active: bool = False,
):
    """Hold `active_research.lease.mutex` indivisibly across final fencing check + state replace.

    Lock ordering invariant: callers MUST already hold `intelligence_state.json.lock`
    before entering `hold_fenced_mutation()`. No reclaimer can displace the lease
    while the commit replacement executes inside this block.
    """
    lease_path, fencing_path, mutex_path = _paths(state_dir)
    # Any publication initiated under a production lease (credentials supplied) MUST fail
    # if that lease was released, cancelled, or displaced before commit.
    eff_require_active = bool(require_active or lease_token is not None or fencing_generation is not None)
    with _file_lock(mutex_path, timeout_s=15.0):
        verified = _verify_unlocked(
            lease_path, fencing_path,
            lease_token=lease_token,
            fencing_generation=fencing_generation,
            run_id=run_id,
            require_active=eff_require_active,
        )
        yield verified


def renew_lease(
    state_dir: str | Path,
    *,
    lease_token: str,
    fencing_generation: int,
    run_id: str | None = None,
    phase: str | None = None,
    state: str | None = None,
    controlling_pid: int | None = None,
    current_ms: int | None = None,
) -> dict:
    """Verify and refresh heartbeat/phase/state of an active lease under OS-level mutex."""
    if state is not None and state not in ACTIVE_LEASE_STATES:
        raise ValueError(f'renew_lease state must be in {sorted(ACTIVE_LEASE_STATES)}')
    lease_path, fencing_path, mutex_path = _paths(state_dir)
    now = _now_ms() if current_ms is None else current_ms
    with _file_lock(mutex_path, timeout_s=15.0):
        current = _verify_unlocked(
            lease_path, fencing_path,
            lease_token=lease_token,
            fencing_generation=fencing_generation,
            run_id=run_id,
            require_active=True,
        )
        current['heartbeat_ms'] = now
        current['renewed_by_pid'] = os.getpid()
        if phase is not None:
            current['phase'] = phase
        if state is not None:
            current['state'] = state
        if controlling_pid is not None:
            current['controlling_pid'] = controlling_pid
        _atomic_write_json(lease_path, current)
        return current


def release_lease(
    state_dir: str | Path,
    *,
    lease_token: str | None = None,
    fencing_generation: int | None = None,
    run_id: str | None = None,
    reason: str = 'completed',
    terminal_state: str = 'released_c04_published',
    owner_override: bool = False,
    current_ms: int | None = None,
) -> dict:
    """Transition an active lease to an explicit terminal state under OS-level mutex."""
    if terminal_state not in TERMINAL_LEASE_STATES:
        raise ValueError(f'terminal_state must be in {sorted(TERMINAL_LEASE_STATES)}')
    lease_path, fencing_path, mutex_path = _paths(state_dir)
    now = _now_ms() if current_ms is None else current_ms
    with _file_lock(mutex_path, timeout_s=15.0):
        current, cur_gen, corrupt_reason = _validate_authority_files(
            lease_path, fencing_path, allow_corrupt_override=owner_override
        )
        if corrupt_reason:
            if not owner_override:
                raise ActiveResearchLockError(
                    f'cannot release corrupt authority metadata without owner_override ({corrupt_reason})',
                    code='corrupt_authority_metadata_requires_owner_override',
                )
            nxt = _write_next_fencing(fencing_path, max(cur_gen, 1))
            cleared = {
                'schema': LEASE_SCHEMA,
                'state': terminal_state,
                'lease_token': None,
                'fencing_generation': nxt,
                'released_ms': now,
                'release_reason': reason,
                'released_by_override': True,
            }
            _atomic_write_json(lease_path, cleared)
            return {'released': True, 'terminal_state': terminal_state, 'reason': reason, 'fencing_generation': nxt}

        if not current or current.get('state') not in ACTIVE_LEASE_STATES:
            return {'released': False, 'reason': 'already_unlocked'}
        if not owner_override:
            _verify_unlocked(
                lease_path, fencing_path,
                lease_token=lease_token,
                fencing_generation=fencing_generation,
                run_id=run_id,
                require_active=True,
            )
        current['state'] = terminal_state
        current['released_ms'] = now
        current['release_reason'] = reason
        current['released_by_override'] = bool(owner_override)
        _atomic_write_json(lease_path, current)
        return {
            'released': True,
            'terminal_state': terminal_state,
            'reason': reason,
            'fencing_generation': current.get('fencing_generation'),
        }



def reconcile_published_lease(
    state_dir: str | Path,
    *,
    registry_path: str | Path | None = None,
    run_id: str | None = None,
    current_ms: int | None = None,
) -> dict:
    """Idempotently release a stuck c04_running lease when authoritative state proves publication committed."""
    lease_path, fencing_path, mutex_path = _paths(state_dir)
    reg = Path(registry_path).resolve() if registry_path else (Path(state_dir).resolve() / 'intelligence_state.json')
    now = _now_ms() if current_ms is None else current_ms
    with _file_lock(mutex_path, timeout_s=15.0):
        current, _, corrupt_reason = _validate_authority_files(
            lease_path, fencing_path, allow_corrupt_override=False
        )
        if corrupt_reason or not current or current.get('state') not in ACTIVE_LEASE_STATES:
            return {'reconciled': False, 'reason': 'already_unlocked'}
        if current.get('phase') != 'c04_running':
            return {'reconciled': False, 'reason': f"phase_not_c04_running:{current.get('phase')}"}
        if run_id is not None and current.get('run_id') != run_id:
            return {'reconciled': False, 'reason': 'run_id_mismatch'}
        if not reg.is_file() or reg.is_symlink():
            return {'reconciled': False, 'reason': 'authoritative_state_absent'}
        try:
            state_obj = json.loads(reg.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {'reconciled': False, 'reason': 'authoritative_state_unreadable'}
        last_pub = ((state_obj.get('c04_intelligence') or {}).get('last_c04_publication') or {})
        if last_pub.get('source_run_id') != current.get('run_id'):
            return {'reconciled': False, 'reason': 'run_not_committed_in_authoritative_state'}
        current['state'] = 'released_c04_published'
        current['released_ms'] = now
        current['release_reason'] = 'reconciled_from_committed_authoritative_state'
        current['released_by_override'] = False
        _atomic_write_json(lease_path, current)
        return {
            'reconciled': True,
            'released': True,
            'terminal_state': 'released_c04_published',
            'run_id': current.get('run_id'),
            'fencing_generation': current.get('fencing_generation'),
        }

inspect_lock = inspect_lease
