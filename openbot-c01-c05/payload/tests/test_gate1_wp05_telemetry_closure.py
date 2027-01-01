"""Gate 1 WP05 closure tests: concurrency-safe JSONL trace, malformed-line reporting, compact context, batch UX, and honest telemetry."""
import concurrent.futures
import json
import subprocess
import sys
from pathlib import Path

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c04_tool
from c04_workspace import C04Workspace
from diagnostic_spans import append_jsonl_locked


def test_wp05_parallel_thread_and_multiprocess_jsonl_append_integrity(tmp_path):
    """Concurrent multi-thread and multi-process JSONL appends produce zero malformed lines."""
    trace_path = tmp_path / 'c04_tool_trace.jsonl'

    # 1. Thread concurrency stress (8 threads x 15 writes = 120 lines)
    def _thread_worker(tid):
        for i in range(15):
            append_jsonl_locked(trace_path, {
                'ts_ms': 1798801700000 + tid * 100 + i,
                'tool': 'frozen_measures',
                'worker': f'thread-{tid}-{i}',
                'payload': 'x' * 300,
                'elapsed_ms': 5.0,
                'output_bytes': 512,
                'is_error': False,
            })

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(_thread_worker, range(8)))

    # 2. Multi-process concurrency stress (4 processes x 20 writes = 80 lines)
    script = (
        f"import sys; sys.path.insert(0, {str(RUNTIME)!r}); "
        "from diagnostic_spans import append_jsonl_locked; "
        "import os; "
        f"p = {str(trace_path)!r}; "
        "pid = os.getpid()\n"
        "for i in range(20):\n"
        "  append_jsonl_locked(p, {'ts_ms': 1798801800000 + i, 'tool': 'frozen_chart', 'pid': pid, 'i': i, 'payload': 'y'*400, 'elapsed_ms': 10.0, 'output_bytes': 1024, 'is_error': False})"
    )
    procs = [subprocess.Popen([sys.executable, '-c', script]) for _ in range(4)]
    for pr in procs:
        assert pr.wait(timeout=30) == 0

    summary = c04_tool.summarize_tool_trace(trace_path)
    assert summary['trace_integrity'] == 'ok'
    assert summary['malformed_line_count'] == 0
    assert summary['malformed_line_numbers'] == []
    assert summary['total_calls'] == 200


def test_wp05_summarize_tool_trace_reports_malformed_lines_nondestructively_and_honest_telemetry(tmp_path):
    """Archived line-43 style corruption is reported non-destructively with interval-union & honest nullable telemetry."""
    trace_path = tmp_path / 'c04_tool_trace.jsonl'
    raw_content = (
        json.dumps({'ts_ms': 1000, 'tool': 'context', 'elapsed_ms': 200.0, 'output_bytes': 1200, 'is_error': False}) + '\n'
        + ': "ENJUSDT-4h-20270101"}}\n'
        + json.dumps({'ts_ms': 1100, 'tool': 'validate_draft', 'elapsed_ms': 200.0, 'output_bytes': 2400, 'is_error': False}) + '\n'
    )
    trace_path.write_text(raw_content, encoding='utf-8')

    summary = c04_tool.summarize_tool_trace(trace_path)
    assert summary['trace_integrity'] == 'degraded_malformed_lines'
    assert summary['malformed_line_count'] == 1
    assert summary['malformed_line_numbers'] == [2]
    assert summary['total_calls'] == 2
    assert summary['total_elapsed_ms'] == pytest.approx(400.0)
    # Overlapping [800, 1000] and [900, 1100] merge to [800, 1100] = 300ms
    assert summary['merged_elapsed_ms'] == pytest.approx(300.0)
    assert summary['phase_boundaries']['c04_first_validated_ms'] == 1100
    assert summary['llm_usage']['provider'] is None
    assert summary['llm_usage']['prompt_tokens'] is None
    assert summary['llm_usage']['estimated_usd'] is None
    assert summary['llm_usage']['usage_source'] == 'unavailable_from_openbot_host'
    # File was NOT mutated
    assert trace_path.read_text(encoding='utf-8') == raw_content


def test_wp05_context_default_compact_manifest_and_full_opt_in():
    """Default context returns compact manifest (<5 KB); full=True, compact=False, and fields=[...] still work."""
    ws = object.__new__(C04Workspace)
    ws.context = {
        'run_id': 'research-20270101T110859Z-f51add32',
        'cutoff_ms': 1798801734958,
        'source_cutoff_ms': 1798801734958,
        'handover_sha256': 'a' * 64,
        'candidates': [{'opportunity_id': f'opp-{i}', 'summary': 'z' * 2000} for i in range(25)],
        'reports': {'c03_report.md': {'available': True, 'sha256': 'b' * 64}},
        'evidence_status': {f'h{i}': {'eligible': True} for i in range(50)},
    }

    default_out = ws.dispatch('context', {})
    assert default_out['compact'] is True
    assert len(json.dumps(default_out).encode('utf-8')) < 5000
    assert len(default_out['candidate_ids']) == 25
    assert default_out['evidence_handle_count'] == 50

    full_out = ws.dispatch('context', {'full': True})
    assert len(json.dumps(full_out).encode('utf-8')) > 40000
    assert 'candidates' in full_out

    full_out_legacy = ws.dispatch('context', {'compact': False})
    assert 'candidates' in full_out_legacy

    proj = ws.dispatch('context', {'fields': ['run_id', 'cutoff_ms']})
    assert proj == {'run_id': 'research-20270101T110859Z-f51add32', 'cutoff_ms': 1798801734958}


def test_wp05_batch_missing_tool_key_returns_actionable_error(tmp_path):
    """Batch item omitting 'tool' key returns explicit missing-key error with canonical example."""
    cfg_path = tmp_path / 'c04_cfg.json'
    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    cfg_path.write_text(json.dumps({
        'case_root': str(tmp_path),
        'output_dir': str(out_dir),
    }), encoding='utf-8')
    res = subprocess.run(
        [sys.executable, str(RUNTIME / 'c04_tool.py'), '--config', str(cfg_path), 'batch',
         '--args-json', json.dumps({'calls': [{'args': {'compact': True}}]})],
        capture_output=True, text=True, timeout=20,
    )
    assert res.returncode == 0
    payload = json.loads(res.stdout)
    err = payload['results'][0]['error']
    assert 'missing required "tool" key' in err
    assert '{"calls":[{"tool":' in err
