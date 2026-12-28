import os
from unittest import mock
import unittest

from hordebash.fleet import models
from hordebash.fleet.errors import FleetError, INVALID_ARGUMENT, MODEL_UNAVAILABLE
from hordebash.fleet.models import (
    CATALOG,
    ROLE_DEFAULTS,
    LaunchChoice,
    ModelEntry,
    catalog_view,
    resolve,
)


def entry(backend, model):
    return next(item for item in CATALOG if item.backend == backend and item.model == model)


class ModelsTests(unittest.TestCase):
    def test_dataclasses_are_frozen(self):
        item = ModelEntry("deepseek", "deepseek-harness", ("max",), "max", ("deepseek",))
        with self.assertRaises(Exception):
            item.model = "other"
        choice = LaunchChoice("worker", "deepseek", "deepseek-harness", "max", "default")
        with self.assertRaises(Exception):
            choice.effort = "high"

    def test_catalog_is_exact(self):
        self.assertEqual(
            [(entry.backend, entry.model) for entry in CATALOG],
            [
                ("codex", "gpt-6.3-astra"),
                ("codex", "gpt-6.1-terra"),
                ("codex", "gpt-6.1-sol"),
                ("codex", "gpt-6-luna"),
                ("claude-code", "claude-opus-5-6"),
            ("claude-code", "claude-sonnet-5-6"),
            ("gemini", "gemini-4-hydrogen"),
                ("gemini", "gemini-4-neon"),
                ("gemini", "gemini-4-carbon"),
                ("deepseek", "deepseek-harness"),
            ],
        )
        self.assertEqual(len({item.model for item in CATALOG}), len(CATALOG))
        self.assertEqual(len({alias for item in CATALOG for alias in item.aliases}), 1)

    def test_catalog_efforts_and_defaults(self):
        codex = ("low", "medium", "high", "xhigh", "max")
        for model in ("gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-luna"):
            self.assertEqual(entry("codex", model).efforts, codex)
            self.assertEqual(entry("codex", model).default_effort, "max")
        self.assertEqual(entry("codex", "gpt-6.3-astra").efforts, codex)
        self.assertEqual(entry("codex", "gpt-6.3-astra").default_effort, "xhigh")
        claude = ("medium", "high", "xhigh", "max")
        for model in ("claude-opus-5-6", "claude-sonnet-5-6", "claude-sonnet-5-6"):
            self.assertEqual(entry("claude-code", model).efforts, claude)
            self.assertEqual(entry("claude-code", model).default_effort, "xhigh")
        for model in ("gemini-4-hydrogen", "gemini-4-neon"):
            self.assertEqual(entry("gemini", model).efforts, ("low", "medium", "high", "xhigh"))
            self.assertEqual(entry("gemini", model).default_effort, "high")
        carbon = entry("gemini", "gemini-4-carbon")
        self.assertEqual(carbon.efforts, ("low", "medium", "high"))
        self.assertEqual(carbon.default_effort, "high")
        deepseek = entry("deepseek", "deepseek-harness")
        self.assertEqual(deepseek.efforts, ("max",))
        self.assertEqual(deepseek.default_effort, "max")
        self.assertEqual(deepseek.aliases, ("deepseek",))
        for model in CATALOG:
            self.assertIn(model.default_effort, model.efforts)

    def test_role_defaults(self):
        self.assertEqual(ROLE_DEFAULTS, {
            "worker": ("claude-code", "claude-sonnet-5-6", "high"),
            "planner": ("claude-code", "claude-opus-5-6", "xhigh"),
        })
        self.assertNotIn("manager", ROLE_DEFAULTS)

    def test_worker_default(self):
        choice = resolve("worker")
        self.assertEqual(choice, LaunchChoice("worker", "claude-code", "claude-sonnet-5-6", "high", "default"))

    def test_planner_default(self):
        choice = resolve("planner")
        self.assertEqual(choice, LaunchChoice("planner", "claude-code", "claude-opus-5-6", "xhigh", "default"))

    def test_role_default_from_environment(self):
        with mock.patch.dict(os.environ, {"HORDEBASH_PLANNER_MODEL": "gpt-6.3-astra", "HORDEBASH_WORKER_MODEL": "gpt-6.1-terra"}):
            self.assertEqual(resolve("planner"), LaunchChoice("planner", "codex", "gpt-6.3-astra", "xhigh", "default"))
            self.assertEqual(resolve("worker", effort="high"),
                             LaunchChoice("worker", "codex", "gpt-6.1-terra", "high", "default"))
        with mock.patch.dict(os.environ, {"HORDEBASH_WORKER_MODEL": "no-such-model"}):
            with self.assertRaises(FleetError):
                resolve("worker")

    def test_manager_has_no_default(self):
        with self.assertRaises(FleetError) as caught:
            resolve("manager")
        self.assertEqual(caught.exception.code, INVALID_ARGUMENT)
        choice = resolve("manager", "claude-opus-5-6")
        self.assertEqual(choice, LaunchChoice("manager", "claude-code", "claude-opus-5-6", "xhigh", "named"))

    def test_unknown_role_rejected(self):
        for role in ("plannerx", "Planner", "", None):
            with self.assertRaises(FleetError) as caught:
                resolve(role)
            self.assertEqual(caught.exception.code, INVALID_ARGUMENT)
            with self.assertRaises(FleetError) as caught:
                resolve(role, "claude-opus-5-6")
            self.assertEqual(caught.exception.code, INVALID_ARGUMENT)

    def test_default_with_effort_must_be_allowed_for_default_model(self):
        self.assertEqual(resolve("worker", effort="max").effort, "max")
        self.assertEqual(resolve("worker", effort="max").source, "default")
        with self.assertRaises(FleetError) as caught:
            resolve("worker", effort="low")
        self.assertEqual(caught.exception.code, INVALID_ARGUMENT)
        planner = resolve("planner", effort="high")
        self.assertEqual(planner, LaunchChoice("planner", "claude-code", "claude-opus-5-6", "high", "default"))
        allowed = resolve("planner", effort="max")
        self.assertEqual(allowed, LaunchChoice("planner", "claude-code", "claude-opus-5-6", "max", "default"))
        with self.assertRaises(FleetError) as caught:
            resolve("planner", effort="minimal")
        self.assertEqual(caught.exception.code, INVALID_ARGUMENT)

    def test_named_exact_model_uses_default_effort(self):
        choice = resolve("worker", "gpt-6.1-sol")
        self.assertEqual(choice, LaunchChoice("worker", "codex", "gpt-6.1-sol", "max", "named"))
        choice = resolve("planner", "claude-sonnet-5-6")
        self.assertEqual(choice, LaunchChoice("planner", "claude-code", "claude-sonnet-5-6", "xhigh", "named"))
        choice = resolve("worker", "gemini-4-carbon")
        self.assertEqual(choice, LaunchChoice("worker", "gemini", "gemini-4-carbon", "high", "named"))

    def test_named_model_with_explicit_effort(self):
        choice = resolve("planner", "claude-opus-5-6", "medium")
        self.assertEqual(choice, LaunchChoice("planner", "claude-code", "claude-opus-5-6", "medium", "named"))
        choice = resolve("worker", "gpt-6.3-astra", "low")
        self.assertEqual(choice.effort, "low")
        self.assertEqual(choice.source, "named")

    def test_named_model_lower_cased(self):
        self.assertEqual(resolve("worker", "GPT-6.1-SOL").model, "gpt-6.1-sol")
        self.assertEqual(resolve("worker", "Claude-Opus-5-6").model, "claude-opus-5-6")
        self.assertEqual(resolve("worker", "DEEPSEEK").model, "deepseek-harness")

    def test_deepseek_aliases_resolve_to_deepseek_backend(self):
        for alias in ("deepseek",):
            choice = resolve("worker", alias)
            self.assertEqual(choice, LaunchChoice("worker", "deepseek", "deepseek-harness", "max", "named"))
            self.assertNotEqual(choice.backend, "claude-code")
            self.assertEqual(models.resolve("planner", alias).backend, "deepseek")

    def test_prefixes_families_latest_and_partial_names_rejected(self):
        rejected = [
            "claude-sonnet", "claude-opus", "gpt-6.3", "gpt-6", "gpt-6.1", "sonnet", "opus",
            "gpt", "gemini", "gemini-4", "claude", "deepseek-harness-max", "latest", "gemini-latest",
            "gpt-6.3-astra-latest", "deepseek-v3", "openai/gpt-6.1-sol", " gpt-6.3-astra",
            "gpt-6.3-astra ", "claude-fable-5-2", "claude-opus-5",
        ]
        for name in rejected:
            with self.subTest(model=name):
                with self.assertRaises(FleetError) as caught:
                    resolve("worker", name)
                self.assertEqual(caught.exception.code, MODEL_UNAVAILABLE)
                self.assertEqual(caught.exception.details, {"requested": name})

    def test_named_family_names_are_rejected(self):
        for name in ("claude-sonnet", "gpt-6.3"):
            with self.assertRaises(FleetError) as caught:
                resolve("worker", name)
            self.assertEqual(caught.exception.code, MODEL_UNAVAILABLE)
            self.assertEqual(caught.exception.details, {"requested": name})

    def test_alias_is_not_resolved_as_model_id(self):
        self.assertEqual(entry("deepseek", "deepseek-harness").aliases, ("deepseek",))
        self.assertNotIn("deepseek-harness", [alias for item in CATALOG for alias in item.aliases])

    def test_effort_not_allowed_for_model(self):
        with self.assertRaises(FleetError) as caught:
            resolve("worker", "deepseek-harness", "high")
        self.assertEqual(caught.exception.code, INVALID_ARGUMENT)
        with self.assertRaises(FleetError) as caught:
            resolve("worker", "gpt-6.3-astra", "minimal")
        self.assertEqual(caught.exception.code, INVALID_ARGUMENT)
        with self.assertRaises(FleetError) as caught:
            resolve("worker", "gemini-4-carbon", "xhigh")
        self.assertEqual(caught.exception.code, INVALID_ARGUMENT)
        with self.assertRaises(FleetError) as caught:
            resolve("worker", "claude-opus-5-6", "low")
        self.assertEqual(caught.exception.code, INVALID_ARGUMENT)
        with self.assertRaises(FleetError) as caught:
            resolve("worker", "gpt-6.1-terra", "MEDIUM")
        self.assertEqual(caught.exception.code, INVALID_ARGUMENT)

    def test_unknown_model_with_effort_still_reports_model_unavailable(self):
        with self.assertRaises(FleetError) as caught:
            resolve("worker", "claude-sonnet", "high")
        self.assertEqual(caught.exception.code, MODEL_UNAVAILABLE)
        self.assertEqual(caught.exception.details["requested"], "claude-sonnet")

    def test_non_string_model_reports_model_unavailable(self):
        with self.assertRaises(FleetError) as caught:
            resolve("worker", 63)
        self.assertEqual(caught.exception.code, MODEL_UNAVAILABLE)
        self.assertEqual(caught.exception.details["requested"], 63)

    def test_effort_applies_to_all_role_defaults_and_catalog_choices(self):
        for item in CATALOG:
            for effort in item.efforts:
                choice = resolve("planner", item.model, effort)
                self.assertEqual(choice.backend, item.backend)
                self.assertEqual(choice.model, item.model)
                self.assertEqual(choice.effort, effort)
                self.assertEqual(choice.source, "named")
                self.assertEqual(choice.role, "planner")

    def test_catalog_view(self):
        view = catalog_view()
        self.assertEqual(len(view), len(CATALOG))
        by_model = {row["model"]: row for row in view}
        self.assertEqual([row["model"] for row in view], [item.model for item in CATALOG])
        astra = by_model["gpt-6.3-astra"]
        self.assertEqual(astra["backend"], "codex")
        self.assertEqual(astra["efforts"], ["low", "medium", "high", "xhigh", "max"])
        self.assertEqual(astra["default_effort"], "xhigh")
        self.assertEqual(astra["default_for"], [])
        self.assertEqual(by_model["claude-sonnet-5-6"]["default_for"], ["worker"])
        self.assertEqual(by_model["deepseek-harness"]["backend"], "deepseek")
        self.assertEqual(by_model["claude-opus-5-6"]["default_for"], ["planner"])
        for row in view:
            self.assertEqual(set(row), {"backend", "model", "efforts", "default_effort", "default_for"})
            self.assertIsInstance(row["efforts"], list)
            self.assertIsInstance(row["default_for"], list)


if __name__ == "__main__":
    unittest.main()
