from __future__ import annotations

import builtins
import hashlib
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hordebash.fleet.continuity import (
    HistoryMark,
    check_prefix,
    claude_carry,
    claude_env,
    claude_project_dir,
    claude_resume_argv,
    claude_transcript,
    codex_carry,
    codex_env,
    codex_resume_argv,
    codex_rollout,
    mark,
)
from hordebash.fleet.errors import CONTINUITY_ERROR, FleetError

THREAD_ID = "019b1111-2222-7333-8444-555566667777"
SESSION_ID = "7a1c9b2e-4d5f-4e6a-8b7c-9d0e1f2a3b4c"
CWD = "/home/user/projects/demo/work"
CODEX_REL = Path("sessions/2026/12/21") / f"rollout-2026-12-21T13-56-08-{THREAD_ID}.jsonl"
CLAUDE_DIR = "-home-user-projects-demo-work"
CLAUDE_REL = Path("projects") / CLAUDE_DIR / f"{SESSION_ID}.jsonl"


def snapshot(root: Path) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            out[str(path.relative_to(root))] = path.read_bytes()
    return out


def write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


class _OpenSpy:
    """Record every filesystem path opened through builtins/io/os open."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self._real_builtin = builtins.open
        self._real_io = io.open
        self._real_os = os.open

    def _record(self, file) -> None:
        if isinstance(file, (str, bytes, os.PathLike)):
            self.paths.append(os.path.abspath(os.fspath(file)))

    def open(self, file, *args, **kwargs):
        self._record(file)
        return self._real_builtin(file, *args, **kwargs)

    def io_open(self, file, *args, **kwargs):
        self._record(file)
        return self._real_io(file, *args, **kwargs)

    def os_open(self, path, *args, **kwargs):
        self._record(path)
        return self._real_os(path, *args, **kwargs)

    def __enter__(self):
        self._patches = [
            mock.patch.object(builtins, "open", self.open),
            mock.patch.object(io, "open", self.io_open),
            mock.patch.object(os, "open", self.os_open),
        ]
        for patch in self._patches:
            patch.start()
        return self

    def __exit__(self, *exc_info):
        for patch in reversed(self._patches):
            patch.stop()
        return False


class MarkAndPrefixTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name).resolve()
        self.path = self.home / "history.jsonl"
        self.data = b'{"type":"a"}\n{"type":"b"}\n'
        write(self.path, self.data)

    def test_mark_records_relative_path_size_hash_and_lines(self) -> None:
        result = mark(self.path, self.home)
        self.assertIsInstance(result, HistoryMark)
        self.assertEqual(result.path_rel, "history.jsonl")
        self.assertEqual(result.size, len(self.data))
        self.assertEqual(result.sha256, hashlib.sha256(self.data).hexdigest())
        self.assertEqual(result.lines, 2)
        self.assertEqual(result, HistoryMark("history.jsonl", len(self.data),
                                             hashlib.sha256(self.data).hexdigest(), 2))

    def test_mark_is_frozen(self) -> None:
        result = mark(self.path, self.home)
        with self.assertRaises(Exception):
            result.size = 0

    def test_mark_missing_file_raises(self) -> None:
        with self.assertRaises(FleetError) as caught:
            mark(self.home / "absent.jsonl", self.home)
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)
        self.assertEqual(caught.exception.details, {"reason": "missing"})

    def test_check_prefix_accepts_equal_file(self) -> None:
        self.assertIsNone(check_prefix(mark(self.path, self.home), self.path))

    def test_check_prefix_accepts_longer_file(self) -> None:
        recorded = mark(self.path, self.home)
        with open(self.path, "ab") as handle:
            handle.write(b'{"type":"c"}\n')
        self.assertIsNone(check_prefix(recorded, self.path))

    def test_check_prefix_rejects_shorter_file(self) -> None:
        longer = self.data + b'{"type":"c"}\n'
        write(self.path, longer)
        recorded = mark(self.path, self.home)
        write(self.path, self.data)
        with self.assertRaises(FleetError) as caught:
            check_prefix(recorded, self.path)
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)
        self.assertEqual(caught.exception.details, {"reason": "shorter"})

    def test_check_prefix_rejects_diverged_bytes(self) -> None:
        recorded = mark(self.path, self.home)
        write(self.path, self.data.replace(b'"b"', b'"X"') + b'{"type":"c"}\n')
        with self.assertRaises(FleetError) as caught:
            check_prefix(recorded, self.path)
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)
        self.assertEqual(caught.exception.details, {"reason": "diverged"})

    def test_check_prefix_rejects_diverged_after_lengthening(self) -> None:
        recorded = mark(self.path, self.home)
        write(self.path, b"X" + self.data)
        with self.assertRaises(FleetError) as caught:
            check_prefix(recorded, self.path)
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)
        self.assertEqual(caught.exception.details, {"reason": "diverged"})

    def test_check_prefix_rejects_missing_file(self) -> None:
        recorded = mark(self.path, self.home)
        self.path.unlink()
        with self.assertRaises(FleetError) as caught:
            check_prefix(recorded, self.path)
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)
        self.assertEqual(caught.exception.details, {"reason": "missing"})


class CodexCarryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.src = self.root / "src-home"
        self.dst = self.root / "dst-home"
        self.src.mkdir()
        self.dst.mkdir()
        self.early = b'{"type":"session_meta"}\n{"type":"event","n":1}\n'
        self.later = b'{"type":"event","n":2}\n'
        self.full = self.early + self.later
        write(self.src / CODEX_REL, self.early)

    def _carry(self) -> HistoryMark:
        return codex_carry(self.src, self.dst, THREAD_ID)

    def test_rollout_finds_single_matching_file(self) -> None:
        self.assertEqual(codex_rollout(self.src, THREAD_ID), self.src / CODEX_REL)

    def test_carry_into_empty_home_copies_only_the_rollout(self) -> None:
        result = self._carry()
        self.assertEqual(result.path_rel, str(CODEX_REL))
        self.assertEqual(result.size, len(self.early))
        self.assertEqual(result.sha256, hashlib.sha256(self.early).hexdigest())
        self.assertEqual(result.lines, 2)
        destination = self.dst / CODEX_REL
        self.assertEqual(destination.read_bytes(), self.early)
        self.assertEqual(snapshot(self.dst), {str(CODEX_REL): self.early})
        self.assertEqual(result, mark(destination, self.dst))
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        for relative in ("sessions", "sessions/2026", "sessions/2026/12", "sessions/2026/12/21"):
            self.assertEqual(
                stat.S_IMODE((self.dst / relative).stat().st_mode), 0o700, relative
            )
        leftovers = [p.name for p in destination.parent.iterdir() if p.name.startswith(".")]
        self.assertEqual(leftovers, [])
        self.assertEqual(snapshot(self.src), {str(CODEX_REL): self.early})

    def test_carry_extends_an_older_destination_prefix(self) -> None:
        write(self.dst / CODEX_REL, self.early)
        write(self.src / CODEX_REL, self.full)
        result = self._carry()
        destination = self.dst / CODEX_REL
        self.assertEqual(destination.read_bytes(), self.full)
        self.assertEqual(result.size, len(self.full))
        self.assertEqual(result.sha256, hashlib.sha256(self.full).hexdigest())
        self.assertEqual(result.lines, 3)
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)

    def test_carry_keeps_a_longer_destination_when_source_is_its_prefix(self) -> None:
        write(self.src / CODEX_REL, self.early)
        write(self.dst / CODEX_REL, self.full)
        before = (self.dst / CODEX_REL).stat().st_mtime_ns
        result = self._carry()
        destination = self.dst / CODEX_REL
        self.assertEqual(destination.read_bytes(), self.full)
        self.assertEqual(result, mark(destination, self.dst))
        self.assertEqual(destination.stat().st_mtime_ns, before)
        self.assertEqual(snapshot(self.dst), {str(CODEX_REL): self.full})

    def test_carry_keeps_an_equal_destination(self) -> None:
        write(self.dst / CODEX_REL, self.early)
        before = (self.dst / CODEX_REL).stat().st_mtime_ns
        result = self._carry()
        self.assertEqual((self.dst / CODEX_REL).read_bytes(), self.early)
        self.assertEqual(result.size, len(self.early))
        self.assertEqual((self.dst / CODEX_REL).stat().st_mtime_ns, before)

    def test_carry_refuses_diverged_histories_and_touches_neither(self) -> None:
        write(self.src / CODEX_REL, self.early)
        write(self.dst / CODEX_REL, self.early.replace(b'"n":1', b'"n":9'))
        src_before = {str(CODEX_REL): (self.src / CODEX_REL).read_bytes()}
        dst_before = snapshot(self.dst)
        with self.assertRaises(FleetError) as caught:
            self._carry()
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)
        self.assertEqual(caught.exception.details, {"reason": "diverged"})
        self.assertEqual(snapshot(self.src), src_before)
        self.assertEqual(snapshot(self.dst), dst_before)
        temp = [p.name for p in (self.dst / CODEX_REL).parent.iterdir() if p.name.startswith(".")]
        self.assertEqual(temp, [])

    def test_carry_missing_source_raises(self) -> None:
        (self.src / CODEX_REL).unlink()
        with self.assertRaises(FleetError) as caught:
            self._carry()
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)
        self.assertEqual(caught.exception.details, {"reason": "missing"})
        self.assertEqual(snapshot(self.dst), {})

    def test_rollout_missing_raises(self) -> None:
        (self.src / CODEX_REL).unlink()
        with self.assertRaises(FleetError) as caught:
            codex_rollout(self.src, THREAD_ID)
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)

    def test_rollout_several_matches_raise(self) -> None:
        other = self.src / "sessions/2026/12/22" / f"rollout-2026-12-22T01-02-03-{THREAD_ID}.jsonl"
        write(other, self.later)
        with self.assertRaises(FleetError) as caught:
            codex_rollout(self.src, THREAD_ID)
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)
        with self.assertRaises(FleetError) as caught:
            self._carry()
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)
        self.assertEqual(snapshot(self.dst), {})

    def test_rollout_requires_exact_thread_id_suffix(self) -> None:
        write(self.src / "sessions/2026/12/21" / f"rollout-2026-12-21T13-56-08-{THREAD_ID}0.jsonl",
              self.later)
        self.assertEqual(codex_rollout(self.src, THREAD_ID), self.src / CODEX_REL)


class ClaudeCarryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.src = self.root / "src-config"
        self.dst = self.root / "dst-config"
        self.src.mkdir()
        self.dst.mkdir()
        self.early = b'{"type":"user"}\n{"type":"assistant","n":1}\n'
        self.later = b'{"type":"assistant","n":2}\n'
        self.full = self.early + self.later
        write(self.src / CLAUDE_REL, self.early)

    def _carry(self) -> HistoryMark:
        return claude_carry(self.src, self.dst, CWD, SESSION_ID)

    def test_transcript_path(self) -> None:
        self.assertEqual(
            claude_transcript(self.src, CWD, SESSION_ID),
            self.src / "projects" / CLAUDE_DIR / f"{SESSION_ID}.jsonl",
        )
        self.assertEqual(claude_transcript(self.src, CWD, SESSION_ID), self.src / CLAUDE_REL)

    def test_carry_into_empty_home_copies_only_the_transcript(self) -> None:
        result = self._carry()
        self.assertEqual(result.path_rel, str(CLAUDE_REL))
        self.assertEqual(result.size, len(self.early))
        self.assertEqual(result.sha256, hashlib.sha256(self.early).hexdigest())
        self.assertEqual(result.lines, 2)
        destination = self.dst / CLAUDE_REL
        self.assertEqual(destination.read_bytes(), self.early)
        self.assertEqual(snapshot(self.dst), {str(CLAUDE_REL): self.early})
        self.assertEqual(result, mark(destination, self.dst))
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        for relative in ("projects", f"projects/{CLAUDE_DIR}"):
            self.assertEqual(
                stat.S_IMODE((self.dst / relative).stat().st_mode), 0o700, relative
            )
        leftovers = [p.name for p in destination.parent.iterdir() if p.name.startswith(".")]
        self.assertEqual(leftovers, [])
        self.assertEqual(snapshot(self.src), {str(CLAUDE_REL): self.early})

    def test_carry_extends_an_older_destination_prefix(self) -> None:
        write(self.dst / CLAUDE_REL, self.early)
        write(self.src / CLAUDE_REL, self.full)
        result = self._carry()
        destination = self.dst / CLAUDE_REL
        self.assertEqual(destination.read_bytes(), self.full)
        self.assertEqual(result.size, len(self.full))
        self.assertEqual(result.sha256, hashlib.sha256(self.full).hexdigest())
        self.assertEqual(result.lines, 3)
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)

    def test_carry_keeps_a_longer_destination_when_source_is_its_prefix(self) -> None:
        write(self.src / CLAUDE_REL, self.early)
        write(self.dst / CLAUDE_REL, self.full)
        before = (self.dst / CLAUDE_REL).stat().st_mtime_ns
        result = self._carry()
        destination = self.dst / CLAUDE_REL
        self.assertEqual(destination.read_bytes(), self.full)
        self.assertEqual(result, mark(destination, self.dst))
        self.assertEqual(destination.stat().st_mtime_ns, before)
        self.assertEqual(snapshot(self.dst), {str(CLAUDE_REL): self.full})

    def test_carry_refuses_diverged_histories_and_touches_neither(self) -> None:
        write(self.dst / CLAUDE_REL, self.early.replace(b'"n":1', b'"n":9'))
        src_before = snapshot(self.src)
        dst_before = snapshot(self.dst)
        with self.assertRaises(FleetError) as caught:
            self._carry()
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)
        self.assertEqual(caught.exception.details, {"reason": "diverged"})
        self.assertEqual(snapshot(self.src), src_before)
        self.assertEqual(snapshot(self.dst), dst_before)

    def test_carry_missing_source_raises(self) -> None:
        (self.src / CLAUDE_REL).unlink()
        with self.assertRaises(FleetError) as caught:
            self._carry()
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)
        self.assertEqual(caught.exception.details, {"reason": "missing"})
        self.assertEqual(snapshot(self.dst), {})


class LayoutTests(unittest.TestCase):
    def test_claude_project_dir_report_example(self) -> None:
        self.assertEqual(
            claude_project_dir("/home/user/projects/demo/work"),
            "-home-user-projects-demo-work",
        )

    def test_claude_project_dir_replaces_every_character_outside_allowed_set(self) -> None:
        self.assertEqual(claude_project_dir("/home/user/a_b.c d/e/f"), "-home-user-a-b-c-d-e-f")
        self.assertEqual(claude_project_dir("/Tmp/ABC-123"), "-Tmp-ABC-123")

    def test_claude_project_dir_uses_absolute_path(self) -> None:
        self.assertEqual(claude_project_dir("a/b"), claude_project_dir(os.path.abspath("a/b")))

    def test_codex_rollout_ignores_files_outside_the_day_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            write(home / "sessions" / f"rollout-x-{THREAD_ID}.jsonl", b"shallow\n")
            write(home / "elsewhere" / "2026" / "12" / "21"
                  / f"rollout-x-{THREAD_ID}.jsonl", b"wrong root\n")
            with self.assertRaises(FleetError) as caught:
                codex_rollout(home, THREAD_ID)
            self.assertEqual(caught.exception.code, CONTINUITY_ERROR)


class ArgvAndEnvTests(unittest.TestCase):
    def test_codex_resume_argv_shape(self) -> None:
        self.assertEqual(
            codex_resume_argv("tid-1", "gpt-6.3-astra", "xhigh"),
            [
                "codex",
                "exec",
                "--sandbox",
                "danger-full-access",
                "-c",
                'approval_policy="never"',
                "-c",
                'model_reasoning_effort="xhigh"',
                "--model",
                "gpt-6.3-astra",
                "--skip-git-repo-check",
                "--json",
                "resume",
                "tid-1",
                "-",
            ],
        )

    def test_codex_resume_argv_without_stdin_prompt(self) -> None:
        argv = codex_resume_argv("tid-1", "gpt-6-luna", "low", prompt_from_stdin=False)
        self.assertEqual(argv[:2], ["codex", "exec"])
        self.assertEqual(argv[-2:], ["resume", "tid-1"])
        self.assertNotIn("-", argv)

    def test_codex_options_precede_resume(self) -> None:
        argv = codex_resume_argv("tid-1", "gpt-6-luna", "low")
        resume_at = argv.index("resume")
        for option in ("--sandbox", "-c", "--model", "--json", "--skip-git-repo-check"):
            self.assertLess(argv.index(option), resume_at, option)

    def test_claude_resume_argv_shape(self) -> None:
        self.assertEqual(
            claude_resume_argv("sid-1", "claude-sonnet-5-6", "xhigh", "continue"),
            [
                "claude",
                "-p",
                "--resume",
                "sid-1",
                "--allow-account-switch",
                "--model",
                "claude-sonnet-5-6",
                "--effort",
                "xhigh",
                "--output-format",
                "stream-json",
                "--verbose",
                "--permission-mode",
                "bypassPermissions",
                "continue",
            ],
        )

    def test_codex_env_sets_home_only_and_leaves_base_unchanged(self) -> None:
        base = {"PATH": "/usr/bin:/bin", "ANTHROPIC_API_KEY": "sk-test", "CODEX_HOME": "/old"}
        env = codex_env(base, "/tmp/codex-home")
        self.assertEqual(env, {
            "PATH": "/usr/bin:/bin",
            "ANTHROPIC_API_KEY": "sk-test",
            "CODEX_HOME": "/tmp/codex-home",
        })
        self.assertEqual(base["CODEX_HOME"], "/old")

    def test_claude_env_sets_config_dir_and_drops_api_key(self) -> None:
        base = {
            "PATH": "/usr/bin:/bin",
            "ANTHROPIC_API_KEY": "sk-test",
            "CLAUDE_CONFIG_DIR": "/old",
            "KEEP": "yes",
        }
        env = claude_env(base, "/tmp/claude-home")
        self.assertEqual(env, {
            "PATH": "/usr/bin:/bin",
            "CLAUDE_CONFIG_DIR": "/tmp/claude-home",
            "KEEP": "yes",
        })
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(base["ANTHROPIC_API_KEY"], "sk-test")
        self.assertEqual(base["CLAUDE_CONFIG_DIR"], "/old")


class IsolationTests(unittest.TestCase):
    """Carry touches only the single conversation file; no other home data is read."""

    def _seed_codex(self, home: Path) -> None:
        write(home / "auth.json", b'{"token":"SECRET-AUTH"}\n')
        write(home / ".credentials.json", b'{"refresh":"SECRET-CREDS"}\n')
        write(home / "config.toml", b'model = "x"\n')
        write(home / "state_5.sqlite", b"SQLite-SECRET")
        write(home / CODEX_REL, b'{"type":"session_meta"}\n')
        other_id = "11111111-2222-3333-4444-555555555555"
        write(home / "sessions/2026/12/21"
                  / f"rollout-2026-12-21T13-56-08-{other_id}.jsonl", b"other rollout\n")
        write(home / "sessions/2025/01/01"
                  / f"rollout-2025-01-01T00-00-00-{other_id}.jsonl", b"other rollout 2\n")

    def _seed_claude(self, home: Path) -> None:
        write(home / "auth.json", b'{"token":"SECRET-AUTH"}\n')
        write(home / ".credentials.json", b'{"refresh":"SECRET-CREDS"}\n')
        write(home / "config.toml", b'model = "x"\n')
        write(home / "state_5.sqlite", b"SQLite-SECRET")
        write(home / CLAUDE_REL, b'{"type":"user"}\n')
        write(home / "projects" / CLAUDE_DIR / "other-session.jsonl", b"other transcript\n")
        write(home / "projects" / "-other-project" / f"{SESSION_ID}.jsonl", b"other transcript 2\n")

    def test_codex_carry_reads_and_copies_only_the_rollout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = root / "src-home"
            dst = root / "dst-home"
            src.mkdir()
            dst.mkdir()
            self._seed_codex(src)
            with _OpenSpy() as spy:
                result = codex_carry(src, dst, THREAD_ID)
            opened = {os.path.abspath(p) for p in spy.paths}
            source = str((src / CODEX_REL).resolve())
            destination = str((dst / CODEX_REL).resolve())
            self.assertIn(source, opened)
            self.assertIn(destination, opened)
            forbidden = {
                self.src_name(src, "auth.json"),
                self.src_name(src, ".credentials.json"),
                self.src_name(src, "config.toml"),
                self.src_name(src, "state_5.sqlite"),
                self.src_name(src, "rollout-2026-12-21T13-56-08"
                              "-11111111-2222-3333-4444-555555555555.jsonl"),
                self.src_name(src, "rollout-2025-01-01T00-00-00"
                              "-11111111-2222-3333-4444-555555555555.jsonl"),
            }
            self.assertEqual(opened & forbidden, set())
            self.assertEqual(snapshot(dst), {str(CODEX_REL): b'{"type":"session_meta"}\n'})
            self.assertEqual(result.path_rel, str(CODEX_REL))
            self.assertEqual(snapshot(src)[str(CODEX_REL)], b'{"type":"session_meta"}\n')

    def test_claude_carry_reads_and_copies_only_the_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = root / "src-config"
            dst = root / "dst-config"
            src.mkdir()
            dst.mkdir()
            self._seed_claude(src)
            with _OpenSpy() as spy:
                result = claude_carry(src, dst, CWD, SESSION_ID)
            opened = {os.path.abspath(p) for p in spy.paths}
            source = str((src / CLAUDE_REL).resolve())
            destination = str((dst / CLAUDE_REL).resolve())
            self.assertIn(source, opened)
            self.assertIn(destination, opened)
            forbidden = {
                self.src_name(src, "auth.json"),
                self.src_name(src, ".credentials.json"),
                self.src_name(src, "config.toml"),
                self.src_name(src, "state_5.sqlite"),
                str((src / "projects" / CLAUDE_DIR / "other-session.jsonl").resolve()),
                str((src / "projects" / "-other-project" / f"{SESSION_ID}.jsonl").resolve()),
            }
            self.assertEqual(opened & forbidden, set())
            self.assertEqual(snapshot(dst), {str(CLAUDE_REL): b'{"type":"user"}\n'})
            self.assertEqual(result.path_rel, str(CLAUDE_REL))

    @staticmethod
    def src_name(root: Path, name: str) -> str:
        return str((root / name).resolve())


if __name__ == "__main__":
    unittest.main()
