"""Tests for Hordebash fleet role brief templates and renderer."""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from hordebash.fleet import briefs
from hordebash.fleet.briefs import BRIEFS_DIR, BRIEF_VERSION, EVENTS, ROLES, render
from hordebash.fleet.errors import INVALID_ARGUMENT, FleetError

PATH_LIKE_RE = re.compile(r"(?:^|[\s(`'\"])(?:~?/|/|\./|\.\./|[A-Za-z]:\\|[\w.-]+/[\w.-]+)")
EMAIL_LIKE_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL_LIKE_RE = re.compile(r"https?://|file://")
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
LONG_HEX_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")

TEMPLATE_FILES = (
    "manager.md",
    "planner.md",
    "worker.md",
    "start_switch.md",
    "rotation.md",
)


class BriefsTests(unittest.TestCase):
    def test_brief_version_constant(self):
        self.assertIs(type(BRIEF_VERSION), int)
        self.assertGreaterEqual(BRIEF_VERSION, 1)
        rendered = render(
            "worker",
            can_start=False,
            run_display="R01",
            session_display="W01",
            parent_display="P01",
            model_label="DeepSeek",
            effort="max",
        )
        self.assertIn(f"v{BRIEF_VERSION}", rendered)

    def test_template_files_exist_and_under_400_words(self):
        present = sorted(p.name for p in BRIEFS_DIR.iterdir() if p.is_file())
        self.assertEqual(present, sorted(TEMPLATE_FILES))
        for filename in TEMPLATE_FILES:
            text = (BRIEFS_DIR / filename).read_text(encoding="utf-8")
            words = text.split()
            self.assertGreater(len(words), 15, filename)
            self.assertLess(len(words), 400, filename)
            self.assertIsNone(PATH_LIKE_RE.search(text), filename)
            self.assertIsNone(EMAIL_LIKE_RE.search(text), filename)
            self.assertIsNone(URL_LIKE_RE.search(text), filename)

    def test_each_role_renders_and_contains_shared_rules(self):
        for role, sid, parent, model, effort in (
            ("manager", "M01", None, "Opus 5.6", "xhigh"),
            ("planner", "P01", "M01", "Astra 6.3", "xhigh"),
            ("worker", "W01", "P01", "DeepSeek", "max"),
        ):
            text = render(
                role,
                can_start=False,
                run_display="R07",
                session_display=sid,
                parent_display=parent,
                model_label=model,
                effort=effort,
            )
            self.assertIn("Hordebash fleet", text)
            self.assertIn("hordebash_*", text)
            self.assertIn("no CLI, no skill", text)
            self.assertIn("identity comes from your connection", text)
            self.assertIn("hordebash_inbox_next", text)
            self.assertIn("hordebash_inbox_ack", text)
            self.assertIn("end your turn", text)
            self.assertIn("Never paste credentials, login links, or environment dumps", text)
            self.assertIn("Approval never means merge, push, or deploy", text)
            self.assertIn("Run: R07", text)
            self.assertIn(f"Session: {sid}", text)
            self.assertIn(f"Model: {model}", text)
            self.assertIn(f"Effort: {effort}", text)

    def test_manager_content(self):
        text = render(
            "manager",
            can_start=False,
            run_display="R01",
            session_display="M01",
            parent_display=None,
            model_label="Opus 5.6",
            effort="xhigh",
        )
        self.assertIn("Role: Manager", text)
        self.assertIn("Parent: none", text)
        for token in (
            "hordebash_open_run",
            "hordebash_set_start",
            "hordebash_release_plan",
            "hordebash_request_changes",
            "hordebash_model_question",
            "no Manager review step after building",
        ):
            self.assertIn(token, text)

    def test_planner_content_and_forbids_implementing(self):
        text = render(
            "planner",
            can_start=False,
            run_display="R01",
            session_display="P01",
            parent_display="M01",
            model_label="Astra 6.3",
            effort="xhigh",
        )
        self.assertIn("Role: Planner", text)
        self.assertIn("Parent: M01", text)
        self.assertIn("Research and design", text)
        self.assertIn("Do NOT implement product code", text)
        self.assertNotIn("Do NOT plan or design", text)
        for token in (
            "hordebash_publish_plan",
            "hordebash_assign",
            "hordebash_answer",
            "hordebash_request_changes",
            "hordebash_approve_result",
            "only the authoring planner can approve",
        ):
            self.assertIn(token, text)

    def test_worker_content_and_forbids_planning(self):
        text = render(
            "worker",
            can_start=False,
            run_display="R01",
            session_display="W01",
            parent_display="P01",
            model_label="DeepSeek",
            effort="max",
        )
        self.assertIn("Role: Worker", text)
        self.assertIn("Parent: P01", text)
        self.assertIn("Do NOT plan or design", text)
        self.assertIn("Never start building before an assignment exists", text)
        self.assertNotIn("Do NOT implement product code", text)
        for token in (
            "hordebash_ask",
            "hordebash_report",
            "exploration, implementation, and review only",
            "send nothing more",
        ):
            self.assertIn(token, text)

    def test_start_switch_present_only_when_can_start(self):
        markers = (
            "## Start Authority",
            "role default",
            "model_unavailable",
            "never pick another model yourself",
            "no right to invent tasks",
        )
        for role in ROLES:
            off_text = render(
                role,
                can_start=False,
                run_display="R01",
                session_display="M01" if role == "manager" else ("P01" if role == "planner" else "W01"),
                parent_display=None if role == "manager" else "M01",
                model_label="DeepSeek",
                effort="max",
            )
            on_text = render(
                role,
                can_start=True,
                run_display="R01",
                session_display="M01" if role == "manager" else ("P01" if role == "planner" else "W01"),
                parent_display=None if role == "manager" else "M01",
                model_label="DeepSeek",
                effort="max",
            )
            for marker in markers:
                self.assertNotIn(marker, off_text, f"{role} can_start=False leaked {marker!r}")
                self.assertIn(marker, on_text, f"{role} can_start=True missing {marker!r}")

    def test_rotation_text_only_for_rotation_event(self):
        markers = (
            "## Account Rotation",
            "continues on another account",
            "Nothing was lost",
            "Continue the pending step",
            "do not redo finished steps",
            "do not resend your report if it was accepted",
        )
        for event in EVENTS:
            text = render(
                "worker",
                can_start=False,
                run_display="R01",
                session_display="W01",
                parent_display="P01",
                model_label="DeepSeek",
                effort="max",
                event=event,
            )
            if event == "rotation":
                for marker in markers:
                    self.assertIn(marker, text)
            else:
                for marker in markers:
                    self.assertNotIn(marker, text, f"event={event!r} leaked {marker!r}")

        resume_text = render(
            "planner",
            can_start=False,
            run_display="R01",
            session_display="P01",
            parent_display="M01",
            model_label="Astra 6.3",
            effort="xhigh",
            event="resume",
        )
        compaction_text = render(
            "planner",
            can_start=False,
            run_display="R01",
            session_display="P01",
            parent_display="M01",
            model_label="Astra 6.3",
            effort="xhigh",
            event="compaction",
        )
        self.assertIn("## Session Resume", resume_text)
        self.assertIn("## Context Compaction", compaction_text)
        self.assertNotIn("## Context Compaction", resume_text)
        self.assertNotIn("## Session Resume", compaction_text)

    def test_determinism_length_and_no_leaks_across_matrix(self):
        for role in ROLES:
            for can_start in (False, True):
                for event in EVENTS:
                    kwargs = {
                        "can_start": can_start,
                        "run_display": "R07",
                        "session_display": "M01" if role == "manager" else ("P02" if role == "planner" else "W03"),
                        "parent_display": None if role == "manager" else "M01",
                        "model_label": "Astra 6.3" if role == "planner" else "DeepSeek",
                        "effort": "xhigh" if role == "planner" else "max",
                        "event": event,
                    }
                    first = render(role, **kwargs)
                    second = render(role, **kwargs)
                    self.assertEqual(first, second)
                    self.assertLess(len(first.split()), 400)
                    self.assertIsNone(PATH_LIKE_RE.search(first))
                    self.assertIsNone(EMAIL_LIKE_RE.search(first))
                    self.assertIsNone(URL_LIKE_RE.search(first))
                    self.assertIsNone(UUID_RE.search(first))
                    self.assertIsNone(LONG_HEX_RE.search(first))

    def test_rejects_unsafe_or_invalid_inputs(self):
        base = {
            "can_start": False,
            "run_display": "R01",
            "session_display": "W01",
            "parent_display": "P01",
            "model_label": "DeepSeek",
            "effort": "max",
            "event": None,
        }
        bad_cases = [
            ("unknown", base),
            ("worker", {**base, "can_start": 1}),
            ("worker", {**base, "event": "reboot"}),
            ("worker", {**base, "run_display": "/tmp/run"}),
            ("worker", {**base, "run_display": "550e8400-e29b-41d4-a716-446655440000"}),
            ("worker", {**base, "session_display": "alice@example.com"}),
            ("worker", {**base, "session_display": "0123456789abcdef0123456789abcdef"}),
            ("worker", {**base, "parent_display": "~/home"}),
            ("worker", {**base, "parent_display": "W01"}),
            ("worker", {**base, "model_label": "sk-secret1234567890"}),
            ("worker", {**base, "model_label": "user@example.com"}),
            ("worker", {**base, "model_label": "/usr/bin/model"}),
            ("worker", {**base, "model_label": "550e8400-e29b-41d4-a716-446655440000"}),
            ("worker", {**base, "effort": "turbo"}),
        ]
        for role, kwargs in bad_cases:
            with self.subTest(role=role, kwargs=kwargs):
                with self.assertRaises(FleetError) as caught:
                    render(role, **kwargs)
                self.assertEqual(caught.exception.code, INVALID_ARGUMENT)

    def test_no_forbidden_imports(self):
        tree = ast.parse(Path(briefs.__file__).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        for mod in imported:
            self.assertNotIn(mod, {"hordebash.store", "hordebash.cli"}, mod)


if __name__ == "__main__":
    unittest.main()
