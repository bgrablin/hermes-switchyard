"""AST guard rejecting silent import passes and broad Hermes import handlers in tests.

Prevents regressions of the #290 and #299 defect classes:
1. ``silent-import-return`` / ``silent-import-pass``: a ``test_*`` method catches
   ``ImportError`` or ``ModuleNotFoundError`` and returns silently (or silently
   swallows assertions inside ``try:``) instead of calling ``self.skipTest(...)``
   or raising ``unittest.SkipTest``.
2. ``broad-hermes-import-guard``: a ``try ... except`` around a Hermes host
   package import catches broad ``ImportError`` or an unfiltered
   ``ModuleNotFoundError``, masking broken Hermes modules or transitive import
   failures instead of re-raising anything other than the missing host target.
"""

from __future__ import annotations

import ast
import textwrap
import unittest
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Keep aligned with tests/test_host_compat.py plus hermes_dir_acl.
HOST_PACKAGES = frozenset({
    "agent",
    "approval",
    "tools",
    "hermes_cli",
    "gateway",
    "model_tools",
    "providers",
    "toolsets",
    "tui_gateway",
    "hermes_constants",
    "hermes_dir_acl",
})

IMPORT_ERROR_NAMES = frozenset({"ImportError", "builtins.ImportError"})
MODULE_NOT_FOUND_NAMES = frozenset({"ModuleNotFoundError", "builtins.ModuleNotFoundError"})
ALL_IMPORT_ERROR_NAMES = IMPORT_ERROR_NAMES | MODULE_NOT_FOUND_NAMES


@dataclass(frozen=True)
class ImportGuardViolation:
    filename: str
    lineno: int
    rule: str
    detail: str

    def format(self) -> str:
        return f"{self.filename}:{self.lineno}: [{self.rule}] {self.detail}"


def _dotted_name(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        if parent is not None:
            return f"{parent}.{node.attr}"
    return None


def _caught_exception_names(handler: ast.ExceptHandler) -> set[str]:
    if handler.type is None:
        return set()
    elements = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    names: set[str] = set()
    for element in elements:
        dotted = _dotted_name(element)
        if dotted is not None:
            names.add(dotted)
    return names


def _module_prefixes(module_name: str) -> set[str]:
    parts = [part for part in module_name.split(".") if part]
    return {".".join(parts[:idx]) for idx in range(1, len(parts) + 1)}


def _walk_without_nested_scopes(
    stmts: list[ast.stmt], *, stop_at_nested_try: bool = False
):
    """Yield AST nodes in ``stmts`` without descending into nested defs/classes."""
    stack: list[ast.AST] = list(reversed(stmts))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield node
        if stop_at_nested_try and isinstance(node, (ast.Try, ast.TryStar)):
            continue
        children = list(ast.iter_child_nodes(node))
        stack.extend(reversed(children))


def _hermes_import_targets(body: list[ast.stmt]) -> set[str]:
    targets: set[str] = set()
    for node in _walk_without_nested_scopes(body, stop_at_nested_try=True):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in HOST_PACKAGES:
                    targets.update(_module_prefixes(alias.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split(".")[0] in HOST_PACKAGES:
                targets.update(_module_prefixes(node.module))
                for alias in node.names:
                    if alias.name != "*":
                        targets.add(f"{node.module}.{alias.name}")
        elif isinstance(node, ast.Call):
            fn_name = _dotted_name(node.func)
            if (
                fn_name in {
                    "importlib.util.find_spec",
                    "util.find_spec",
                    "find_spec",
                    "importlib.import_module",
                    "import_module",
                }
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and node.args[0].value.split(".")[0] in HOST_PACKAGES
            ):
                targets.update(_module_prefixes(node.args[0].value))
    return targets


def _body_has_assertions(body: list[ast.stmt]) -> bool:
    for node in _walk_without_nested_scopes(body, stop_at_nested_try=False):
        if isinstance(node, ast.Assert):
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if (
                isinstance(node.func.value, ast.Name)
                and node.func.value.id == "self"
                and node.func.attr.startswith("assert")
            ):
                return True
    return False


def _is_call_to(stmt: ast.stmt, names: set[str]) -> bool:
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
        return False
    dotted = _dotted_name(stmt.value.func)
    return dotted in names


def _is_skip_raise(stmt: ast.Raise) -> bool:
    exc = stmt.exc
    if exc is None:
        return False
    target = exc.func if isinstance(exc, ast.Call) else exc
    dotted = _dotted_name(target)
    return dotted is not None and dotted.rsplit(".", 1)[-1] in {"SkipTest", "Skipped"}


def _contains_skip_or_return(node: ast.AST) -> bool:
    for sub in _walk_without_nested_scopes([node] if isinstance(node, ast.stmt) else list(ast.iter_child_nodes(node)), stop_at_nested_try=False):
        if isinstance(sub, ast.Return):
            return True
        if isinstance(sub, ast.Raise) and _is_skip_raise(sub):
            return True
        if isinstance(sub, ast.Call) and _dotted_name(sub.func) in {"self.skipTest", "pytest.skip"}:
            return True
    return False


def _body_always_exits(stmts: list[ast.stmt], *, allow_skip: bool) -> bool:
    exit_calls = {"self.fail", "pytest.fail"}
    if allow_skip:
        exit_calls |= {"self.skipTest", "pytest.skip"}
    for stmt in stmts:
        if isinstance(stmt, ast.Raise):
            if allow_skip or not _is_skip_raise(stmt):
                return True
            return False
        if _is_call_to(stmt, exit_calls):
            return True
        if isinstance(stmt, ast.If) and stmt.orelse:
            if _body_always_exits(stmt.body, allow_skip=allow_skip) and _body_always_exits(
                stmt.orelse, allow_skip=allow_skip
            ):
                return True
        if not allow_skip and _contains_skip_or_return(stmt):
            return False
    return False


def _is_exc_name_attr(node: ast.AST, exc_var: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == exc_var
        and node.attr == "name"
    )


def _string_literal_set(node: ast.AST) -> set[str] | None:
    if isinstance(node, (ast.Set, ast.Tuple, ast.List)):
        values: set[str] = set()
        for elt in node.elts:
            if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
                return None
            values.add(elt.value)
        return values
    if (
        isinstance(node, ast.Call)
        and _dotted_name(node.func) in {"frozenset", "set", "tuple"}
        and len(node.args) == 1
        and not node.keywords
    ):
        return _string_literal_set(node.args[0])
    return None


def _extract_positive_exc_names(test: ast.AST, exc_var: str) -> set[str] | None:
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
        op = test.ops[0]
        left, right = test.left, test.comparators[0]
        if isinstance(op, ast.Eq):
            if _is_exc_name_attr(left, exc_var) and isinstance(right, ast.Constant) and isinstance(right.value, str):
                return {right.value}
            if _is_exc_name_attr(right, exc_var) and isinstance(left, ast.Constant) and isinstance(left.value, str):
                return {left.value}
        elif isinstance(op, ast.In) and _is_exc_name_attr(left, exc_var):
            return _string_literal_set(right)
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
        combined: set[str] = set()
        for value in test.values:
            extracted = _extract_positive_exc_names(value, exc_var)
            if extracted is None:
                return None
            combined.update(extracted)
        return combined
    return None


def _extract_negative_exc_names(test: ast.AST, exc_var: str) -> set[str] | None:
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _extract_positive_exc_names(test.operand, exc_var)
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
        op = test.ops[0]
        left, right = test.left, test.comparators[0]
        if isinstance(op, ast.NotEq):
            if _is_exc_name_attr(left, exc_var) and isinstance(right, ast.Constant) and isinstance(right.value, str):
                return {right.value}
            if _is_exc_name_attr(right, exc_var) and isinstance(left, ast.Constant) and isinstance(left.value, str):
                return {left.value}
        elif isinstance(op, ast.NotIn) and _is_exc_name_attr(left, exc_var):
            return _string_literal_set(right)
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        combined: set[str] = set()
        for value in test.values:
            extracted = _extract_negative_exc_names(value, exc_var)
            if extracted is None:
                return None
            combined.update(extracted)
        return combined
    return None


def _is_narrow_module_not_found_guard(
    handler: ast.ExceptHandler, allowed_targets: set[str]
) -> tuple[bool, str]:
    caught = _caught_exception_names(handler)
    if not caught or not caught.issubset(MODULE_NOT_FOUND_NAMES):
        return (
            False,
            "catch ModuleNotFoundError (not broad ImportError) when guarding Hermes host imports",
        )
    if not handler.name:
        return (
            False,
            "bind ModuleNotFoundError (as exc) and re-raise unexpected exc.name values",
        )
    exc_var = handler.name
    body = handler.body
    if not body:
        return False, "empty ModuleNotFoundError handler masks transitive import failures"

    # Pattern A: guard clause `if exc.name not in {...}: raise` at top of handler.
    first = body[0]
    if isinstance(first, ast.If):
        neg_names = _extract_negative_exc_names(first.test, exc_var)
        if neg_names is not None and _body_always_exits(first.body, allow_skip=False):
            unexpected = sorted(neg_names - allowed_targets)
            if not neg_names:
                return False, "exc.name guard checks an empty module set"
            if unexpected:
                return (
                    False,
                    f"exc.name guard allows non-target module(s): {', '.join(unexpected)}",
                )
            return True, ""

        # Pattern B: positive branch `if exc.name in {...}: ...` with `else: raise`
        # or trailing `raise` after the `if`.
        pos_names = _extract_positive_exc_names(first.test, exc_var)
        if pos_names is not None:
            unexpected = sorted(pos_names - allowed_targets)
            if not pos_names:
                return False, "exc.name guard checks an empty module set"
            if unexpected:
                return (
                    False,
                    f"exc.name guard allows non-target module(s): {', '.join(unexpected)}",
                )
            else_raises = bool(first.orelse) and _body_always_exits(first.orelse, allow_skip=False)
            tail_raises = _body_always_exits(body[1:], allow_skip=False)
            if else_raises or tail_raises:
                return True, ""
            return (
                False,
                "positive exc.name check must re-raise unexpected ModuleNotFoundError via else: raise or trailing raise",
            )

    return (
        False,
        "ModuleNotFoundError handler for Hermes import must check exc.name against imported host targets and re-raise other failures",
    )


def find_import_guard_violations(
    source: str, *, filename: str = "<memory>"
) -> list[ImportGuardViolation]:
    tree = ast.parse(source, filename=filename)
    violations: list[ImportGuardViolation] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self._scope_stack: list[str] = []

        def _in_test_method(self) -> bool:
            return bool(self._scope_stack) and self._scope_stack[-1].startswith("test_")

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._scope_stack.append(node.name)
            self.generic_visit(node)
            self._scope_stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._scope_stack.append(node.name)
            self.generic_visit(node)
            self._scope_stack.pop()

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self._scope_stack.append(f"class:{node.name}")
            self.generic_visit(node)
            self._scope_stack.pop()

        def visit_Try(self, node: ast.Try | ast.TryStar) -> None:
            hermes_targets = _hermes_import_targets(node.body)
            in_test = self._in_test_method()
            try_has_asserts = in_test and _body_has_assertions(node.body)

            for handler in node.handlers:
                caught = _caught_exception_names(handler)
                if not (caught & ALL_IMPORT_ERROR_NAMES):
                    continue

                if in_test:
                    for sub in _walk_without_nested_scopes(handler.body, stop_at_nested_try=False):
                        if isinstance(sub, ast.Return):
                            violations.append(
                                ImportGuardViolation(
                                    filename=filename,
                                    lineno=sub.lineno,
                                    rule="silent-import-return",
                                    detail=(
                                        "test method returns silently from an ImportError/"
                                        "ModuleNotFoundError handler; call self.skipTest(...) "
                                        "or raise unittest.SkipTest instead"
                                    ),
                                )
                            )
                            break
                    if try_has_asserts and not _body_always_exits(handler.body, allow_skip=True):
                        violations.append(
                            ImportGuardViolation(
                                filename=filename,
                                lineno=handler.lineno,
                                rule="silent-import-pass",
                                detail=(
                                    "ImportError/ModuleNotFoundError handler silently suppresses "
                                    "assertions inside the try block instead of skipping or raising"
                                ),
                            )
                        )

                if hermes_targets and not _body_always_exits(handler.body, allow_skip=False):
                    ok, reason = _is_narrow_module_not_found_guard(handler, hermes_targets)
                    if not ok:
                        violations.append(
                            ImportGuardViolation(
                                filename=filename,
                                lineno=handler.lineno,
                                rule="broad-hermes-import-guard",
                                detail=reason,
                            )
                        )

            self.generic_visit(node)

        visit_TryStar = visit_Try

    Visitor().visit(tree)
    return violations


class HermesImportGuardControlsTests(unittest.TestCase):
    """Positive and negative controls reproducing #290, #299, and adjacent patterns."""

    def test_rejects_historical_pr290_broad_secret_scope_import(self):
        source = textwrap.dedent(
            """
            try:
                from agent import secret_scope as _hermes_secret_scope
            except ImportError:
                _hermes_secret_scope = None
            """
        )
        violations = find_import_guard_violations(source, filename="pr290_before.py")
        self.assertEqual([v.rule for v in violations], ["broad-hermes-import-guard"])

    def test_accepts_historical_pr290_narrowed_secret_scope_guard(self):
        source = textwrap.dedent(
            """
            try:
                from agent import secret_scope as _hermes_secret_scope
            except ModuleNotFoundError as exc:
                if exc.name not in {"agent", "agent.secret_scope"}:
                    raise
                _hermes_secret_scope = None
            """
        )
        self.assertEqual(find_import_guard_violations(source, filename="pr290_after.py"), [])

    def test_rejects_historical_pr299_silent_return_and_broad_import(self):
        source = textwrap.dedent(
            """
            class ActivityNoticeTests:
                def test_desktop_plugin_passes_hermes_desktop_lint(self):
                    try:
                        from hermes_cli.plugin_validate_desktop import (
                            desktop_review_findings,
                            desktop_surface_findings,
                        )
                    except ImportError:
                        return
                    self.assertEqual(desktop_surface_findings(""), [])
                    self.assertEqual(desktop_review_findings(""), [])
            """
        )
        violations = find_import_guard_violations(source, filename="pr299_before.py")
        self.assertEqual(
            [v.rule for v in violations],
            ["silent-import-return", "broad-hermes-import-guard"],
        )

    def test_accepts_historical_pr299_narrowed_skip_test_guard(self):
        source = textwrap.dedent(
            """
            class ActivityNoticeTests:
                def test_desktop_plugin_passes_hermes_desktop_lint(self):
                    try:
                        from hermes_cli.plugin_validate_desktop import (
                            desktop_review_findings,
                            desktop_surface_findings,
                        )
                    except ModuleNotFoundError as exc:
                        if exc.name in {"hermes_cli", "hermes_cli.plugin_validate_desktop"}:
                            self.skipTest(f"Hermes Desktop lint unavailable: {exc}")
                        raise
                    self.assertEqual(desktop_surface_findings(""), [])
                    self.assertEqual(desktop_review_findings(""), [])
            """
        )
        self.assertEqual(find_import_guard_violations(source, filename="pr299_after.py"), [])

    def test_rejects_narrowed_silent_return_in_test_method(self):
        source = textwrap.dedent(
            """
            class T:
                def test_narrowed_but_returns_green(self):
                    try:
                        from hermes_cli.plugins import PluginManager
                    except ModuleNotFoundError as exc:
                        if exc.name in {"hermes_cli", "hermes_cli.plugins"}:
                            return
                        raise
                    self.assertIsNotNone(PluginManager)
            """
        )
        violations = find_import_guard_violations(source)
        self.assertEqual([v.rule for v in violations], ["silent-import-return"])

    def test_rejects_unchecked_module_not_found_and_missing_reraise(self):
        unchecked = textwrap.dedent(
            """
            class T:
                def test_unchecked(self):
                    try:
                        from tools import skills_tool
                    except ModuleNotFoundError as exc:
                        self.skipTest(f"missing: {exc}")
            """
        )
        missing_reraise = textwrap.dedent(
            """
            class T:
                def test_missing_reraise(self):
                    try:
                        from tools import skills_tool
                    except ModuleNotFoundError as exc:
                        if exc.name in {"tools", "tools.skills_tool"}:
                            self.skipTest("missing")
            """
        )
        non_target_name = textwrap.dedent(
            """
            class T:
                def test_allows_transitive_dep(self):
                    try:
                        from tools import skills_tool
                    except ModuleNotFoundError as exc:
                        if exc.name not in {"tools", "transitive_dep"}:
                            raise
                        self.skipTest("missing")
            """
        )
        broad_skip_test_raise = textwrap.dedent(
            """
            import unittest

            class T:
                @staticmethod
                def _skills_api():
                    try:
                        from tools import skills_tool
                    except ImportError as exc:
                        raise unittest.SkipTest(f"missing: {exc}") from exc
                    return skills_tool
            """
        )
        positive_non_target_with_trailing_raise = textwrap.dedent(
            """
            class T:
                def test_positive_allows_transitive_dep(self):
                    try:
                        from tools import skills_tool
                    except ModuleNotFoundError as exc:
                        if exc.name in {"tools", "transitive_dep"}:
                            self.skipTest("missing")
                        raise
            """
        )
        broad_import_skip_with_trailing_raise = textwrap.dedent(
            """
            class T:
                def test_broad_import_conditional_skip(self):
                    try:
                        from tools import skills_tool
                    except ImportError as exc:
                        if exc.name == "tools":
                            self.skipTest("missing")
                        raise
            """
        )
        for sample in (
            unchecked,
            missing_reraise,
            non_target_name,
            broad_skip_test_raise,
            positive_non_target_with_trailing_raise,
            broad_import_skip_with_trailing_raise,
        ):
            violations = find_import_guard_violations(sample)
            self.assertEqual([v.rule for v in violations], ["broad-hermes-import-guard"])

    def test_rejects_silent_pass_swallowing_assertions_in_try(self):
        source = textwrap.dedent(
            """
            class T:
                def test_swallows_assert_inside_try(self):
                    try:
                        from hermes_cli.plugins import PluginManager
                        self.assertIsNotNone(PluginManager)
                    except ModuleNotFoundError as exc:
                        if exc.name not in {"hermes_cli", "hermes_cli.plugins"}:
                            raise
            """
        )
        violations = find_import_guard_violations(source)
        self.assertEqual([v.rule for v in violations], ["silent-import-pass"])

    def test_rejects_broad_find_spec_and_optional_dep_silent_return(self):
        broad_find_spec = textwrap.dedent(
            """
            import importlib.util

            def _hermes_available():
                try:
                    return importlib.util.find_spec("agent.context_engine") is not None
                except ImportError:
                    return False
            """
        )
        optional_return = textwrap.dedent(
            """
            class T:
                def test_yaml_silent_return(self):
                    try:
                        import yaml
                    except ImportError:
                        return
                    self.assertIsNotNone(yaml)
            """
        )
        self.assertEqual(
            [v.rule for v in find_import_guard_violations(broad_find_spec)],
            ["broad-hermes-import-guard"],
        )
        self.assertEqual(
            [v.rule for v in find_import_guard_violations(optional_return)],
            ["silent-import-return"],
        )

    def test_preserves_legitimate_optional_deps_platform_returns_reraises_and_host_boundaries(self):
        source = textwrap.dedent(
            """
            import importlib.util
            import os

            try:
                import yaml
            except ImportError:
                yaml = None

            try:
                from test_support import HermesHomeTestCase
            except ImportError:
                from tests.test_support import HermesHomeTestCase

            def _hermes_available():
                try:
                    return importlib.util.find_spec("agent.context_engine") is not None
                except ModuleNotFoundError as exc:
                    if exc.name not in {"agent", "agent.context_engine"}:
                        raise
                    return False

            class LegitimatePatternsTests:
                def test_platform_early_return(self):
                    if os.name == "nt":
                        self.assertTrue(True)
                        return
                    self.assertTrue(True)

                def test_nested_helper_return_is_not_test_return(self):
                    def helper():
                        try:
                            import yaml
                        except ImportError:
                            return None
                        return yaml
                    self.assertTrue(helper() is None or helper() is not None)

                def test_explicit_reraise_and_fail_preserved(self):
                    try:
                        from hermes_cli.plugins import PluginManager
                    except ImportError as exc:
                        raise AssertionError("required native surface broken") from exc
                    self.assertIsNotNone(PluginManager)

                def test_host_fault_boundary_preserved(self):
                    try:
                        from hermes_cli.plugins import PluginManager
                        manager = PluginManager()
                    except Exception as exc:
                        self.skipTest(f"Host internals drifted: {exc}")
                    self.assertIsNotNone(manager)

                def test_else_branch_with_standalone_assertions(self):
                    self.assertTrue(True)
                    try:
                        from hermes_cli.auth import _auth_file_path
                    except ModuleNotFoundError as exc:
                        if exc.name not in {"hermes_cli", "hermes_cli.auth"}:
                            raise
                    else:
                        self.assertTrue(callable(_auth_file_path))

                def test_else_raise_form_accepted(self):
                    try:
                        from tools import arg_coercion
                    except ModuleNotFoundError as exc:
                        if exc.name in {"tools", "tools.arg_coercion"}:
                            self.skipTest("unavailable")
                        else:
                            raise
                    self.assertIsNotNone(arg_coercion)
            """
        )
        self.assertEqual(find_import_guard_violations(source, filename="legit.py"), [])


class RepositoryImportGuardTests(unittest.TestCase):
    def test_repository_tests_enforce_hermes_import_guards(self):
        tests_dir = ROOT / "tests"
        violations: list[str] = []
        for path in sorted(tests_dir.rglob("test_*.py")):
            rel = path.relative_to(ROOT).as_posix()
            found = find_import_guard_violations(
                path.read_text(encoding="utf-8"),
                filename=rel,
            )
            violations.extend(v.format() for v in found)
        self.assertEqual(
            violations,
            [],
            "Found silent import return/pass or broad Hermes import guard(s) in tests:\n"
            + "\n".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
