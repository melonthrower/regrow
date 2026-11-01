"""The native batch cannot spend its first call before startup image review."""
from contextlib import nullcontext
from pathlib import Path

from PIL import Image
import pytest

from regrow.paths import SOURCE_ROOT
from regrow.records.snapshots import load, read, write_json
from regrow.runtime import app_launcher, batch_runtime, run_source
from regrow.tools import batch_environment, debug_loop, startup_readiness


@pytest.mark.parametrize('platform', ['desktop', 'android'])
def test_first_session_waits_for_its_reviewed_frame(tmp_path, monkeypatch, platform):
    initial = tmp_path / 'initial.png'
    Image.new('RGB', (80, 60), 'black').save(initial)
    monkeypatch.setattr(app_launcher, 'configured_model', lambda: 'test-model')
    run = app_launcher.create_run(tmp_path / 'runs', 'sample.app', 'Sample', 'test-device', initial)
    manifest = read(run / 'run_manifest.json')
    manifest.update(platform=platform, desktop={'container': 'test-container'})
    write_json(run / 'run_manifest.json', manifest)
    config = tmp_path / 'run.json'
    write_json(config, {'run': str(run), 'source': str(SOURCE_ROOT),
                        'source_hash': 'fixture', 'total_call_limit': 2})
    monkeypatch.setattr(run_source, 'source_hash', lambda _: 'fixture')
    monkeypatch.setattr(debug_loop, 'device_lock', lambda _: nullcontext())
    monkeypatch.setattr(debug_loop, 'live_run', lambda _: None)
    monkeypatch.setattr(batch_environment, 'preflight', lambda *_: None)
    monkeypatch.setattr(batch_environment, 'prepare_new', lambda *_: pytest.fail('must not restart'))

    class Device:
        def screenshot(self, path, **kwargs):
            Image.new('RGB', (80, 60), 'white').save(path)
    monkeypatch.setattr(batch_environment, 'adapter', lambda _: Device())
    monkeypatch.setattr(batch_runtime.subprocess, 'Popen',
                        lambda *a, **k: pytest.fail('unreviewed startup reached native session'))
    first = tmp_path / 'launch-1'
    assert batch_runtime.execute(config, first) == 0
    assert read(first / 'state.json')['reason'] == 'startup_review'
    assert read(run / 'run_manifest.json')['actual_model_calls'] == 0
    assert not startup_readiness.confirmed(run)
    review = read(run / read(run / 'startup_review.json')['review'] / 'review.json')
    startup_readiness.confirm(run, 'The target screen is visible; auxiliary fixture only.')
    assert startup_readiness.confirmed(run)
    assert Path(load(run)[2]['pending_frame']) == run / review['frame']
    assert (run / 'screenshots/initial.png').read_bytes() == initial.read_bytes()

    class Child:
        pid = 123
        def __init__(self, argv, **kwargs):
            self.output = Path(argv[-2])
            assert startup_readiness.confirmed(run)
        def wait(self):
            manifest = read(run / 'run_manifest.json')
            manifest['actual_model_calls'] = 2
            write_json(run / 'run_manifest.json', manifest)
            write_json(self.output / 'session.json', {'status': 'budget_limit'})
            return 0
    monkeypatch.setattr(batch_runtime.subprocess, 'Popen', Child)
    assert batch_runtime.execute(config, tmp_path / 'launch-2') == 0
    assert read(tmp_path / 'launch-2/state.json')['reason'] == 'budget_limit'
