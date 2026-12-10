"""Offline tests for opt-in predictive field projection and the async decision pool."""

from __future__ import annotations

import contextvars
import gc
import json
import os
import stat
import tempfile
import threading
import unittest
import weakref
from pathlib import Path
from unittest import mock

try:
    from agent import secret_scope as _hermes_secret_scope
except ModuleNotFoundError as exc:  # pragma: no cover -- runs in standalone checkouts without hermes-agent
    if exc.name not in {"agent", "agent.secret_scope"}:
        raise
    _hermes_secret_scope = None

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

    def test_submit_propagates_contextvars_and_isolates_later_mutations(self):
        secret_scope: contextvars.ContextVar[str | None] = contextvars.ContextVar("secret_scope", default=None)
        service = AsyncDecisionService(max_workers=2, max_pending=4)
        self.addCleanup(service.shutdown)
        gate_a = threading.Event()
        gate_b = threading.Event()
        self.addCleanup(gate_a.set)
        self.addCleanup(gate_b.set)

        token_a = secret_scope.set("profile-a")
        try:
            self.assertTrue(service.submit("a", lambda: (gate_a.wait(5), secret_scope.get())[1]))
        finally:
            secret_scope.reset(token_a)

        # Caller resets/mutates the ContextVar before worker A even runs; worker A must still see profile-a.
        token_b = secret_scope.set("profile-b")
        try:
            self.assertTrue(service.submit("b", lambda: (gate_b.wait(5), secret_scope.get())[1]))
        finally:
            secret_scope.reset(token_b)

        self.assertIsNone(secret_scope.get())
        gate_a.set()
        gate_b.set()
        self.assertEqual(service._entries["a"][0].result(timeout=5), "profile-a")
        self.assertEqual(service._entries["b"][0].result(timeout=5), "profile-b")
        self.assertEqual(service.peek_ready_or_status("a"), ("ready", "profile-a", {}))
        self.assertEqual(service.peek_ready_or_status("b"), ("ready", "profile-b", {}))

    def test_peek_ready_or_status_distinguishes_absent_pending_ready_error_and_expired(self):
        service = AsyncDecisionService(max_pending=4, ttl_seconds=60.0)
        self.addCleanup(service.shutdown)
        self.assertEqual(service.peek_ready_or_status("missing"), ("absent", None, None))

        gate = threading.Event()
        self.addCleanup(gate.set)
        self.assertTrue(service.submit("work", lambda: (gate.wait(5), "ok")[1], metadata={"k": "v"}))
        self.assertEqual(service.peek_ready_or_status("work"), ("pending", None, None))
        gate.set()
        service._entries["work"][0].result(timeout=5)
        self.assertEqual(service.peek_ready_or_status("work"), ("ready", "ok", {"k": "v"}))

        self.assertTrue(service.submit("boom", lambda: (_ for _ in ()).throw(RuntimeError("UnscopedSecretError"))))
        service._entries["boom"][0].exception(timeout=5)
        self.assertEqual(service.peek_ready_or_status("boom"), ("error", None, {}))
        self.assertEqual(service.peek_ready_or_status("boom"), ("absent", None, None))

        short_ttl = AsyncDecisionService(max_pending=2, ttl_seconds=0.05)
        self.addCleanup(short_ttl.shutdown)
        self.assertTrue(short_ttl.submit("old", lambda: "stale"))
        short_ttl._entries["old"][0].result(timeout=5)
        with short_ttl._lock:
            fut, at, meta = short_ttl._entries["old"]
            short_ttl._entries["old"] = (fut, at - 1.0, meta)
        self.assertEqual(short_ttl.peek_ready_or_status("old"), ("expired", None, None))

    def test_worker_releases_captured_context_when_idle(self):
        class _ScopePayload:
            pass

        scope_var: contextvars.ContextVar[_ScopePayload | None] = contextvars.ContextVar(
            "scope_payload", default=None
        )
        service = AsyncDecisionService(max_workers=1, max_pending=2)
        self.addCleanup(service.shutdown)

        payload = _ScopePayload()
        ref = weakref.ref(payload)
        token = scope_var.set(payload)
        try:
            self.assertTrue(service.submit("k1", lambda: scope_var.get() is not None))
        finally:
            scope_var.reset(token)
        del payload

        self.assertEqual(service._entries["k1"][0].result(timeout=5), True)
        self.assertEqual(service.pop_ready("k1"), (True, {}))
        # Wait briefly for the worker thread's finally block to drop local frame refs and return to queue.get().
        for _ in range(50):
            gc.collect()
            if ref() is None:
                break
            threading.Event().wait(0.01)
        self.assertIsNone(ref())


@unittest.skipIf(_hermes_secret_scope is None, "Requires native hermes-agent secret_scope on PYTHONPATH")
class MultiplexSecretScopeContractTests(unittest.TestCase):
    def setUp(self):
        self._was_multiplex = _hermes_secret_scope.is_multiplex_active()
        _hermes_secret_scope.set_multiplex_active(True)
        self.addCleanup(_hermes_secret_scope.set_multiplex_active, self._was_multiplex)
        self.service = AsyncDecisionService(max_workers=2, max_pending=4)
        self.addCleanup(self.service.shutdown)

    def test_propagates_distinct_profile_secret_scopes_into_persistent_workers(self):
        tok_a = _hermes_secret_scope.set_secret_scope({"OPENROUTER_API_KEY": "synthetic-profile-a"})
        try:
            self.assertTrue(
                self.service.submit("profile-a", lambda: _hermes_secret_scope.get_secret("OPENROUTER_API_KEY"))
            )
        finally:
            _hermes_secret_scope.reset_secret_scope(tok_a)

        tok_b = _hermes_secret_scope.set_secret_scope({"OPENROUTER_API_KEY": "synthetic-profile-b"})
        try:
            self.assertTrue(
                self.service.submit("profile-b", lambda: _hermes_secret_scope.get_secret("OPENROUTER_API_KEY"))
            )
        finally:
            _hermes_secret_scope.reset_secret_scope(tok_b)

        self.assertEqual(self.service._entries["profile-a"][0].result(timeout=5), "synthetic-profile-a")
        self.assertEqual(self.service._entries["profile-b"][0].result(timeout=5), "synthetic-profile-b")
        self.assertEqual(self.service.peek_ready_or_status("profile-a")[0], "ready")
        self.assertEqual(self.service.peek_ready_or_status("profile-b")[0], "ready")
        self.assertEqual(self.service.stats()["errors"], 0)

    def test_unscoped_multiplex_call_fails_closed_as_miss_error(self):
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)
        tmp = Path(tempfile.mkdtemp(prefix="switchyard-multiplex-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))

        def scoped_client_factory():
            _hermes_secret_scope.get_secret("OPENROUTER_API_KEY")
            return FakeClient()

        projector = pp.PredictiveProjector(scoped_client_factory, service=self.service, data_dir=lambda: tmp)
        projector.capture_intent(user_message="List the top 5 release titles and URLs", **SCOPE)
        projector.on_tool_start(
            tool_name="web_search", args={"query": "q"}, turn_id="t1", tool_call_id="c1", **SCOPE
        )
        for fut, _, _ in list(self.service._entries.values()):
            fut.exception(timeout=5)

        payload = json.dumps({
            "success": True,
            "data": {
                "web": [
                    {"title": f"T{n}", "url": f"https://example.com/{n}", "description": "d" * 600}
                    for n in range(10)
                ]
            },
        })
        self.assertIsNone(
            projector.transform_tool_result(
                tool_name="web_search", args={"query": "q"}, result=payload,
                turn_id="t1", tool_call_id="c1", status="ok", **SCOPE,
            )
        )
        self.assertEqual(projector.status()["jev_errors"], 1)
        records = pp.read_projection_history(data_dir=tmp)
        self.assertEqual([r["outcome"] for r in records], ["miss_error"])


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
                     "mcp__search__upload_file", "mcp__firecrawl__delete_crawl",
                     "mcp__notion__update_page", "mcp__docs__fetch_and_save",
                     "mcp__custom__create_extract", "mcp__git__fetch",
                     "mcp__vault__fetch_secret", "mcp__db__fetch_rows"):
            self.assertIsNone(pp.schema_for_tool(name), name)
        self.assertEqual(pp.schema_for_tool("mcp__github__list_issues"), "github_items_v1")
        self.assertEqual(pp.schema_for_tool("mcp__github__get_pull_request"), "github_items_v1")
        self.assertEqual(pp.schema_for_tool("mcp__linear__list_issues"), "search_results_v1")
        self.assertEqual(pp.schema_for_tool("mcp__notion__search_pages"), "search_results_v1")
        self.assertEqual(pp.schema_for_tool("mcp__docs__lookup_reference"), "search_results_v1")
        self.assertEqual(pp.schema_for_tool("web_extract"), "web_extract_v1")
        self.assertEqual(pp.schema_for_tool("fetch_url"), "web_extract_v1")
        self.assertEqual(pp.schema_for_tool("mcp__fetch__fetch"), "web_extract_v1")
        self.assertEqual(pp.schema_for_tool("mcp__context7__get_library_docs"), "web_extract_v1")
        self.assertEqual(pp.schema_for_tool("mcp__firecrawl__scrape"), "web_extract_v1")
        self.assertEqual(pp.schema_for_tool("mcp__exa__get_contents"), "web_extract_v1")
        self.assertEqual(pp.schema_for_tool("mcp__notion__fetch_page"), "web_extract_v1")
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
        nav_block = "\n".join(
            [
                "[Home](https://example.com/)",
                "[Docs](https://example.com/docs)",
                "[Pricing](https://example.com/pricing)",
                "[Blog](https://example.com/blog)",
                "[Status](https://example.com/status)",
                "Home | Docs | API | Pricing | Blog | Sign in",
                "We use cookies to personalize content and ads. Accept all cookies or manage cookie preferences.",
                "[IMAGE: decorative hero banner]",
            ]
        )
        shared_banner = "Enterprise banner text repeated verbatim across every single extracted documentation page."
        code_sample = "```python\n# Accept all cookies inside a code block must stay verbatim!\nprint('keep me')\n```"
        prose = (
            "# Installation Guide\n\n"
            "The cookie policy changed on Tuesday.\n\n"
            "```inline``` does not start a fenced code block.\n\n"
            "## Related Resources\n"
            "- [API Reference](https://example.com/api)\n"
            "- [Security Guide](https://example.com/security)\n"
            "- [Release Notes](https://example.com/releases)\n"
            "- [Migration Checklist](https://example.com/migrate)\n\n"
            "Run the installer and verify the SHA256 digest before enabling the service.\n"
            + ("Detailed deployment instruction paragraph. " * 15)
        )
        shared_warning = "WARNING: Back up your cluster state and verify SHA256 before running this migration."
        trailing_refs = (
            "## Further Reading\n"
            "- [FAQ](https://example.com/faq)\n"
            "- [Changelog](https://example.com/changelog)\n"
            "- [Support](https://example.com/support)\n"
            "- [Glossary](https://example.com/glossary)"
        )
        footer = "Copyright 2026 Example Corp. All rights reserved.\nSubscribe to our newsletter for product updates."
        page_md = f"{nav_block}\n\n\n\n{shared_banner}\n\n{prose}\n\n{code_sample}\n\n{shared_warning}\n\n{trailing_refs}\n\n{footer}"
        results = [
            {
                "url": f"https://example.com/p/{n}",
                "title": f"Guide {n}",
                "status_code": 200,
                "content": page_md,
                "markdown": page_md,
                "raw_content": "<html><body>" + ("<div>raw markup</div>" * 120) + "</body></html>",
                "metadata": {"headers": {"x-trace": "t" * 200}},
            }
            for n in range(2)
        ]
        raw = json.dumps({"results": results})
        # Without links_and_media omitted, standalone images stay intact; status_code always stays intact.
        self.client.omit = ("raw_and_html", "page_chrome", "metadata")
        out = json.loads(self._run(raw, message="Summarize the installation steps", tool="web_extract"))
        self.assertEqual(out[pp.ANNOTATION]["schema"], "web_extract_v1")
        self.assertGreaterEqual(out[pp.ANNOTATION]["saved_bytes"], pp.MIN_SAVED_BYTES)
        self.assertEqual(Path(out[pp.ANNOTATION]["archive_path"]).read_text(encoding="utf-8"), raw)
        for rec in out["results"]:
            self.assertEqual(rec["status_code"], 200)
            self.assertNotIn("raw_content", rec)
            self.assertNotIn("metadata", rec)
            self.assertEqual(rec["content"], rec["markdown"])
            text = rec["content"]
            self.assertIn("# Installation Guide", text)
            self.assertIn("The cookie policy changed on Tuesday.", text)
            self.assertIn("[Migration Checklist](https://example.com/migrate)", text)
            self.assertIn("[Glossary](https://example.com/glossary)", text)
            self.assertIn(shared_warning, text)
            self.assertIn(shared_banner, text)
            self.assertIn("[IMAGE: decorative hero banner]", text)
            self.assertIn("```inline``` does not start a fenced code block.", text)
            self.assertIn("Accept all cookies inside a code block must stay verbatim!", text)
            self.assertIn("print('keep me')", text)
            self.assertNotIn("We use cookies to personalize", text)
            self.assertNotIn("Home | Docs | API | Pricing", text)
            self.assertNotIn("[Pricing](https://example.com/pricing)", text)
            self.assertNotIn("All rights reserved", text)

        # When links_and_media is also omitted, header/footer standalone images are stripped too.
        self.client.omit = ("raw_and_html", "page_chrome", "links_and_media", "metadata")
        out_no_img = json.loads(
            self._run(
                raw,
                message="Summarize the installation steps without media",
                tool="web_extract",
                call_id="c_noimg",
            )
        )
        for rec in out_no_img["results"]:
            self.assertEqual(rec["status_code"], 200)
            self.assertNotIn("[IMAGE: decorative hero banner]", rec["content"])

        # Chrome-only content stub + substantive raw_content must never drop both copies.
        chrome_stub_raw = json.dumps(
            {
                "url": "https://docs.example.com/fallback",
                "title": "Fallback",
                "content": "We use cookies to personalize content. Accept all cookies.",
                "raw_content": "Substantive raw body " * 250,
                "metadata": {"trace": "x" * 2000},
            }
        )
        stub_out = json.loads(
            self._run(
                chrome_stub_raw,
                message="Read the fallback documentation",
                tool="mcp__firecrawl__scrape",
                call_id="c_stub",
            )
        )
        self.assertIn("raw_content", stub_out)
        self.assertNotIn("metadata", stub_out)
        self.assertNotIn("raw_and_html", stub_out[pp.ANNOTATION]["omitted_groups"])

        # Chrome-only page with NO raw fallback retains original text and omits page_chrome from omitted_groups.
        chrome_only_raw = json.dumps(
            {
                "url": "https://docs.example.com/only-chrome",
                "title": "Banner",
                "content": "We use cookies to personalize content. Accept all cookies.",
                "metadata": {"trace": "x" * 5000},
            }
        )
        chrome_only_out = json.loads(
            self._run(
                chrome_only_raw,
                message="Read the banner page",
                tool="mcp__firecrawl__scrape",
                call_id="c_only_chrome",
            )
        )
        self.assertIn("We use cookies", chrome_only_out["content"])
        self.assertNotIn("page_chrome", chrome_only_out[pp.ANNOTATION]["omitted_groups"])
        self.assertIn("metadata", chrome_only_out[pp.ANNOTATION]["omitted_groups"])

        # Single-page MCP doc fetch (sole raw_content preserved and omitted_groups stays truthful).
        sole_raw = json.dumps(
            {
                "url": "https://docs.example.com/api",
                "title": "API",
                "raw_content": "Sole readable body " * 250,
                "metadata": {"trace": "x" * 2000},
            }
        )
        single_out = json.loads(
            self._run(sole_raw, message="Check the API signature", tool="mcp__context7__get_library_docs", call_id="c_doc")
        )
        self.assertIn("raw_content", single_out)
        self.assertNotIn("metadata", single_out)
        self.assertEqual(single_out[pp.ANNOTATION]["schema"], "web_extract_v1")
        self.assertNotIn("raw_and_html", single_out[pp.ANNOTATION]["omitted_groups"])
        self.assertIn("metadata", single_out[pp.ANNOTATION]["omitted_groups"])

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
            scope = self.projector._scope(SCOPE["session_id"], SCOPE["task_id"])
            intent_hash = self.projector._intent(scope)[1]
            pending_future = self.service._entries[(scope, intent_hash, pp.PREWARM)][0]
            self.assertFalse(pending_future.done())
            self.assertIsNone(self.projector.transform_tool_result(
                tool_name="mcp_github_list_issues", result=_issues(), turn_id="t1", tool_call_id="slow",
                status="ok", **SCOPE))
            self.assertFalse(pending_future.done())
        self.assertEqual(pp.read_projection_history(data_dir=self.tmp)[-1]["outcome"], "miss_not_ready")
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
        self.assertEqual(len(questions), 15)
        self.assertTrue(all(name.startswith(("g_", "s_", "w_")) for name in questions))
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

    def test_cross_turn_prewarm_and_repeat_bypass_survive_changing_task_ids(self):
        """Hermes v1.0.0 generates a fresh effective_task_id per turn while keeping session_id."""
        raw, args = _issues(), {"repo": SECRET_ARG}
        t1 = {"session_id": "s-uuid", "task_id": "task-uuid-1"}
        t2 = {"session_id": "s-uuid", "task_id": "task-uuid-2"}
        self.projector.capture_intent(user_message="Which open issues mention login?", **t1)
        self.projector.on_tool_start(tool_name="mcp_github_list_issues", args=args, turn_id="turn-1",
                                     tool_call_id="u1", **t1)
        self._settle()
        out1 = self.projector.transform_tool_result(
            tool_name="mcp_github_list_issues", args=args, result=raw, turn_id="turn-1",
            tool_call_id="u1", status="ok", **t1,
        )
        self.assertIsNotNone(out1)
        self.assertEqual(len(self.client.calls), 1)

        # Next turn uses a brand-new task_id UUID: pre-warm still fires during capture_intent!
        self.projector.capture_intent(user_message="Which open issues mention logout?", **t2)
        self._settle()
        self.assertEqual(len(self.client.calls), 2)
        self.assertEqual(self.client.calls[1][0]["schema_version"], pp.PREWARM)

        # Repeating the exact same tool call on the next turn bypasses projection despite the new task_id.
        self.projector.on_tool_start(tool_name="mcp_github_list_issues", args=args, turn_id="turn-2",
                                     tool_call_id="u2", **t2)
        self._settle()
        out2 = self.projector.transform_tool_result(
            tool_name="mcp_github_list_issues", args=args, result=raw, turn_id="turn-2",
            tool_call_id="u2", status="ok", **t2,
        )
        self.assertIsNone(out2)
        self.assertEqual(self.projector.status()["repeat_bypass"], 1)

        # A distinct call on turn 2 still projects using the pre-warmed policy with zero extra Jev calls.
        other_args = {"repo": SECRET_ARG, "page": 2}
        self.projector.on_tool_start(tool_name="mcp_github_list_issues", args=other_args, turn_id="turn-2",
                                     tool_call_id="u3", **t2)
        out3 = self.projector.transform_tool_result(
            tool_name="mcp_github_list_issues", args=other_args, result=raw, turn_id="turn-2",
            tool_call_id="u3", status="ok", **t2,
        )
        self.assertIsNotNone(out3)
        self.assertEqual(len(self.client.calls), 2)

    def test_repeat_bypass_ages_out_after_bypassed_next_turn(self):
        """A bypassed repeat on turn 2 advances turn aging so turn 3 projects again."""
        raw, args = _issues(), {"repo": SECRET_ARG}
        t1 = {"session_id": "s-age", "task_id": "uuid-1"}
        t2 = {"session_id": "s-age", "task_id": "uuid-2"}
        t3 = {"session_id": "s-age", "task_id": "uuid-3"}
        for ctx, turn, call_id, expected_projected in (
            (t1, "turn-1", "c1", True),
            (t2, "turn-2", "c2", False),
            (t3, "turn-3", "c3", True),
        ):
            self.projector.capture_intent(user_message="Which open issues mention login?", **ctx)
            self.projector.on_tool_start(tool_name="mcp_github_list_issues", args=args, turn_id=turn,
                                         tool_call_id=call_id, **ctx)
            self._settle()
            out = self.projector.transform_tool_result(
                tool_name="mcp_github_list_issues", args=args, result=raw, turn_id=turn,
                tool_call_id=call_id, status="ok", **ctx,
            )
            if expected_projected:
                self.assertIsNotNone(out, turn)
            else:
                self.assertIsNone(out, turn)

        # Intervening no-tool turns with distinct turn_id also age out repeat bypasses.
        self.projector.capture_intent(user_message="Which open issues mention login?", turn_id="turn-4", **t1)
        self.projector.capture_intent(user_message="Which open issues mention login?", turn_id="turn-5", **t2)
        self.projector.on_tool_start(tool_name="mcp_github_list_issues", args=args, turn_id="turn-5",
                                     tool_call_id="c5", **t2)
        self._settle()
        self.assertIsNotNone(
            self.projector.transform_tool_result(
                tool_name="mcp_github_list_issues", args=args, result=raw, turn_id="turn-5",
                tool_call_id="c5", status="ok", **t2,
            )
        )

    def test_max_intent_chars_4000_accepts_medium_long_prompt_and_tracks_over_limit(self):
        medium = "Which open issues mention login? " + ("details " * 320)  # ~2,593 chars (< 4,000)
        self.assertGreater(len(medium), 1600)
        self.assertLess(len(medium), pp.MAX_INTENT_CHARS)
        self.assertIsNotNone(self._run(_issues(), message=medium, call_id="med1"))

        too_long = "Which open issues mention login? " + ("details " * 550)  # > 4,000 chars
        self.assertGreater(len(too_long), pp.MAX_INTENT_CHARS)
        self.assertIsNone(self._run(_issues(), message=too_long, call_id="long1", turn_id="turn-long"))
        self.assertEqual(self.projector.status()["skipped_long_prompt"], 1)
        history = pp.read_projection_history(data_dir=self.tmp)
        self.assertEqual(history[-1]["outcome"], "skipped_long_prompt")
        raw_log = (self.tmp / pp.PROJECTION_HISTORY_FILENAME).read_text(encoding="utf-8")
        self.assertNotIn("details", raw_log)
        self.assertNotIn(SECRET_ARG, raw_log)

    def test_tail_snippets_compacts_lower_ranked_hits_and_preserves_top_four(self):
        boilerplate = "Cookie settings and privacy banner text repeated across every single search result page."
        web = [
            {
                "title": f"Result {n}",
                "url": f"https://example.com/r/{n}",
                "description": f"{boilerplate}\nUnique finding #{n}: " + ("context detail " * 35),
                "position": n + 1,
            }
            for n in range(10)
        ]
        raw = json.dumps({"success": True, "data": {"web": web, "query": "hermes"}, "elapsed": 1})
        self.client.omit = ("tail_snippets",)
        projected = self._run(raw, message="Summarize the top findings about Hermes", tool="web_search")
        self.assertIsNotNone(projected)
        data = json.loads(projected)
        note = data[pp.ANNOTATION]
        self.assertEqual(note["omitted_groups"], ["tail_snippets"])
        self.assertGreaterEqual(note["saved_bytes"], pp.MIN_SAVED_BYTES)
        out_web = data["data"]["web"]
        self.assertEqual(len(out_web), 10)
        for index in range(pp.TAIL_SNIPPET_KEEP_TOP):
            self.assertEqual(out_web[index]["description"], web[index]["description"])
        for index in range(pp.TAIL_SNIPPET_KEEP_TOP, 10):
            desc = out_web[index]["description"]
            self.assertNotIn(boilerplate, desc)
            self.assertLessEqual(len(desc), pp.TAIL_SNIPPET_MAX_CHARS)
            self.assertIn(f"Unique finding #{index}:", desc)
        self.assertEqual(Path(note["archive_path"]).read_text(encoding="utf-8"), raw)

        # When both snippets_and_content and tail_snippets are omitted, full drop supersedes tail compaction.
        self.client.omit = ("snippets_and_content", "tail_snippets")
        both = json.loads(self._run(raw, message="List only the URLs", tool="web_search", call_id="c_both"))
        self.assertEqual(both[pp.ANNOTATION]["omitted_groups"], ["snippets_and_content"])
        self.assertTrue(all("description" not in item for item in both["data"]["web"]))

        # Root JSON arrays never compact semantic tail_snippets because they carry no annotation.
        self.client.omit = ("tail_snippets",)
        self.assertIsNone(self._run(json.dumps(web), message="Compare rankings", tool="web_search", call_id="c_arr"))

        # A fact clipped from result #5 must NOT be added to seen_lines and dropped from result #6.
        shared_fact = "Critical CVE-2099-0001 remediation requires upgrading gateway-core to 4.2.1."
        seen_lines: set[str] = set()
        r5 = ("Lead summary line " * 18).strip() + "\n" + shared_fact
        r6 = shared_fact + "\nSecondary detail for result six."
        trimmed_5 = pp._trim_snippet_text(r5, seen_lines)
        trimmed_6 = pp._trim_snippet_text(r6, seen_lines)
        self.assertNotIn(shared_fact, trimmed_5)
        self.assertIn(shared_fact, trimmed_6)
        # Once preserved completely in result #6, a duplicate in result #7 IS deduplicated.
        trimmed_7 = pp._trim_snippet_text(shared_fact + "\nUnique note in result seven.", seen_lines)
        self.assertNotIn(shared_fact, trimmed_7)
        self.assertIn("Unique note in result seven.", trimmed_7)

    def test_untrusted_tool_result_envelope_unwraps_projects_and_rewraps(self):
        web = [{"title": f"T{n}", "url": f"https://example.com/{n}", "description": "w" * 600, "position": n + 1}
               for n in range(10)]
        inner = json.dumps({"success": True, "data": {"web": web}})
        wrapped = f'<untrusted_tool_result source="web_search">\n{inner}\n</untrusted_tool_result>'
        self.client.omit = ("snippets_and_content",)
        out = self._run(wrapped, tool="web_search")
        self.assertIsNotNone(out)
        self.assertTrue(out.startswith('<untrusted_tool_result source="web_search">\n'))
        self.assertTrue(out.endswith("\n</untrusted_tool_result>"))
        prefix, body, suffix = pp._unwrap_tool_envelope(out)
        self.assertEqual(prefix, '<untrusted_tool_result source="web_search">\n')
        self.assertEqual(suffix, "\n</untrusted_tool_result>")
        parsed = json.loads(body)
        self.assertEqual(parsed[pp.ANNOTATION]["omitted_groups"], ["snippets_and_content"])
        self.assertEqual(Path(parsed[pp.ANNOTATION]["archive_path"]).read_text(encoding="utf-8"), wrapped)

        # Adversarial non-JSON lines starting with "[" inside an untrusted tag must fail fast in O(n).
        import time

        adversarial = '<untrusted_tool_result source="web_search">\n' + ("[non-json line\n" * 15_000) + "</untrusted_tool_result>"
        start = time.perf_counter()
        self.assertEqual(pp._unwrap_tool_envelope(adversarial), ("", adversarial, ""))
        self.assertLess(time.perf_counter() - start, 0.5)

    def test_projection_history_stats_symlink_safety_and_cli_status(self):
        import argparse
        import io
        from contextlib import redirect_stdout
        import hermes_switchyard
        from hermes_switchyard import receipt_state

        raw = _issues()
        self.assertIsNotNone(self._run(raw, call_id="h1"))
        self.client.omit = ()
        self.assertIsNone(self._run(raw, message="Keep every single field for review", call_id="h2"))
        self.assertIsNone(self._run(json.dumps({"items": [{"number": 1, "title": "tiny"}]}), call_id="h3"))

        history_file = self.tmp / pp.PROJECTION_HISTORY_FILENAME
        self.assertTrue(history_file.is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(history_file.stat().st_mode), 0o600)
        stats = pp.projection_stats(data_dir=self.tmp)
        self.assertEqual(stats["records"], 3)
        self.assertEqual(stats["projected"], 1)
        self.assertEqual(stats["by_outcome"]["policy_retain"], 1)
        self.assertEqual(stats["by_outcome"]["skipped_small"], 1)
        self.assertGreaterEqual(stats["saved_bytes_total"], pp.MIN_SAVED_BYTES)
        self.assertIn("mcp_github_list_issues", stats["by_tool"])

        # CLI status surfaces retained_history and host_context_engine / active_in_host.
        with (mock.patch.object(receipt_state, "_plugin_data_dir", return_value=self.tmp),
              mock.patch.dict(
                  hermes_switchyard._RUNTIME_STATUS,
                  {
                      "predictive_field_projection": self.projector.status(),
                      "cache_locked_compaction": {
                          "enabled": True,
                          "registered": True,
                          "engine_name": "switchyard-cache-locked",
                      },
                  },
              ),
              mock.patch.object(hermes_switchyard, "_active_host_context_engine", return_value="switchyard-cache-locked")):
            parser = argparse.ArgumentParser()
            hermes_switchyard._setup_cli(parser)
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = hermes_switchyard._cli_handler(parser.parse_args(["status", "--json"]))
            self.assertEqual(code, 0)
            status_payload = json.loads(buf.getvalue())
            self.assertEqual(status_payload["predictive_field_projection"]["retained_history"]["projected"], 1)
            self.assertEqual(status_payload["cache_locked_compaction"]["host_context_engine"], "switchyard-cache-locked")
            self.assertIs(status_payload["cache_locked_compaction"]["active_in_host"], True)

            with mock.patch.object(hermes_switchyard, "_active_host_context_engine", return_value="compressor"):
                buf_inactive = io.StringIO()
                with redirect_stdout(buf_inactive):
                    code_inactive = hermes_switchyard._cli_handler(parser.parse_args(["status", "--json"]))
                self.assertEqual(code_inactive, 0)
                inactive_payload = json.loads(buf_inactive.getvalue())
                self.assertEqual(inactive_payload["cache_locked_compaction"]["host_context_engine"], "compressor")
                self.assertIs(inactive_payload["cache_locked_compaction"]["active_in_host"], False)

            with mock.patch.dict(
                hermes_switchyard._RUNTIME_STATUS,
                {
                    "cache_locked_compaction": {
                        "enabled": True,
                        "registered": False,
                        "engine_name": "switchyard-cache-locked",
                    },
                },
            ):
                buf_unreg = io.StringIO()
                with redirect_stdout(buf_unreg):
                    code_unreg = hermes_switchyard._cli_handler(parser.parse_args(["status", "--json"]))
                self.assertEqual(code_unreg, 0)
                self.assertIs(json.loads(buf_unreg.getvalue())["cache_locked_compaction"]["active_in_host"], False)

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                code2 = hermes_switchyard._cli_handler(parser.parse_args(["stats", "--json"]))
            self.assertEqual(code2, 0)
            stats_payload = json.loads(buf2.getvalue())
            self.assertEqual(stats_payload["field_projection"]["projected"], 1)

        # Symlink history path must be ignored on read and rejected on write.
        if os.name != "nt":
            sym_dir = self.tmp / "sym"
            sym_dir.mkdir()
            target = self.tmp / "outside.jsonl"
            target.write_text("secret-marker\n", encoding="utf-8")
            (sym_dir / pp.PROJECTION_HISTORY_FILENAME).symlink_to(target)
            rec = pp.build_projection_record(
                tool_name="web_search", schema_version="search_results_v1", outcome="projected",
                raw_bytes=5000, saved_bytes=1000, omitted_groups=["tail_snippets"],
            )
            self.assertFalse(pp.append_projection_record(rec, data_dir=sym_dir))
            self.assertEqual(pp.read_projection_history(data_dir=sym_dir), [])

        # Byte-cap compaction trims to <= 7/8 of max_bytes so subsequent writes append without thrashing.
        cap_dir = self.tmp / "cap"
        cap_dir.mkdir()
        sample = pp.build_projection_record(
            tool_name="web_search", schema_version="search_results_v1", outcome="projected",
            raw_bytes=6000, saved_bytes=1200, omitted_groups=["tail_snippets"],
            session_id="s1", turn_id="t0",
        )
        one_line = len(json.dumps(sample, ensure_ascii=True, sort_keys=True, separators=(",", ":"))) + 1
        max_bytes = one_line * 8
        for idx in range(9):
            rec = pp.build_projection_record(
                tool_name="web_search", schema_version="search_results_v1", outcome="projected",
                raw_bytes=6000, saved_bytes=1200, omitted_groups=["tail_snippets"],
                session_id="s1", turn_id=f"t{idx}",
            )
            self.assertTrue(pp.append_projection_record(rec, data_dir=cap_dir, max_bytes=max_bytes))
        self.assertLessEqual((cap_dir / pp.PROJECTION_HISTORY_FILENAME).stat().st_size, max_bytes - max_bytes // 8)
        with mock.patch.object(pp.receipt_history, "_write_lines", side_effect=AssertionError("unexpected rewrite")):
            rec_next = pp.build_projection_record(
                tool_name="web_search", schema_version="search_results_v1", outcome="projected",
                raw_bytes=6000, saved_bytes=1200, omitted_groups=["tail_snippets"],
                session_id="s1", turn_id="t9",
            )
            self.assertTrue(pp.append_projection_record(rec_next, data_dir=cap_dir, max_bytes=max_bytes))

        # Unhashable schema_version / outcome in retained history must be skipped without crashing readers.
        bad_dir = self.tmp / "unhashable"
        bad_dir.mkdir()
        valid_rec = pp.build_projection_record(
            tool_name="web_search", schema_version="search_results_v1", outcome="projected",
            raw_bytes=6000, saved_bytes=1200, omitted_groups=["tail_snippets"],
        )
        bad_schema = dict(valid_rec, schema_version=[])
        bad_outcome = dict(valid_rec, outcome={})
        self.assertFalse(pp.validate_projection_record(bad_schema))
        self.assertFalse(pp.validate_projection_record(bad_outcome))
        (bad_dir / pp.PROJECTION_HISTORY_FILENAME).write_text(
            "\n".join(
                [
                    "[" * 1200 + "0" + "]" * 1200,
                    *(json.dumps(item) for item in (bad_schema, bad_outcome, valid_rec)),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        reloaded = pp.read_projection_history(data_dir=bad_dir)
        self.assertEqual(len(reloaded), 1)
        self.assertEqual(reloaded[0]["outcome"], "projected")
        # Invalid supplied session_id must return [] rather than dropping the filter.
        self.assertEqual(pp.read_projection_history(data_dir=bad_dir, session_id="bad session id"), [])

    def test_active_host_context_engine_is_strictly_read_only(self):
        import hermes_switchyard

        empty_home = self.tmp / "empty-hermes-home"
        empty_home.mkdir()
        cfg = empty_home / "config.yaml"
        real_host_attr = hermes_switchyard.host_attr

        def fake_host_attr(module: str, attr: str):
            if (module, attr) == ("hermes_cli.config", "get_config_path"):
                return lambda: cfg
            return real_host_attr(module, attr)

        with mock.patch.object(hermes_switchyard, "host_attr", side_effect=fake_host_attr):
            self.assertEqual(hermes_switchyard._active_host_context_engine(), "compressor")
            self.assertEqual(list(empty_home.iterdir()), [])

            yaml_available = callable(real_host_attr("hermes_cli.config", "fast_safe_load"))
            if not yaml_available:
                try:
                    import yaml  # noqa: F401

                    yaml_available = True
                except ImportError:
                    yaml_available = False
            if not yaml_available:
                self.skipTest("Neither hermes_cli.config.fast_safe_load nor PyYAML is available")

            cfg.write_text("context:\n  engine: switchyard-cache-locked\n", encoding="utf-8")
            self.assertEqual(hermes_switchyard._active_host_context_engine(), "switchyard-cache-locked")

            cfg.write_text("context: [invalid: yaml\n", encoding="utf-8")
            self.assertIsNone(hermes_switchyard._active_host_context_engine())
            self.assertEqual(sorted(p.name for p in empty_home.iterdir()), ["config.yaml"])

    def test_client_factory_error_increments_jev_errors_and_logs_miss_error_for_parallel_calls(self):
        fail_state = {"fail": True}
        secret_detail = "private-detail-do-not-log"
        fail_gate = threading.Event()
        self.addCleanup(fail_gate.set)

        def flaky_factory():
            if fail_state["fail"]:
                fail_gate.wait(5)
                raise RuntimeError(f"UnscopedSecretError: {secret_detail}")
            return self.client

        projector = pp.PredictiveProjector(flaky_factory, service=self.service, data_dir=lambda: self.tmp)
        projector.capture_intent(user_message="List the top 5 release titles and URLs", **SCOPE)
        projector.on_tool_start(tool_name="web_search", args={"query": "q1"}, turn_id="t1", tool_call_id="c1", **SCOPE)
        projector.on_tool_start(tool_name="web_search", args={"query": "q2"}, turn_id="t1", tool_call_id="c2", **SCOPE)
        fail_gate.set()
        self._settle()

        payload = json.dumps({
            "success": True,
            "data": {
                "web": [
                    {"title": f"T{n}", "url": f"https://example.com/{n}", "description": "d" * 600}
                    for n in range(10)
                ]
            },
        })
        with self.assertLogs(pp.logger, level="WARNING") as captured:
            projector._last_error_warn_at = 0.0
            projector._warn_worker_error(RuntimeError(secret_detail))
        self.assertTrue(any("RuntimeError" in line for line in captured.output))
        self.assertFalse(any(secret_detail in line for line in captured.output))

        self.assertIsNone(
            projector.transform_tool_result(
                tool_name="web_search", args={"query": "q1"}, result=payload,
                turn_id="t1", tool_call_id="c1", status="ok", **SCOPE,
            )
        )
        self.assertIsNone(
            projector.transform_tool_result(
                tool_name="web_search", args={"query": "q2"}, result=payload,
                turn_id="t1", tool_call_id="c2", status="ok", **SCOPE,
            )
        )
        self.assertEqual(projector.status()["jev_errors"], 1)
        self.assertEqual(projector.status()["misses"], 2)
        records = pp.read_projection_history(data_dir=self.tmp)
        self.assertEqual([r["outcome"] for r in records], ["miss_error", "miss_error"])

        # Recovery on a subsequent turn once the factory succeeds again.
        fail_state["fail"] = False
        self.client.omit = ("snippets_and_content",)
        projector.capture_intent(user_message="List the top 5 release titles and URLs", **SCOPE)
        projector.on_tool_start(tool_name="web_search", args={"query": "q3"}, turn_id="t2", tool_call_id="c3", **SCOPE)
        self._settle()
        out = projector.transform_tool_result(
            tool_name="web_search", args={"query": "q3"}, result=payload,
            turn_id="t2", tool_call_id="c3", status="ok", **SCOPE,
        )
        self.assertIsNotNone(out)
        self.assertEqual(pp.read_projection_history(data_dir=self.tmp)[-1]["outcome"], "projected")

    def test_same_turn_web_search_prewarms_web_extract_in_one_jev_call(self):
        self.client.omit = ("snippets_and_content", "page_chrome")
        search_payload = json.dumps({
            "success": True,
            "data": {
                "web": [
                    {"title": f"T{n}", "url": f"https://example.com/{n}", "description": "s" * 600}
                    for n in range(10)
                ]
            },
        })
        extract_chrome = (
            "[Skip to content](https://example.com/releases#start-of-content)\n\n"
            "You signed in with another tab or window. [Reload](https://example.com/releases) "
            "to refresh your session.You signed out in another tab or window. [Reload](https://example.com/releases) "
            "to refresh your session.You switched accounts on another tab or window. "
            "[Reload](https://example.com/releases) to refresh your session.\n\n"
            "{{ message }}\n\n"
            "## Repository navigation\n\n"
            "Open Releases and tags navigation\n\n"
        )
        extract_body = (
            "# Releases\n\n"
            "Release v1.0.0 adds structured projection and cache-locked compaction.\n\n"
            "If you see There was an error while loading. [Please reload this page](https://example.com/releases), "
            "clear the stale session cookie and retry.\n\n"
            "There was an error while loading. [Please reload this page](https://example.com/releases).\n\n"
            + ("Release notes paragraph with verified details. " * 100)
            + "\n\nThere was an error while loading. [Please reload this page](https://example.com/releases).\n\n"
            + "You can\u2019t perform that action at this time.\n"
            + "Copyright 2026 Example Corp. All rights reserved.\n"
            + "Subscribe to our newsletter for weekly release summaries.\n\n"
            + "──────── [TRUNCATED] ────────\n"
            + "Full text saved to: cache/example.md\n"
            + "─────────────────────────────"
        )
        extract_payload = json.dumps({
            "results": [
                {
                    "url": "https://example.com/releases",
                    "title": "Releases",
                    "content": extract_chrome + extract_body,
                    "error": None,
                }
            ]
        })

        self.projector.capture_intent(user_message="List top release URLs and summarize release highlights", **SCOPE)
        self.projector.on_tool_start(
            tool_name="web_search", args={"query": "releases"}, turn_id="t1", tool_call_id="s1", **SCOPE
        )
        self._settle()
        search_out = self.projector.transform_tool_result(
            tool_name="web_search", args={"query": "releases"}, result=search_payload,
            turn_id="t1", tool_call_id="s1", status="ok", **SCOPE,
        )
        self.assertIsNotNone(search_out)

        # Follow-up web_extract in the exact same turn hits the already-cached PREWARM policy with zero new Jev calls.
        self.projector.on_tool_start(
            tool_name="web_extract", args={"urls": ["https://example.com/releases"]},
            turn_id="t1", tool_call_id="e1", **SCOPE,
        )
        extract_out = self.projector.transform_tool_result(
            tool_name="web_extract", args={"urls": ["https://example.com/releases"]}, result=extract_payload,
            turn_id="t1", tool_call_id="e1", status="ok", **SCOPE,
        )
        self.assertIsNotNone(extract_out)
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(self.client.calls[0][0]["schema_version"], pp.PREWARM)
        parsed_extract = json.loads(extract_out)
        self.assertEqual(parsed_extract[pp.ANNOTATION]["schema"], "web_extract_v1")
        self.assertEqual(parsed_extract[pp.ANNOTATION]["omitted_groups"], ["page_chrome"])
        self.assertGreaterEqual(parsed_extract[pp.ANNOTATION]["saved_bytes"], pp.MIN_SAVED_BYTES)
        cleaned_content = parsed_extract["results"][0]["content"]
        self.assertNotIn("Skip to content", cleaned_content)
        self.assertNotIn("You signed in with another tab", cleaned_content)
        self.assertNotIn("{{ message }}", cleaned_content)
        self.assertNotIn("Repository navigation", cleaned_content)
        self.assertNotIn("\nThere was an error while loading. [Please reload this page]", cleaned_content)
        self.assertIn("clear the stale session cookie and retry.", cleaned_content)
        self.assertNotIn("perform that action at this time", cleaned_content)
        self.assertNotIn("All rights reserved", cleaned_content)
        self.assertIn("# Releases", cleaned_content)
        self.assertIn("Release v1.0.0 adds structured projection", cleaned_content)
        self.assertIn("──────── [TRUNCATED] ────────", cleaned_content)
        # Chrome-only page followed by a truncation notice collapses to empty so _project_records
        # retains the original text (including the truncation notice and saved-file path) when no raw_content exists.
        chrome_plus_trunc = (
            "We use cookies to personalize content. Accept all cookies.\n\n"
            "──────── [TRUNCATED] ────────\n"
            "Full text saved to: cache/stub.md\n"
            "─────────────────────────────"
        )
        self.assertEqual(pp._strip_page_chrome(chrome_plus_trunc), "")
        kept_records, kept_omitted = pp._project_records(
            [{"url": "https://example.com/stub", "title": "Stub", "content": chrome_plus_trunc}],
            "web_extract_v1",
            ["page_chrome"],
        )
        self.assertEqual(kept_omitted, [])
        self.assertIn("Full text saved to: cache/stub.md", kept_records[0]["content"])
        # Prose containing a nav link label or quoting a session error phrase is never stripped.
        prose_link = "[Skip to content](https://example.com) explains accessibility anchors (WCAG 2.4.1)."
        prose_quote = (
            "# Troubleshooting\n\n"
            "If the API returns \"You can\u2019t perform that action at this time\", refresh the token."
        )
        self.assertEqual(pp._strip_page_chrome(prose_link), prose_link)
        self.assertEqual(pp._strip_page_chrome(prose_quote), prose_quote)

    def test_low_savings_large_payload_records_skipped_low_savings_separately_from_skipped_small(self):
        # A large web_extract payload (>= min_bytes) whose chrome stripping yields less than
        # MIN_SAVED_BYTES net savings must record skipped_low_savings, not skipped_small.
        self.client.omit = ("page_chrome",)
        large_clean_doc = json.dumps({
            "results": [
                {
                    "url": "https://example.com/guide",
                    "title": "Guide",
                    "content": (
                        "Skip to content\n\n"
                        "# Guide\n\n"
                        + ("Important documentation paragraph that must remain intact.\n" * 120)
                    ),
                    "error": None,
                }
            ]
        })
        self.assertGreaterEqual(len(large_clean_doc.encode("utf-8")), self.projector.min_bytes)
        self.projector.capture_intent(user_message="Summarize the guide highlights", **SCOPE)
        self.projector.on_tool_start(
            tool_name="web_extract", args={"urls": ["https://example.com/guide"]},
            turn_id="t-low", tool_call_id="c-low", **SCOPE,
        )
        self._settle()
        out = self.projector.transform_tool_result(
            tool_name="web_extract", args={"urls": ["https://example.com/guide"]},
            result=large_clean_doc, turn_id="t-low", tool_call_id="c-low", status="ok", **SCOPE,
        )
        self.assertIsNone(out)
        # Also run a genuinely tiny payload (< min_bytes) to confirm skipped_small stays distinct.
        tiny_doc = json.dumps({"results": [{"url": "https://example.com/tiny", "title": "Tiny", "content": "Short"}]})
        self.assertLess(len(tiny_doc.encode("utf-8")), self.projector.min_bytes)
        self.assertIsNone(
            self.projector.transform_tool_result(
                tool_name="web_extract", args={"urls": ["https://example.com/tiny"]},
                result=tiny_doc, turn_id="t-low", tool_call_id="c-tiny", status="ok", **SCOPE,
            )
        )
        status = self.projector.status()
        self.assertEqual(status["skipped_low_savings"], 1)
        self.assertEqual(status["skipped_small"], 1)
        stats = pp.projection_stats(data_dir=self.tmp)
        self.assertEqual(stats["by_outcome"].get("skipped_low_savings"), 1)
        self.assertEqual(stats["by_outcome"].get("skipped_small"), 1)

    def test_strip_page_chrome_strips_unambiguous_github_blob_header_controls(self):
        blob_markdown = (
            "[Skip to content](https://example.com/org/repo/blob/main/README.md#start-of-content)\n\n"
            "{{ message }}\n\n"
            "## Repository navigation\n\n"
            "## Collapse file tree\n\n"
            "Search this repository(forward slash)` forward slash/`\n\n"
            "Copy path\n\n"
            "More file actions\n\n"
            "# README.md\n\n"
            "Project documentation body stays verbatim.\n"
        )
        cleaned = pp._strip_page_chrome(blob_markdown)
        self.assertNotIn("Collapse file tree", cleaned)
        self.assertNotIn("Search this repository(forward slash)", cleaned)
        self.assertNotIn("Copy path", cleaned)
        self.assertNotIn("More file actions", cleaned)
        self.assertIn("# README.md", cleaned)
        self.assertIn("Project documentation body stays verbatim.", cleaned)

        # Header-only controls like "Copy path" must NOT be stripped from article footers.
        article_ending_with_copy_path = (
            "# How to copy a file path\n\n"
            "Open the file menu and select:\n\n"
            "Copy path"
        )
        self.assertEqual(pp._strip_page_chrome(article_ending_with_copy_path), article_ending_with_copy_path)
        article_titled_collapse = (
            "# Collapse file tree\n\n"
            "Use the sidebar shortcut to toggle the file tree."
        )
        self.assertEqual(pp._strip_page_chrome(article_titled_collapse), article_titled_collapse)


if __name__ == "__main__":
    unittest.main()
