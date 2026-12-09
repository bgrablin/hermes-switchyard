"""Offline tests for opt-in predictive field projection and the async decision pool."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from hermes_switchyard import egress_redaction, predictive_projection as pp
from hermes_switchyard.async_decisions import AsyncDecisionService

SCOPE = {"session_id": "s1", "task_id": "t1"}
SECRET_ARG = "repo-private-marker"


def _issues(count=12, **envelope):
    items = [
        {
            "number": n, "title": f"Issue {n}", "state": "open", "html_url": f"https://example.com/i/{n}",
            "body": "Long synthetic body text. " * 40, "node_id": f"N_{n}", "reactions": {"+1": n},
            "labels": [{"name": "bug"}], "user": {"login": "octo", "avatar_url": "https://example.com/a.png"},
        }
        for n in range(count)
    ]
    return json.dumps({"total_count": count, "items": items, **envelope})


class FakeClient:
    def __init__(self, omit=("body", "reactions_and_meta"), probability=0.95):
        self.omit, self.probability, self.calls = omit, probability, []

    def decide(self, state, questions, *, public_or_sanitized_data_ack=True):
        self.calls.append((state, questions))
        answers = {}
        for name in questions:
            omit = any(name == gid or name.endswith("_" + gid) for gid in self.omit)
            choice = "omit" if omit else "retain"
            p = self.probability if omit else 0.9
            rest = (1 - p) / 2
            answers[name] = {"choice": choice, "confidence": p, "probabilities": {
                "retain": p if choice == "retain" else rest, "omit": p if omit else rest, "uncertain": rest}}
        return {"answers": answers}

    def close(self):
        pass


class AsyncDecisionServiceTests(unittest.TestCase):
    def test_lazy_pool_nonblocking_poll_and_counters(self):
        service = AsyncDecisionService(max_pending=1)
        self.addCleanup(service.shutdown)
        self.assertEqual(service._workers, [])
        gate = threading.Event()
        self.assertTrue(service.submit("a", lambda: gate.wait(5) and "value", metadata={"m": 1}))
        self.assertEqual(len(service._workers), 1)
        self.assertTrue(service._workers[0].daemon)
        self.assertFalse(service.submit("b", lambda: "dropped"))
        self.assertIsNone(service.pop_ready("a"))
        self.assertIsNone(service.pop_ready("missing"))
        gate.set()
        service._entries["a"][0].result(timeout=5)
        self.assertEqual(service.pop_ready("a"), ("value", {"m": 1}))
        self.assertIsNone(service.pop_ready("a"))
        self.assertTrue(service.submit("c", lambda: 1 / 0))
        service._entries["c"][0].exception(timeout=5)
        self.assertIsNone(service.pop_ready("c"))
        stats = service.stats()
        self.assertEqual(
            {k: stats[k] for k in ("submitted", "dropped_full", "ready_hits", "not_ready_misses", "errors")},
            {"submitted": 2, "dropped_full": 1, "ready_hits": 1, "not_ready_misses": 1, "errors": 1},
        )


class ToolEligibilityAndPolicyTests(unittest.TestCase):
    def test_only_explicit_read_tools_are_eligible(self):
        for name in ("terminal", "execute_code", "write_file", "patch", "read_file", "skill_view",
                     "delegate_task", "mcp_github_create_issue", "mcp_github_add_comment",
                     "mcp_filesystem_read_file", "mcp_kv_get",
                     "web_search_and_save", "jev_session_search_rerank", "",
                     "mcp__github__create_issue", "mcp__github__add_issue_comment",
                     "mcp__linear__delete_issue", "mcp__linear__update_issue",
                     "mcp__notion__search_and_update_pages", "mcp__db__run_query",
                     "mcp__slack__list_and_send_messages", "mcp__fs__read_file",
                     "mcp__search_service__purge_index", "mcp__query_engine__execute_sql",
                     "mcp__list_manager__trigger_webhook", "mcp__db__execute_query",
                     "mcp__search__upload_file"):
            self.assertIsNone(pp.schema_for_tool(name), name)
        self.assertEqual(pp.schema_for_tool("mcp__github__list_issues"), "github_items_v1")
        self.assertEqual(pp.schema_for_tool("mcp__github__get_pull_request"), "github_items_v1")
        self.assertEqual(pp.schema_for_tool("mcp__linear__list_issues"), "search_results_v1")
        self.assertEqual(pp.schema_for_tool("mcp__notion__search_pages"), "search_results_v1")
        self.assertEqual(pp.schema_for_tool("web_extract"), "search_results_v1")
        self.assertEqual(pp.schema_for_tool("mcp_github_list_issues"), "github_items_v1")
        self.assertEqual(pp.schema_for_tool("github_get_pull_request"), "github_items_v1")
        self.assertEqual(pp.schema_for_tool("web_search"), "search_results_v1")
        self.assertEqual(pp.schema_for_tool("mcp_docs_search"), "search_results_v1")

    def test_questions_stay_bounded(self):
        for version, questions in pp.QUESTIONS.items():
            self.assertLessEqual(len(questions), 16)
            self.assertLess(len(json.dumps(questions).encode()), 96_000)

    def test_policy_omits_only_confident_finite_omit_choices(self):
        answers = {
            "body": {"choice": "omit", "probabilities": {"omit": 0.9}},
            "diff": {"choice": "omit", "probabilities": {"omit": 0.6}},
            "comments": {"choice": "uncertain", "probabilities": {"omit": 0.95}},
            "reactions_and_meta": {"choice": "omit", "probabilities": {"omit": float("inf")}},
        }
        policy = pp.parse_policy(answers, "github_items_v1", 0.85)
        self.assertEqual(policy, ["body"])
        self.assertEqual(pp.parse_policy(None, "github_items_v1", 0.85), [])


class ProjectorTests(unittest.TestCase):
    def setUp(self):
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)
        self.tmp = Path(tempfile.mkdtemp(prefix="switchyard-projection-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.client = FakeClient()
        self.service = AsyncDecisionService()
        self.addCleanup(self.service.shutdown)
        self.projector = pp.PredictiveProjector(lambda: self.client, service=self.service,
                                                data_dir=lambda: self.tmp)

    def _settle(self):
        for future, _, _ in list(self.service._entries.values()):
            if not future.cancelled():
                future.exception(timeout=5)

    def _run(self, result, *, message="Which open issues mention login?", tool="mcp_github_list_issues",
             call_id="c1", turn_id="turn-1", args=None, capture=True, **transform):
        args = {"repo": SECRET_ARG, "page": call_id} if args is None else args
        if capture:
            self.projector.capture_intent(user_message=message, **SCOPE)
        self.projector.on_tool_start(tool_name=tool, args=args, turn_id=turn_id, tool_call_id=call_id, **SCOPE)
        self._settle()
        return self.projector.transform_tool_result(
            tool_name=tool, args=args, result=result, turn_id=turn_id, tool_call_id=call_id,
            **{"status": "ok", **SCOPE, **transform},
        )

    def test_projects_optional_groups_keeps_every_record_and_archives_original(self):
        raw = _issues()
        projected = self._run(raw)
        self.assertIsNotNone(projected)
        data = json.loads(projected)
        self.assertEqual(len(data["items"]), 12)
        self.assertEqual(data["total_count"], 12)
        for item in data["items"]:
            self.assertEqual(set(item), {"number", "node_id", "title", "state", "html_url", "labels", "user"})
        note = data[pp.ANNOTATION]
        self.assertEqual((note["schema"], note["outcome"]), ("github_items_v1", "complete"))
        self.assertEqual(note["omitted_groups"], ["body", "reactions_and_meta"])
        self.assertEqual(note["saved_bytes"], len(raw.encode("utf-8")) - len(projected.encode("utf-8")))
        self.assertGreaterEqual(note["saved_bytes"], 512)
        artifact = self.tmp / pp.ARTIFACT_DIR / f"{note['artifact_id']}.json"
        self.assertEqual(artifact.read_text(encoding="utf-8"), raw)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(artifact.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(artifact.parent.stat().st_mode), 0o700)
        # Egress carries only intent and group descriptions: no args, no result values.
        state, questions = self.client.calls[0]
        sent = json.dumps([state, questions])
        self.assertEqual(set(state), {"intent", "schema_version", "field_groups"})
        for leaked in (SECRET_ARG, "Long synthetic body", "octo", "Issue 3"):
            self.assertNotIn(leaked, sent)

    def test_partial_multimodal_and_list_payloads_project_while_warnings_fail_open(self):
        self.client.omit = ("snippets_and_content",)
        results = [{"url": f"https://example.com/{n}", "title": f"T{n}", "content": "x" * 600} for n in range(10)]
        multimodal = [{"type": "text", "text": "List the matching URLs and titles"}]
        out = self._run(json.dumps({"results": results, "has_more": True}), message=multimodal, tool="web_search")
        data = json.loads(out)
        self.assertEqual(data[pp.ANNOTATION]["outcome"], "partial")
        self.assertTrue(data["has_more"])
        self.assertEqual([set(r) for r in data["results"]], [{"url", "title"}] * 10)
        # Warning payloads always pass through unmodified.
        self.assertIsNone(self._run(json.dumps({"results": results, "warnings": ["rate limited"]}),
                                    tool="web_search", call_id="c_warn"))
        # Root JSON arrays cannot carry an annotation, so semantic content is never dropped from them.
        self.assertIsNone(self._run(json.dumps(results), tool="web_search", call_id="c3"))

    def test_archive_path_points_to_private_original(self):
        raw = _issues()
        data = json.loads(self._run(raw, tool="mcp__github__list_issues"))
        note = data[pp.ANNOTATION]
        archive = Path(note["archive_path"])
        self.assertEqual(archive, self.tmp / pp.ARTIFACT_DIR / f"{note['artifact_id']}.json")
        self.assertEqual(archive.read_text(encoding="utf-8"), raw)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)

    def test_generic_mcp_double_underscore_list_tool_projects(self):
        self.client.omit = ("snippets_and_content",)
        results = [{"id": f"L-{n}", "title": f"T{n}", "description": "d" * 600} for n in range(10)]
        out = json.loads(self._run(json.dumps({"results": results}), tool="mcp__linear__list_issues"))
        self.assertEqual([set(r) for r in out["results"]], [{"id", "title"}] * 10)
        self.assertEqual(out[pp.ANNOTATION]["schema"], "search_results_v1")

    def test_mutating_mcp_tool_never_submits_or_projects(self):
        self.client.omit = ("snippets_and_content",)
        results = [{"id": f"L-{n}", "title": f"T{n}", "description": "d" * 600} for n in range(10)]
        for tool in ("mcp__github__create_issue", "mcp__linear__delete_issue"):
            with self.subTest(tool):
                self.assertIsNone(self._run(json.dumps({"results": results}), tool=tool, call_id=tool))
        self.assertEqual(self.client.calls, [])

    def test_native_web_search_envelope_projects_descriptions_in_place(self):
        web = [{"title": f"T{n}", "url": f"https://example.com/{n}", "description": "w" * 600, "position": n + 1}
               for n in range(10)]
        raw = json.dumps({"success": True, "data": {"web": web, "query": "q"}, "elapsed": 1})
        self.client.omit = ("snippets_and_content",)
        out = json.loads(self._run(raw, tool="web_search"))
        self.assertIs(out["success"], True)
        self.assertEqual(out["elapsed"], 1)
        self.assertEqual(out["data"]["query"], "q")
        self.assertEqual([set(r) for r in out["data"]["web"]], [{"title", "url", "position"}] * 10)
        self.assertEqual(out[pp.ANNOTATION]["omitted_groups"], ["snippets_and_content"])
        self.assertEqual(Path(out[pp.ANNOTATION]["archive_path"]).read_text(encoding="utf-8"), raw)
        # A retain decision (a new request, so a new memoized decision) leaves the native result untouched.
        self.client.omit = ()
        self.assertIsNone(self._run(raw, tool="web_search", call_id="keep", message="Quote every page in full"))

    def test_native_web_extract_results_project(self):
        results = [{"url": f"https://example.com/{n}", "title": f"T{n}", "content": "c" * 800} for n in range(6)]
        self.client.omit = ("snippets_and_content",)
        out = json.loads(self._run(json.dumps({"results": results}), tool="web_extract"))
        self.assertEqual([set(r) for r in out["results"]], [{"url", "title"}] * 6)

    def test_insufficient_savings_leaves_no_archive(self):
        self.client.omit = ("links_and_media",)
        results = [{"url": f"https://example.com/{n}", "title": f"T{n}", "content": "c" * 800,
                    "images": []} for n in range(6)]
        self.assertIsNone(self._run(json.dumps({"results": results}), tool="web_extract"))
        self.assertEqual(list((self.tmp / pp.ARTIFACT_DIR).glob("*.json")), [])

    def test_fail_open_cases_return_none(self):
        raw = _issues()
        cases = {
            "verbatim request": dict(message="Show me the raw output verbatim"),
            "restricted marking": dict(message="CONFIDENTIAL\nlist issues"),
            "ineligible tool": dict(tool="terminal"),
            "error status": dict(status="error"),
            "failed status": dict(status="failed"),
            "error kwarg": dict(error="boom"),
            "ok false": dict(ok=False),
            "error type": dict(error_type="tool_error"),
        }
        for index, (label, kwargs) in enumerate(cases.items()):
            with self.subTest(label):
                self.assertIsNone(self._run(raw, call_id=f"x{index}", **kwargs))
        self.assertIsNone(pp.PredictiveProjector._scope("   ", None))
        self.assertIsNone(self._run(json.dumps({"items": [{"number": 1, "title": "t"}]}), call_id="small"))
        self.assertIsNone(self._run(json.dumps({"error": "x" * 5000}), call_id="err"))
        self.assertIsNone(self._run(json.dumps({"ok": False, "items": json.loads(raw)["items"]}), call_id="okf"))
        self.assertIsNone(self._run(json.dumps({"isError": True, "items": json.loads(raw)["items"]}), call_id="ise"))
        self.assertIsNone(self._run(json.dumps({"status": "error", "items": json.loads(raw)["items"]}), call_id="st"))
        self.assertIsNone(self._run("not json " * 1000, call_id="text"))
        self.assertIsNone(self._run(json.dumps({"items": [{"name": "no number"}] * 200}), call_id="shape"))
        self.client.probability = 0.7
        self.assertIsNone(self._run(raw, call_id="weak", message="Which closed issues mention logout?"))

    def test_unfinished_decision_never_blocks_and_turn_or_consent_changes_invalidate(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.projector.capture_intent(user_message="List the open issues", **SCOPE)
        with mock.patch.object(self.projector, "_decide", lambda *_: gate.wait(5)):
            self.projector.on_tool_start(tool_name="mcp_github_list_issues", turn_id="t1", tool_call_id="slow", **SCOPE)
        self.assertIsNone(self.projector.transform_tool_result(
            tool_name="mcp_github_list_issues", result=_issues(), turn_id="t1", tool_call_id="slow",
            status="ok", **SCOPE))
        # Different turn_id with reused tool_call_id cannot consume another turn's decision.
        self.projector.capture_intent(user_message="Summarize issue 3", **SCOPE)
        self.projector.on_tool_start(tool_name="mcp_github_list_issues", turn_id="t2", tool_call_id="c9", **SCOPE)
        scope = self.projector._scope(SCOPE["session_id"], SCOPE["task_id"])
        intent_hash = self.projector._intent(scope)[1]
        self.service._entries[(scope, intent_hash, pp.PREWARM)][0].result(timeout=5)
        self.assertIsNone(self.projector.transform_tool_result(
            tool_name="mcp_github_list_issues", result=_issues(), turn_id="t1", tool_call_id="c9",
            status="ok", **SCOPE))
        # Revoked consent before worker executes skips Jev call completely.
        self.projector.enabled = lambda: False
        self.assertEqual(self.projector._decide({"intent": "x"}, "github_items_v1"), [])

    def test_disabled_projector_submits_nothing(self):
        self.projector.enabled = lambda: False
        self.assertIsNone(self._run(_issues()))
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.service._workers, [])

    def test_artifact_directory_is_bounded(self):
        with mock.patch.object(pp, "MAX_ARTIFACTS", 3):
            for n in range(5):
                self.assertIsNotNone(self._run(_issues(), call_id=f"b{n}"))
            before = sorted(p.name for p in (self.tmp / pp.ARTIFACT_DIR).glob("*.json"))
            self.assertEqual(len(before), 3)
            # A no-op projection (saved_bytes < MIN_SAVED_BYTES) must never evict older valid archives.
            self.client.omit = ("links_and_media",)
            tiny_savings = json.dumps({
                "results": [{"url": f"https://example.com/{n}", "title": f"T{n}", "content": "c" * 800,
                             "images": []} for n in range(6)]
            })
            self.assertIsNone(self._run(tiny_savings, tool="web_extract", call_id="noop"))
            after = sorted(p.name for p in (self.tmp / pp.ARTIFACT_DIR).glob("*.json"))
            self.assertEqual(after, before)

    def test_projection_one_jev_call_per_intent(self):
        self.projector.capture_intent(user_message="Which open issues mention login?", **SCOPE)
        for n in range(5):
            self.projector.on_tool_start(tool_name="mcp_github_list_issues", args={"page": n},
                                         turn_id="turn-1", tool_call_id=f"c{n}", **SCOPE)
        self._settle()
        for n in range(5):
            out = self.projector.transform_tool_result(
                tool_name="mcp_github_list_issues", args={"page": n}, result=_issues(), turn_id="turn-1",
                tool_call_id=f"c{n}", status="ok", **SCOPE)
            self.assertIsNotNone(out, n)
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(self.service.stats()["submitted"], 1)

    def test_projection_prewarm_after_eligible_turn(self):
        # No eligible tool yet: a turn's intent alone never calls Jev.
        self.projector.capture_intent(user_message="Which open issues mention login?", **SCOPE)
        self._settle()
        self.assertEqual(self.client.calls, [])
        self.assertIsNotNone(self._run(_issues(), capture=False))
        self.assertEqual(len(self.client.calls), 1)
        # The next turn starts one combined decision for every schema before any tool runs.
        self.projector.capture_intent(user_message="Which open issues mention logout?", **SCOPE)
        self._settle()
        self.assertEqual(len(self.client.calls), 2)
        state, questions = self.client.calls[1]
        self.assertEqual(state["schema_version"], pp.PREWARM)
        self.assertEqual(set(questions), set(state["field_groups"]))
        self.assertEqual(len(questions), 10)
        self.assertTrue(all(name.startswith(("g_", "s_")) for name in questions))
        out = self._run(_issues(), call_id="c2", turn_id="turn-2", capture=False)
        self.assertEqual(json.loads(out)[pp.ANNOTATION]["omitted_groups"], ["body", "reactions_and_meta"])
        self.assertEqual(len(self.client.calls), 2)
        # The countdown ends after three turns without an eligible tool.
        for n in range(4):
            self.projector.capture_intent(user_message=f"Unrelated question {n}", **SCOPE)
            self._settle()
        self.assertEqual(len(self.client.calls), 5)

    def test_projection_root_array_keeps_semantic_fields(self):
        self.client.omit = ("snippets_and_content", "metadata")
        results = [{"url": f"https://example.com/{n}", "title": f"T{n}", "content": "c" * 200,
                    "metadata": {"raw": "m" * 600}} for n in range(10)]
        out = json.loads(self._run(json.dumps(results), tool="web_search"))
        self.assertIsInstance(out, list)
        self.assertEqual([set(r) for r in out], [{"url", "title", "content"}] * 10)
        self.client.omit = ("snippets_and_content",)
        self.assertIsNone(self._run(json.dumps(results), tool="web_search", call_id="c2",
                                    message="Which pages mention retention?"))

    def test_projection_repeat_call_bypasses(self):
        raw, args = _issues(), {"repo": SECRET_ARG}
        self.assertIsNotNone(self._run(raw, args=args, call_id="a1"))
        # The model asks again for exactly the same call: it gets the whole result.
        self.assertIsNone(self._run(raw, args=args, call_id="a2"))
        self.assertIsNone(self._run(raw, args=args, call_id="a3", turn_id="turn-2"))
        self.assertIsNotNone(self._run(raw, args={"repo": SECRET_ARG, "page": 2}, call_id="a4", turn_id="turn-2"))
        # Recovery covers the projecting turn and the next one only.
        self.assertIsNotNone(self._run(raw, args=args, call_id="a5", turn_id="turn-4"))


if __name__ == "__main__":
    unittest.main()
