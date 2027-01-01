"""Gate 1 WP06 closure test: public_network_authorized propagation without bypassing explicit denial."""
import sys
from pathlib import Path
from unittest.mock import patch

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c04_orchestrator
import research_session


def _run_prepare(settings, tmp_path):
    captured = {}

    def _fake_prepare(**kwargs):
        captured.update(kwargs)
        return {'c04_dir': str(tmp_path / 'c04'), 'clock_mode': 'live_advancing'}

    with patch.object(c04_orchestrator, 'prepare_c04_session', side_effect=_fake_prepare):
        research_session._maybe_auto_prepare_c04(
            {
                'runs_dir': str(tmp_path / 'runs'),
                'state_dir': str(tmp_path / 'state'),
                'auto_prepare_c04': True,
                **settings,
            },
            run_id='run-test-wp06',
        )
    return captured


def test_wp06_public_network_authorized_propagates_when_unset(tmp_path):
    cap = _run_prepare({'public_network_authorized': True}, tmp_path)
    assert cap['live_native_enabled'] is True


def test_wp06_explicit_denial_preserved(tmp_path):
    cap_false = _run_prepare({'public_network_authorized': False}, tmp_path)
    assert cap_false['live_native_enabled'] is False

    cap_override = _run_prepare({'public_network_authorized': True, 'c04_live_native_enabled': False}, tmp_path)
    assert cap_override['live_native_enabled'] is False
