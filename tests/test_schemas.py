"""Schema contracts shared with the Hermes tool registry."""
import unittest
from unittest import mock

from hermes_switchyard import schemas


class AssessSchemaTests(unittest.TestCase):
    def test_state_accepts_string_object_and_array_as_a_union(self):
        state = schemas.ASSESS["parameters"]["properties"]["state"]
        self.assertNotIn("type", state)
        self.assertCountEqual(state["anyOf"], [{"type": "string"}, {"type": "object"}, {"type": "array"}])

    def test_hermes_coercion_preserves_state_without_warnings(self):
        try:
            from tools import arg_coercion
        except ModuleNotFoundError as exc:
            if exc.name not in {"tools", "tools.arg_coercion"}:
                raise
            self.skipTest(f"Hermes argument coercion is unavailable: {exc}")

        with mock.patch.object(arg_coercion.registry, "get_schema", return_value=schemas.ASSESS):
            for state in ("plain text", '{"example": 1}', '["example"]', {"example": 1}, ["example"]):
                with self.subTest(state=state), self.assertNoLogs("model_tools", level="WARNING"):
                    self.assertEqual(arg_coercion.coerce_tool_args("jev_assess", {"state": state}), {"state": state})
