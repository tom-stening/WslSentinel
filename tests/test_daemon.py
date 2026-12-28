from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest import mock

from wsl_system_guard import daemon
from wsl_system_guard.daemon import MemoryState, WSLSystemGuard


class GuardSmokeTests(unittest.TestCase):
    def test_runs_once_and_writes_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            scan_root = tmp_path / "repos"
            repo = scan_root / "demo"
            (repo / ".git").mkdir(parents=True)

            config_path = tmp_path / "config.json"
            state_dir = tmp_path / "state"

            config = {
                "scan_roots": [str(scan_root)],
                "exclude_dir_names": [".cache", ".venv", "node_modules"],
                "max_scan_depth": 4,
                "poll_interval_s": 1,
                "repo_refresh_interval_s": 1,
                "warn_available_mb": 0,
                "critical_available_mb": 0,
                "warn_swap_pct": 101.0,
                "critical_swap_pct": 101.0,
                "repo_action_timeout_s": 1,
                "event_cooldown_s": 1,
            }
            config_path.write_text(json.dumps(config), encoding="utf-8")

            guard = WSLSystemGuard(config_path=config_path, state_dir=state_dir, once=True)
            exit_code = guard.run()

            self.assertEqual(exit_code, 0)
            self.assertTrue((state_dir / "current_state.json").exists())

            payload = json.loads((state_dir / "current_state.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["repo_count"], 1)
            self.assertEqual(payload["level"], "normal")


class PressureTests(unittest.TestCase):
    """Drive the daemon one cycle at a time with made-up memory readings and clock."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.now = 10_000.0
        clock = mock.patch.object(daemon.time, "time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.repo = self.add_repo("demo")
        self.guard = self.new_guard()

    def add_repo(self, name: str) -> Path:
        repo = self.tmp / "repos" / name
        (repo / ".git").mkdir(parents=True)
        (repo / ".wsl-system-guard-action").write_text('echo "$1" >> calls\n', encoding="utf-8")
        return repo

    def new_guard(self, **overrides: object) -> WSLSystemGuard:
        config = {"scan_roots": [str(self.tmp / "repos")], "event_cooldown_s": 120, **overrides}
        config_path = self.tmp / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        return WSLSystemGuard(config_path, self.tmp / "state", once=True)

    def cycle(self, level: str, after_s: int = 15) -> None:
        self.now += after_s
        available = {"normal": 8000, "warning": 1500, "critical": 500}[level]
        mem = MemoryState(16000, available, 16000 - available, 0.0, 0, 0, 0.0)
        with mock.patch.object(self.guard, "_memory_state", return_value=mem):
            self.assertEqual(self.guard.run(), 0)

    def state(self, repo: Path | None = None) -> str:
        path = (repo or self.repo) / ".git" / daemon.REPO_STATE_NAME
        return json.loads(path.read_text(encoding="utf-8"))["level"]

    def calls(self, repo: Path | None = None) -> list[str]:
        path = (repo or self.repo) / "calls"
        return path.read_text(encoding="utf-8").split() if path.exists() else []

    def test_state_returns_to_normal_without_running_the_hook(self) -> None:
        self.cycle("critical")
        self.assertEqual(self.state(), "critical")
        self.cycle("normal")
        self.assertEqual(self.state(), "normal")
        self.assertEqual(self.calls(), ["critical"])

    def test_restart_clears_state_left_by_an_earlier_run(self) -> None:
        self.cycle("critical")
        self.guard = self.new_guard()
        self.cycle("normal")
        self.assertEqual(self.state(), "normal")

    def test_normal_repo_gets_no_state_file(self) -> None:
        self.cycle("normal")
        self.assertFalse((self.repo / ".git" / daemon.REPO_STATE_NAME).exists())

    def test_warning_turning_critical_skips_the_cooldown(self) -> None:
        self.cycle("warning")
        self.cycle("critical")
        self.assertEqual(self.state(), "critical")
        self.assertEqual(self.calls(), ["warning", "critical"])

    def test_flapping_respects_the_cooldown(self) -> None:
        for level in ("warning", "normal", "warning", "critical", "warning", "critical"):
            self.cycle(level)
            self.assertEqual(self.state(), level)
        self.assertEqual(self.calls(), ["warning", "critical"])
        self.cycle("critical", after_s=120)
        self.assertEqual(self.calls(), ["warning", "critical", "critical"])

    def test_unwritable_repo_does_not_stop_the_others(self) -> None:
        bad = self.add_repo("a-bad")
        (bad / ".git" / daemon.REPO_STATE_NAME).mkdir()
        errors = StringIO()
        with redirect_stderr(errors):
            self.cycle("critical")
            self.cycle("normal")
        self.assertEqual(self.state(), "normal")
        self.assertEqual(self.calls(), ["critical"])
        self.assertEqual(errors.getvalue().count("Could not write"), 1)

    def hook(self, text: str, mode: int = 0o755) -> str:
        """Run one critical cycle with this hook; return what the guard printed."""
        script = self.repo / ".wsl-system-guard-action"
        script.write_text(text, encoding="utf-8")
        script.chmod(mode)
        errors = StringIO()
        with redirect_stderr(errors):
            self.cycle("critical")
        return errors.getvalue()

    def test_executable_hook_uses_its_shebang(self) -> None:
        code = f'#!{sys.executable}\nimport sys\nopen("calls", "w").write("python " + sys.argv[1])\n'
        self.assertEqual(self.hook(code), "")
        self.assertEqual(self.calls(), ["python", "critical"])

    def test_non_executable_hook_runs_with_sh(self) -> None:
        self.assertEqual(self.hook('#!/no/such/shell\necho "$1" >> calls\n', mode=0o644), "")
        self.assertEqual(self.calls(), ["critical"])

    def test_failing_hook_is_reported(self) -> None:
        self.assertIn("exit code 3: no space", self.hook("#!/bin/sh\necho no space >&2\nexit 3\n"))
        self.guard = self.new_guard()
        self.assertIn("Could not run the hook", self.hook("#!/no/such/shell\n"))

    def test_timed_out_hook_takes_its_children_with_it(self) -> None:
        self.guard = self.new_guard(repo_action_timeout_s=1)
        errors = self.hook("#!/bin/sh\nsleep 60 &\necho $! > child\nwait\n")
        self.assertIn("stopped after 1 s", errors)
        child = Path("/proc", (self.repo / "child").read_text().strip(), "stat")
        deadline = time.monotonic() + 5
        while child.exists() and child.read_text().split()[2] != "Z":
            self.assertLess(time.monotonic(), deadline, "child still running")
            time.sleep(0.05)

    def test_hook_may_leave_a_background_process(self) -> None:
        start = time.monotonic()
        self.assertEqual(self.hook("#!/bin/sh\nsleep 5 &\n"), "")
        self.assertLess(time.monotonic() - start, 3)

    def test_events_log_rotates_at_the_limit(self) -> None:
        self.guard = self.new_guard(max_events_mb=0.0001)
        for _ in range(10):
            self.cycle("normal")
        logs = sorted(p.name for p in (self.tmp / "state").glob("events.jsonl*"))
        self.assertEqual(logs, ["events.jsonl", "events.jsonl.1"])
        for name in logs:
            self.assertLess((self.tmp / "state" / name).stat().st_size, 500)


class EntryPointTests(unittest.TestCase):
    def test_main_reads_the_command_line_by_itself(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "config.json").write_text('{"scan_roots": []}', encoding="utf-8")
            argv = ["wsl-system-guard", "--once", "--config", f"{tmp}/config.json"]
            with mock.patch("sys.argv", [*argv, "--state-dir", f"{tmp}/state"]):
                with mock.patch.object(daemon.signal, "signal"):
                    self.assertEqual(daemon.main(), 0)
            self.assertTrue(Path(tmp, "state", "current_state.json").exists())

    def test_sigterm_stops_the_daemon_without_waiting_for_the_next_poll(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "config.json").write_text('{"scan_roots": [], "poll_interval_s": 60}', encoding="utf-8")
            command = [sys.executable, "-m", "wsl_system_guard.daemon", "--config", f"{tmp}/config.json"]
            process = subprocess.Popen([*command, "--state-dir", f"{tmp}/state"])
            self.addCleanup(process.kill)
            state = Path(tmp, "state", "current_state.json")
            deadline = time.monotonic() + 20
            while not state.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(timeout=10), 0)


class InstallTests(unittest.TestCase):
    def test_install_twice_updates_the_code_and_restarts_the_service(self) -> None:
        script = Path(__file__).resolve().parent.parent / "scripts" / "install.sh"
        with tempfile.TemporaryDirectory() as tmp:
            home, bin_dir = Path(tmp, "home"), Path(tmp, "bin")
            home.mkdir()
            bin_dir.mkdir()
            fake = bin_dir / "systemctl"
            fake.write_text(f'#!/bin/sh\necho "$@" >> "{tmp}/systemctl.log"\n', encoding="utf-8")
            fake.chmod(0o755)
            env = {**os.environ, "HOME": str(home), "PATH": f"{bin_dir}:{os.environ['PATH']}"}
            env.pop("PYTHONPATH", None)

            subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True)
            app = home / ".local/share/wsl-system-guard/wsl_system_guard"
            (app / "daemon.py").write_text("raise SystemExit('old version')\n", encoding="utf-8")
            config = home / ".config/wsl-system-guard/config.json"
            config.write_text('{"scan_roots": [], "poll_interval_s": 7}', encoding="utf-8")
            subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True)

            guard = home / ".local/bin/wsl-system-guard"
            subprocess.run([str(guard), "--once"], env=env, check=True, cwd=tmp)
            self.assertTrue((home / ".local/state/wsl-system-guard/current_state.json").exists())
            self.assertIn('"poll_interval_s": 7', config.read_text(encoding="utf-8"))
            unit = (home / ".config/systemd/user/wsl-system-guard.service").read_text(encoding="utf-8")
            self.assertIn(f"ExecStart={guard} --config {config}", unit)
            calls = Path(tmp, "systemctl.log").read_text(encoding="utf-8").splitlines()
            self.assertEqual(calls.count("--user restart wsl-system-guard.service"), 2)


if __name__ == "__main__":
    unittest.main()
