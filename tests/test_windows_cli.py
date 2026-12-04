"""Windows command boundary tests run against the platform's real process APIs."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
import nmem_shared  # noqa: E402


@pytest.mark.skipif(os.name != "nt", reason="requires Windows CreateProcess and cmd.exe")
def test_real_spaced_batch_forwards_unicode_arguments(tmp_path):
    wrapper = tmp_path / "Nowledge Mem CLI" / "nmem.cmd"
    wrapper.parent.mkdir()
    wrapper.write_text('@echo off\r\n"%NMEM_TEST_INTERPRETER%" "%~dp0probe.py" %*\r\n', encoding="ascii")
    (wrapper.parent / "probe.py").write_text(
        'import json, sys\nsys.stdout.buffer.write(json.dumps(sys.argv[1:], ensure_ascii=False).encode("utf-8"))',
        encoding="utf-8",
    )
    args = ["t", "show", "中文 session"]
    with patch.object(nmem_shared, "_nmem_command", return_value=str(wrapper)):
        result = nmem_shared.run_nmem_command(args, env={"NMEM_TEST_INTERPRETER": sys.executable})
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == args


@pytest.mark.skipif(os.name != "nt", reason="requires Windows native argv")
def test_native_process_receives_full_long_unicode_transcript(tmp_path):
    probe = tmp_path / "check.py"
    probe.write_text("import sys\nsys.stdout.buffer.write(sys.argv[-1].encode('utf-8'))", encoding="utf-8")
    messages = [{"role": "user", "content": '中文 "quoted" & ! % ' * 850}]
    args = nmem_shared.build_cli_thread_append_args("conversation", messages)
    assert len(args[-1]) > 8191
    with patch.object(nmem_shared, "_nmem_command", return_value=sys.executable):
        result = nmem_shared.run_nmem_command([str(probe), *args])
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == messages


def test_batch_rejects_shell_substitution_and_oversized_arguments():
    for arg in ["%USERNAME%", "one & two", "multi\nline", "x" * 8200]:
        with pytest.raises(ValueError):
            nmem_shared._build_nmem_command(r"C:\Nowledge Mem CLI\nmem.cmd", "t", "show", arg)


@pytest.mark.skipif(os.name != "nt", reason="Windows packaged CLI layout")
def test_managed_native_cli_precedes_batch_and_rejects_oversized_native_argv(tmp_path, monkeypatch):
    binary = tmp_path / "Nowledge Mem" / "_up_" / "rust-backend" / "nmem.exe"
    binary.parent.mkdir(parents=True)
    binary.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(nmem_shared.shutil, "which", lambda name: None if name == "nmem.exe" else "nmem.cmd")
    assert nmem_shared._nmem_command() == str(binary)
    with pytest.raises(ValueError, match="native command limit"):
        nmem_shared._build_nmem_command(str(binary), "x" * 32768)


@pytest.mark.skipif(os.name != "nt", reason="requires a native Windows executable")
def test_offline_capture_round_trips_and_replay_does_not_write_twice(tmp_path, monkeypatch):
    """Run a synthetic stateful CLI over actual Windows pipes and CreateProcess."""
    import venv

    app = tmp_path / "Nowledge Mem CLI"
    venv.EnvBuilder(with_pip=False).create(app)
    interpreter = str(app / "Scripts" / "python.exe")
    fixture = app / "fixture_cli.py"
    fixture.write_text(
        """import json, sys
from pathlib import Path
store = Path(__file__).with_name('store.json')
args = sys.argv[1:]
if args[:3] == ['--json', 't', 'show']:
    if not store.exists():
        print('Thread not found', file=sys.stderr)
        sys.exit(1)
    saved = json.loads(store.read_text(encoding='utf-8'))
    assert args[3] == saved['thread_id'] and args[args.index('--space')+1] == saved['space_id']
    print(json.dumps(saved))
elif args[:2] == ['t', 'create']:
    with store.open('x', encoding='utf-8') as file:
        json.dump({'thread_id': args[args.index('--id')+1], 'space_id': args[args.index('--space')+1],
                   'messages': json.loads(args[args.index('-m')+1])}, file)
else:
    raise RuntimeError('unexpected command')
with store.with_suffix('.calls').open('a') as file:
    print('create' if args[:2] == ['t', 'create'] else 'show', file=file)
""",
        encoding="utf-8",
    )
    # This executable interprets the fixture script, which implements the CLI
    # contract. Keep command construction, argument-length checks and I/O real.
    build = nmem_shared._build_nmem_command
    monkeypatch.setattr(nmem_shared, "_build_nmem_command", lambda exe, *args: build(exe, str(fixture), *args))
    monkeypatch.setattr(nmem_shared, "_nmem_command", lambda: interpreter)
    monkeypatch.setattr(nmem_shared, "http_request", lambda *args, **kwargs: None)
    monkeypatch.setattr(nmem_shared, "is_backend_unreachable", lambda: False)
    messages = [{"role": "user", "content": '中文 "quoted" & ! % ' * 850}]
    for _ in range(2):
        assert nmem_shared.sync_thread_capture("fixture-id", "fixture title", messages, "fixture-space")[0]
    store = fixture.with_name("store.json")
    assert json.loads(store.read_text(encoding="utf-8")) == {
        "thread_id": "fixture-id",
        "space_id": "fixture-space",
        "messages": messages,
    }
    assert store.with_suffix(".calls").read_text().splitlines() == ["create", "show", "show"]


@pytest.mark.skipif(os.name != "nt", reason="requires Windows CreateProcess")
def test_session_start_retry_runs_hidden_with_real_windows_process(tmp_path, monkeypatch):
    import importlib.util
    import subprocess

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("windows_session_start", root / "hooks" / "session-start.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("NMEM_IGNORE_HOST_CONFIG", "1")
    monkeypatch.setattr(nmem_shared, "read_hook_input", lambda: {"conversationId": "fixture"})
    monkeypatch.setattr(nmem_shared, "activate_hook_workspace", lambda payload: None)
    monkeypatch.setattr(nmem_shared, "sync_host_skills_async", lambda: None)
    monkeypatch.setattr(nmem_shared, "sync_mcp_config_file", lambda **kwargs: None)
    monkeypatch.setattr(module, "read_startup_context", lambda workspace: None)
    replies = []
    monkeypatch.setattr(nmem_shared, "emit", replies.append)
    monkeypatch.setattr(sys, "argv", [str(root / "hooks" / "session-start.py")])
    native_popen = subprocess.Popen
    children = []

    def spawn(*args, **kwargs):
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
        child = native_popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", spawn)
    try:
        module.main()
        assert len(children) == 1
        assert children[0].wait(timeout=15) == 0
        assert replies == [{}]
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows PowerShell")
def test_machine_guid_fallback_runs_real_powershell_hidden():
    import subprocess

    native_check_output = subprocess.check_output
    native_popen = subprocess.Popen
    failures = []
    launches = []

    def launch_native(*args, **kwargs):
        process = native_popen(*args, **kwargs)
        launches.append((process.pid > 0, kwargs.get("creationflags", 0)))
        return process

    def observe_fallback(*args, **kwargs):
        try:
            result = native_check_output(*args, **kwargs)
        except Exception as error:
            # Exception prose/output may contain host data; retain only type/status.
            failures.append((type(error).__name__, getattr(error, "returncode", None)))
            raise
        if not result.strip():
            failures.append(("empty_output", None))
        return result

    with (
        patch.dict(sys.modules, {"winreg": None}),
        patch("subprocess.check_output", side_effect=observe_fallback) as call,
        patch("subprocess.Popen", side_effect=launch_native),
    ):
        # A bounded native timeout is permitted by the caller's identity fallback.
        # Command failures and empty successful output still fail this native guard.
        assert nmem_shared._get_windows_machine_guid() or failures == [("TimeoutExpired", None)], failures
    assert len(launches) == 1 and launches[0][0]
    assert launches[0][1] & subprocess.CREATE_NO_WINDOW
    call.assert_called_once()
    assert call.call_args.kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW


def test_hook_diagnostic_episode_survives_separate_processes(tmp_path):
    import subprocess

    root = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    declaration = workspace / ".nmemspace"
    declaration.write_text("", encoding="utf-8")
    artifact = tmp_path / "session"
    artifact.mkdir()
    payload = {"conversationId": "fixture", "workspacePaths": [str(workspace)], "artifactDirectoryPath": str(artifact)}
    environment = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "NMEM_IGNORE_HOST_CONFIG": "1",
        "NMEM_API_URL": "http://127.0.0.1:9",
        "NMEM_API_KEY": "",
        "NMEM_SPACE": "",
        "NMEM_SPACE_ID": "",
    }

    def invoke():
        result = subprocess.run(
            [sys.executable, str(root / "hooks" / "nmem_entrypoint.py"), "post-invocation"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            cwd=root,
            env=environment,
            timeout=15,
            **nmem_shared._windows_no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    first = invoke()
    assert "configuration error" in first["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert invoke() == {}
    lock = artifact / ".nmem" / "space_diagnostics.lock"
    with nmem_shared.FileLock(lock):
        declaration.unlink()
        assert invoke() == {}
    declaration.write_text("", encoding="utf-8")
    assert invoke() == first


def test_native_file_lock_excludes_other_process_and_recovers_after_owner_death(tmp_path):
    import queue
    import subprocess
    import threading

    lock_path = tmp_path / "fixture.lock"
    lock_path.write_text("999999", encoding="utf-8")
    script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from nmem_shared import FileLock
with FileLock(Path(sys.argv[2])):
    print("locked", flush=True)
    sys.stdin.buffer.read(1)
"""
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[1] / "hooks"), str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
        **nmem_shared._windows_no_window_kwargs(),
    )
    ready = queue.Queue()
    reader = threading.Thread(target=lambda: ready.put(child.stdout.readline()), daemon=True)
    reader.start()
    try:
        assert ready.get(timeout=15) == "locked\n"
        with pytest.raises(TimeoutError), nmem_shared.FileLock(lock_path, blocking=False):
            pytest.fail("a second process entered")
        identity = lock_path.stat().st_ino
        child.kill()
        child.wait(timeout=5)
        with nmem_shared.FileLock(lock_path, blocking=False) as recovered:
            assert recovered.acquired
            assert lock_path.stat().st_ino == identity
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        reader.join(timeout=5)
        child.stdin.close()
        child.stdout.close()
        child.stderr.close()
