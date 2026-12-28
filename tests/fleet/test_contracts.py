"""Tests for hordebash.fleet.contracts."""

from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError
from pathlib import Path
import re
import unittest

from hordebash.fleet import contracts

EXPECTED_TOOL_ORDER = (
    "hordebash_whoami",
    "hordebash_open_run",
    "hordebash_runs",
    "hordebash_status",
    "hordebash_catalog",
    "hordebash_accounts",
    "hordebash_start_planner",
    "hordebash_start_worker",
    "hordebash_set_start",
    "hordebash_model_question",
    "hordebash_publish_plan",
    "hordebash_plan",
    "hordebash_release_plan",
    "hordebash_assign",
    "hordebash_assignment",
    "hordebash_artifact",
    "hordebash_thread",
    "hordebash_inbox_next",
    "hordebash_inbox_ack",
    "hordebash_wait",
    "hordebash_send",
    "hordebash_finish",
    "hordebash_ask",
    "hordebash_answer",
    "hordebash_report",
    "hordebash_request_changes",
    "hordebash_approve_result",
    "hordebash_session_control",
    "hordebash_run_control",
    "hordebash_receipt",
)

EXPECTED_ERROR_CODES = (
    "not_bound",
    "forbidden",
    "start_disabled",
    "model_unavailable",
    "waiting_for_usage",
    "release_required",
    "stale_release",
    "incomplete_result",
    "claim_expired",
    "idempotency_conflict",
    "continuity_error",
    "closed",
)

FORBIDDEN_PROPERTY_SUBSTRINGS = (
    "command",
    "env",
    "path",
    "url",
    "token",
    "secret",
    "password",
)

ALLOWED_CALLER_TOKENS = frozenset(
    {
        "M",
        "P",
        "W",
        "starter",
        "P_author",
        "W_self",
        "endpoint",
        "addressed",
        "provisional",
    }
)

EXPECTED_MUTATIONS = frozenset(
    {
        "hordebash_open_run",
        "hordebash_finish",
        "hordebash_start_planner",
        "hordebash_start_worker",
        "hordebash_set_start",
        "hordebash_model_question",
        "hordebash_publish_plan",
        "hordebash_release_plan",
        "hordebash_assign",
        "hordebash_inbox_next",
        "hordebash_inbox_ack",
        "hordebash_send",
        "hordebash_finish",
        "hordebash_ask",
        "hordebash_answer",
        "hordebash_report",
        "hordebash_request_changes",
        "hordebash_approve_result",
        "hordebash_session_control",
        "hordebash_run_control",
    }
)

SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _iter_property_names(schema: dict) -> list[str]:
    names: list[str] = []
    props = schema.get("properties")
    if isinstance(props, dict):
        for key, subschema in props.items():
            names.append(key)
            if isinstance(subschema, dict):
                names.extend(_iter_property_names(subschema))
    items = schema.get("items")
    if isinstance(items, dict):
        names.extend(_iter_property_names(items))
    additional = schema.get("additionalProperties")
    if isinstance(additional, dict):
        names.extend(_iter_property_names(additional))
    return names


def _validate_schema_node(node: dict, *, require_closed_object: bool = False) -> None:
    self_type = node.get("type")
    valid_types = {"object", "string", "integer", "number", "boolean", "array", "null"}
    assert self_type in valid_types, f"Invalid schema type: {self_type!r}"

    if require_closed_object:
        assert self_type == "object"
        assert node.get("additionalProperties") is False

    if self_type == "object":
        props = node.get("properties")
        if props is not None:
            assert isinstance(props, dict)
            for key, sub in props.items():
                assert isinstance(key, str) and key
                assert isinstance(sub, dict)
                _validate_schema_node(sub)
        required = node.get("required")
        if required is not None:
            assert isinstance(required, list)
            assert len(required) == len(set(required))
            if props is not None:
                for req in required:
                    assert req in props, f"Required field {req!r} missing from properties"
        additional = node.get("additionalProperties")
        if isinstance(additional, dict):
            _validate_schema_node(additional)

    if self_type == "array" and "items" in node:
        assert isinstance(node["items"], dict)
        _validate_schema_node(node["items"])


class ContractsTest(unittest.TestCase):
    def test_twenty_nine_unique_tools_in_exact_order(self) -> None:
        names = tuple(tool.name for tool in contracts.TOOLS)
        self.assertEqual(len(names), 30)
        self.assertEqual(len(set(names)), 30)
        self.assertEqual(names, EXPECTED_TOOL_ORDER)

    def test_tool_contract_is_frozen_and_lookup_works(self) -> None:
        first = contracts.contract("hordebash_whoami")
        self.assertIs(first, contracts.TOOLS[0])
        with self.assertRaises(FrozenInstanceError):
            first.mutation = True  # type: ignore[misc]
        with self.assertRaises(KeyError):
            contracts.contract("hordebash_nonexistent")

    def test_error_codes_match_failure_contract(self) -> None:
        self.assertIsInstance(contracts.ERROR_CODES, tuple)
        self.assertEqual(len(contracts.ERROR_CODES), 12)
        self.assertEqual(contracts.ERROR_CODES, EXPECTED_ERROR_CODES)
        for code in contracts.ERROR_CODES:
            self.assertEqual(code, code.lower())
            self.assertRegex(code, SNAKE_CASE_RE)

    def test_callers_and_output_keys_format(self) -> None:
        for tool in contracts.TOOLS:
            with self.subTest(tool=tool.name):
                self.assertIsInstance(tool.callers, frozenset)
                self.assertTrue(tool.callers)
                self.assertTrue(tool.callers.issubset(ALLOWED_CALLER_TOKENS))
                self.assertIsInstance(tool.output_keys, tuple)
                self.assertTrue(tool.output_keys)
                for key in tool.output_keys:
                    self.assertRegex(key, SNAKE_CASE_RE)
                self.assertTrue(tool.summary.strip())

    def test_schemas_are_valid_draft_2020_12_closed_objects(self) -> None:
        for tool in contracts.TOOLS:
            with self.subTest(tool=tool.name):
                schema = tool.input_schema
                self.assertEqual(
                    schema.get("$schema"),
                    "https://json-schema.org/draft/2020-12/schema",
                )
                _validate_schema_node(schema, require_closed_object=True)
                self.assertIn("properties", schema)
                self.assertIn("required", schema)

    def test_mutations_require_request_id_and_read_only_do_not(self) -> None:
        for tool in contracts.TOOLS:
            with self.subTest(tool=tool.name):
                props = tool.input_schema["properties"]
                required = tool.input_schema["required"]
                if tool.name in EXPECTED_MUTATIONS:
                    self.assertTrue(tool.mutation)
                    self.assertIn("request_id", props)
                    self.assertIn("request_id", required)
                    self.assertEqual(
                        props["request_id"],
                        {"type": "string", "minLength": 1, "maxLength": 128},
                    )
                else:
                    self.assertFalse(tool.mutation)
                    self.assertNotIn("request_id", required)

    def test_common_fields_and_types(self) -> None:
        non_run_tools = {"hordebash_whoami", "hordebash_runs", "hordebash_catalog", "hordebash_accounts"}
        explicit_required_run = {
            "hordebash_open_run",
            "hordebash_status",
            "hordebash_start_planner",
            "hordebash_start_worker",
            "hordebash_run_control",
        }
        for tool in contracts.TOOLS:
            props = tool.input_schema["properties"]
            required = tool.input_schema["required"]
            if tool.name in non_run_tools:
                self.assertNotIn("run", props)
            else:
                self.assertIn("run", props, tool.name)
                self.assertEqual(props["run"]["type"], "string")
                if tool.name in explicit_required_run:
                    self.assertIn("run", required)
                else:
                    self.assertNotIn("run", required)

        for list_tool in ("hordebash_runs", "hordebash_catalog", "hordebash_accounts", "hordebash_thread"):
            schema = contracts.contract(list_tool).input_schema
            self.assertEqual(schema["properties"]["cursor"], {"type": "string"})
            self.assertNotIn("cursor", schema["required"])

        for start_tool in ("hordebash_start_planner", "hordebash_start_worker"):
            schema = contracts.contract(start_tool).input_schema
            self.assertEqual(schema["properties"]["decision_ref"], {"type": "string"})
            self.assertNotIn("decision_ref", schema["required"])
            self.assertEqual(
                schema["properties"]["effort"],
                {"type": "string", "enum": ["low", "medium", "high", "xhigh", "max"]},
            )
            self.assertEqual(schema["properties"]["can_start"], {"type": "boolean"})

        set_start = contracts.contract("hordebash_set_start").input_schema
        self.assertEqual(set_start["properties"]["can_start"], {"type": "boolean"})
        self.assertEqual(set_start["properties"]["revision"]["type"], "integer")
        self.assertIn("revision", set_start["required"])

        run_control = contracts.contract("hordebash_run_control").input_schema
        self.assertEqual(run_control["properties"]["revision"]["type"], "integer")
        self.assertIn("revision", run_control["required"])

        wait_schema = contracts.contract("hordebash_wait").input_schema
        self.assertEqual(
            wait_schema["properties"]["timeout"],
            {"type": "integer", "minimum": 0, "maximum": 50},
        )

        ack_schema = contracts.contract("hordebash_inbox_ack").input_schema
        self.assertEqual(
            ack_schema["properties"]["dispositions"],
            {"type": "object", "additionalProperties": {"type": "string"}},
        )

    def test_no_forbidden_property_names_anywhere(self) -> None:
        for tool in contracts.TOOLS:
            names = _iter_property_names(tool.input_schema)
            for prop_name in names:
                lowered = prop_name.lower()
                for forbidden in FORBIDDEN_PROPERTY_SUBSTRINGS:
                    self.assertNotIn(
                        forbidden,
                        lowered,
                        f"{tool.name} property {prop_name!r} contains {forbidden!r}",
                    )

    def test_discoverable_unbound_and_roles(self) -> None:
        for role in (None, "M", "P", "W"):
            for can_start in (False, True):
                self.assertEqual(
                    contracts.discoverable(role, bound=False, can_start=can_start),
                    ["hordebash_whoami"],
                )

        self.assertEqual(contracts.discoverable(None, bound=True, can_start=False), [])
        with self.assertRaises(ValueError):
            contracts.discoverable("X", bound=True, can_start=False)

        m_only = {
            "hordebash_open_run",
            "hordebash_set_start",
            "hordebash_release_plan",
            "hordebash_run_control",
        }
        starter_tools = {
            "hordebash_start_planner",
            "hordebash_start_worker",
            "hordebash_model_question",
            "hordebash_session_control",
        }

        m_tools = contracts.discoverable("M", bound=True, can_start=False)
        self.assertEqual(m_tools, contracts.discoverable("M", bound=True, can_start=True))
        self.assertTrue(m_only.issubset(m_tools))
        self.assertTrue(starter_tools.issubset(m_tools))
        self.assertNotIn("hordebash_approve_result", m_tools)
        self.assertNotIn("hordebash_report", m_tools)
        self.assertNotIn("hordebash_publish_plan", m_tools)
        self.assertNotIn("hordebash_ask", m_tools)

        p_off = contracts.discoverable("P", bound=True, can_start=False)
        p_on = contracts.discoverable("P", bound=True, can_start=True)
        self.assertTrue(m_only.isdisjoint(p_on))
        self.assertTrue(starter_tools.isdisjoint(p_off))
        self.assertTrue(starter_tools.issubset(p_on))
        self.assertIn("hordebash_approve_result", p_off)
        self.assertIn("hordebash_publish_plan", p_off)
        self.assertIn("hordebash_assign", p_off)
        self.assertNotIn("hordebash_report", p_on)

        # Worked case from section 5: W1 (can_start=True) can start; W2 (False) cannot; only P can approve.
        w1 = contracts.discoverable("W", bound=True, can_start=True)
        w2 = contracts.discoverable("W", bound=True, can_start=False)
        self.assertTrue(m_only.isdisjoint(w1))
        self.assertTrue(starter_tools.issubset(w1))
        self.assertTrue(starter_tools.isdisjoint(w2))
        self.assertIn("hordebash_report", w1)
        self.assertIn("hordebash_report", w2)
        self.assertNotIn("hordebash_approve_result", w1)
        self.assertNotIn("hordebash_approve_result", w2)
        self.assertNotIn("hordebash_publish_plan", w1)
        self.assertNotIn("hordebash_assign", w1)

        # Preserve TOOLS order across every valid discoverable result.
        for role in ("M", "P", "W"):
            for can_start in (False, True):
                listed = contracts.discoverable(role, bound=True, can_start=can_start)
                expected_order = [name for name in EXPECTED_TOOL_ORDER if name in listed]
                self.assertEqual(listed, expected_order)

    def test_no_forbidden_imports_in_contracts(self) -> None:
        contracts_path = Path(contracts.__file__)
        tree = ast.parse(contracts_path.read_text(encoding="utf-8"))
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        for mod in imported:
            self.assertFalse(mod.startswith("hordebash."), mod)


if __name__ == "__main__":
    unittest.main()
