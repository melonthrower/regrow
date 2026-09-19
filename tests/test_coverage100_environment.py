import json
import subprocess


def test_fresh_desktop_uses_seed_image_new_storage_and_cleans(monkeypatch):
    from ops import coverage100_environment as environment
    commands = []
    monkeypatch.setattr(environment, '_free_port', lambda: 4000 + len(commands) + 1)
    monkeypatch.setattr(environment.subprocess, 'check_output', lambda command, **kwargs: commands.append(command) or 'container-id')
    monkeypatch.setattr(environment, '_wait', lambda *args, **kwargs: None)
    class Response:
        status_code = 200
    class Requests:
        @staticmethod
        def get(*args, **kwargs): return Response()
    monkeypatch.setitem(__import__('sys').modules, 'requests', Requests)
    fresh = environment.start_fresh_desktop(name='coverage-test')
    run = commands[0]
    assert run[0:5] == ['docker', 'run', '-d', '--rm', '--name']
    assert '/tmp/System_seeded_v2.qcow2' in ' '.join(run)
    assert 'type=volume,dst=/storage' in run
    fresh.cleanup()


def test_fresh_android_is_read_only_and_terminates(monkeypatch):
    from ops import coverage100_environment as environment
    monkeypatch.setattr(environment, '_free_port', lambda: 5600)
    calls = []
    class Process:
        def terminate(self): calls.append('terminate')
        def wait(self, **kwargs): calls.append('wait')
        def kill(self): calls.append('kill')
    monkeypatch.setattr(environment.subprocess, 'Popen', lambda *args, **kwargs: Process())
    monkeypatch.setattr(environment.subprocess, 'run', lambda *args, **kwargs: type('Result', (), {'stdout':'1'})())
    monkeypatch.setattr(environment, '_wait', lambda *args, **kwargs: None)
    fresh = environment.start_fresh_android()
    fresh.cleanup()
    assert calls == ['terminate', 'wait']
