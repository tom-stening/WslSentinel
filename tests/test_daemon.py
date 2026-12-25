from __future__ import annotations

import json
import tempfile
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


if __name__ == "__main__":
    unittest.main()
