"""Dedicated offline regression suite for web_extract_v1 and MCP doc projection (#301)."""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path

from hermes_switchyard import egress_redaction, predictive_projection as pp
from hermes_switchyard.async_decisions import AsyncDecisionService

SCOPE = {"session_id": "s-proj-reg", "task_id": "t-proj-reg"}
TRUNCATION_TAIL = (
    "──────── [TRUNCATED] ────────\n"
    "Full text saved to: cache/docs-sdk.md\n"
    "─────────────────────────────"
)


class _StubDecisionClient:
    """Deterministic offline decision client that never touches the network."""

    def __init__(self, omit: tuple[str, ...] = ("page_chrome",), probability: float = 0.96) -> None:
        self.omit = omit
        self.probability = probability
        self.calls: list[tuple[dict[str, object], dict[str, object]]] = []

    def decide(
        self,
        state: dict[str, object],
        questions: dict[str, object],
        *,
        public_or_sanitized_data_ack: bool = True,
    ) -> dict[str, object]:
        self.calls.append((state, questions))
        answers: dict[str, object] = {}
        for name in questions:
            should_omit = any(name == gid or name.endswith("_" + gid) for gid in self.omit)
            choice = "omit" if should_omit else "retain"
            prob = self.probability if should_omit else 0.92
            rest = (1.0 - prob) / 2.0
            answers[name] = {
                "choice": choice,
                "confidence": prob,
                "probabilities": {
                    "retain": prob if choice == "retain" else rest,
                    "omit": prob if should_omit else rest,
                    "uncertain": rest,
                },
            }
        return {"answers": answers}

    def close(self) -> None:
        pass


def _dense_doc_body(*, section_count: int = 520, newline: str = "\n", trailing_nl: bool = False) -> str:
    """Build a synthetic >= 50 KB dense documentation page with zero chrome."""
    lines = [
        "# SDK Quick Start Reference",
        "",
        "Configure a client before its first request and verify transport timeouts.",
        "",
        "```python",
        'label = "Copy code"',
        'banner = "Accept all cookies"',
        "client.configure(label=label, banner=banner)",
        "```",
        "",
        "## Verify",
        "",
        "Select Copy code to copy the example, or use Skip to content to jump to headings.",
        "Open the file menu and choose Copy path when sharing a workspace location.",
        "",
        "WARNING: Back up cluster state and verify the SHA256 digest before enabling migrations.",
        "> [!WARNING] Never disable certificate verification on production endpoints.",
        "",
        "~~~bash",
        "# Accept all cookies inside a tilde code fence must remain verbatim.",
        "# Copyright 2026 Example Corp. All rights reserved.",
        "sdkctl verify --strict",
        "~~~",
        "",
        "````markdown",
        "```text",
        "Skip to content",
        "Home | Docs | API | Pricing | Blog",
        "──────── [TRUNCATED] ────────",
        "```",
        "````",
        "",
        "| Option | Default | Type | Purpose |",
        "| --- | --- | --- | --- |",
        "| timeout | 30 | int | Request deadline in seconds |",
        "| retries | 3 | int | Bounded retry attempts |",
        "",
    ]
    for idx in range(section_count):
        lines.append(
            f"Section {idx:03d}: Deterministic client configuration rule for pool worker {idx % 16} "
            "with bounded timeout, digest check, and explicit retry policy."
        )
    lines.extend(
        [
            "",
            "## Further Reading",
            "- [Configuration Reference](https://docs.example.com/config)",
            "- [Security Boundaries](https://docs.example.com/security)",
            "- [Troubleshooting Guide](https://docs.example.com/troubleshooting)",
            "- [Release Notes](https://docs.example.com/releases)",
        ]
    )
    body = newline.join(lines)
    if trailing_nl:
        body += newline
    return body


def _chrome_header_block(newline: str = "\n") -> str:
    """Build explicit leading chrome exceeding MIN_SAVED_BYTES on its own."""
    header_lines = [
        "[Skip to content](https://docs.example.com/sdk#main)",
        "[Home](https://docs.example.com/)",
        "[Docs](https://docs.example.com/docs)",
        "[SDK](https://docs.example.com/sdk)",
        "[API](https://docs.example.com/api)",
        "[Pricing](https://docs.example.com/pricing)",
        "[Status](https://docs.example.com/status)",
        "Home | Docs | SDK | API | Pricing | Blog | Sign in",
        "We use cookies to personalize content and measure traffic. Accept all cookies or manage cookie preferences.",
        (
            "You signed in with another tab or window. [Reload](https://docs.example.com/sdk) "
            "to refresh your session."
        ),
        "{{ message }}",
        "## Repository navigation",
        "## Collapse file tree",
        "Search this repository(forward slash)` forward slash/`",
        "Copy path",
        "More file actions",
    ]
    return newline.join(header_lines) + newline + newline


def _chrome_footer_block(newline: str = "\n") -> str:
    """Build explicit trailing footer chrome positioned above a truncation notice."""
    footer_lines = [
        "You can\u2019t perform that action at this time.",
        "Copyright 2026 Example Corp. All rights reserved.",
        "Subscribe to our newsletter for product release summaries.",
        "Share this article on social channels or follow us on community forums.",
    ]
    return newline.join(footer_lines)


class WebExtractProjectionRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)
        self.tmp = Path(tempfile.mkdtemp(prefix="switchyard-proj-reg-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.client = _StubDecisionClient()
        self.service = AsyncDecisionService()
        self.addCleanup(self.service.shutdown)
        self.projector = pp.PredictiveProjector(
            lambda: self.client,
            service=self.service,
            data_dir=lambda: self.tmp,
        )

    def _settle(self) -> None:
        for future, _, _ in list(self.service._entries.values()):
            if not future.cancelled():
                future.exception(timeout=5)

    def _run_tool(
        self,
        result: str,
        *,
        tool: str = "web_extract",
        message: str = "Summarize the SDK configuration and verification steps",
        args: dict[str, object] | None = None,
        call_id: str = "c1",
        turn_id: str = "turn-1",
    ) -> str | None:
        tool_args = {"urls": ["https://docs.example.com/sdk"], "secret_marker": "private-arg-marker"} if args is None else args
        self.projector.capture_intent(user_message=message, turn_id=turn_id, **SCOPE)
        self.projector.on_tool_start(
            tool_name=tool,
            args=tool_args,
            turn_id=turn_id,
            tool_call_id=call_id,
            **SCOPE,
        )
        self._settle()
        return self.projector.transform_tool_result(
            tool_name=tool,
            args=tool_args,
            result=result,
            turn_id=turn_id,
            tool_call_id=call_id,
            status="ok",
            **SCOPE,
        )

    def test_large_documentation_page_chrome_only_clears_savings_and_recovers_original(self) -> None:
        spa_stub = "There was an error while loading. [Please reload this page](https://docs.example.com/sdk)."
        body = _dense_doc_body(section_count=520)
        page_content = (
            _chrome_header_block()
            + body
            + "\n\n"
            + spa_stub
            + "\n\n"
            + _chrome_footer_block()
            + "\n\n"
            + TRUNCATION_TAIL
        )
        inner_json = json.dumps(
            {
                "results": [
                    {
                        "url": "https://docs.example.com/sdk",
                        "title": "SDK Quick Start Reference",
                        "status_code": 200,
                        "content": page_content,
                        "error": None,
                    }
                ]
            }
        )
        wrapped = f'<untrusted_tool_result source="web_extract">\n{inner_json}\n</untrusted_tool_result>'
        self.assertGreaterEqual(len(wrapped.encode("utf-8")), 50_000)

        self.client.omit = ("page_chrome",)
        args = {"urls": ["https://docs.example.com/sdk"], "token": "never-egress-arg"}
        projected = self._run_tool(wrapped, tool="web_extract", args=args, call_id="c-pos")
        self.assertIsNotNone(projected)
        assert projected is not None
        self.assertTrue(projected.startswith('<untrusted_tool_result source="web_extract">\n'))
        self.assertTrue(projected.endswith("\n</untrusted_tool_result>"))

        _, projected_body, _ = pp._unwrap_tool_envelope(projected)
        parsed = json.loads(projected_body)
        note = parsed[pp.ANNOTATION]
        self.assertEqual(note["schema"], "web_extract_v1")
        self.assertEqual(note["omitted_groups"], ["page_chrome"])
        self.assertGreaterEqual(note["saved_bytes"], pp.MIN_SAVED_BYTES)
        self.assertEqual(
            note["saved_bytes"],
            len(wrapped.encode("utf-8")) - len(projected.encode("utf-8")),
        )

        cleaned = parsed["results"][0]["content"]
        # Chrome removed
        self.assertNotIn("We use cookies to personalize content", cleaned)
        self.assertNotIn("Repository navigation", cleaned)
        self.assertNotIn("Collapse file tree", cleaned)
        self.assertNotIn("More file actions", cleaned)
        self.assertNotIn(spa_stub, cleaned)
        self.assertNotIn("Subscribe to our newsletter", cleaned)
        self.assertNotIn("perform that action at this time", cleaned)
        # Fenced code, instructional prose, warnings, table, reference list, and exact truncation tail preserved
        self.assertIn('label = "Copy code"', cleaned)
        self.assertIn('banner = "Accept all cookies"', cleaned)
        self.assertIn("# Accept all cookies inside a tilde code fence must remain verbatim.", cleaned)
        self.assertIn("# Copyright 2026 Example Corp. All rights reserved.", cleaned)
        self.assertIn("````markdown\n```text\nSkip to content", cleaned)
        self.assertIn("Select Copy code to copy the example", cleaned)
        self.assertIn("Open the file menu and choose Copy path", cleaned)
        self.assertIn("WARNING: Back up cluster state and verify the SHA256 digest", cleaned)
        self.assertIn("> [!WARNING] Never disable certificate verification", cleaned)
        self.assertIn("| timeout | 30 | int | Request deadline in seconds |", cleaned)
        self.assertIn("- [Release Notes](https://docs.example.com/releases)", cleaned)
        self.assertTrue(cleaned.endswith(TRUNCATION_TAIL))

        # Recovery path 1: private local archive matches full wrapped original verbatim
        archive = Path(note["archive_path"])
        self.assertEqual(archive.read_text(encoding="utf-8"), wrapped)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(archive.parent.stat().st_mode), 0o700)

        # Recovery path 2: exact repeat call bypasses projection and returns full original unmodified
        repeat_out = self._run_tool(wrapped, tool="web_extract", args=args, call_id="c-repeat")
        self.assertIsNone(repeat_out)
        outcomes = [rec["outcome"] for rec in pp.read_projection_history(data_dir=self.tmp)]
        self.assertEqual(outcomes, ["projected", "repeat_bypass"])

        # Zero tool-arg / tool-result egress to decision client
        sent = json.dumps(self.client.calls)
        for private_marker in ("never-egress-arg", "https://docs.example.com/sdk", "Section 000:", "Copy code"):
            self.assertNotIn(private_marker, sent)

    def test_large_dense_documentation_pages_stay_unchanged_without_archives(self) -> None:
        self.client.omit = ("page_chrome",)
        trunc_crlf = TRUNCATION_TAIL.replace("\n", "\r\n")
        cases = (
            ("dense_lf_no_trailing_nl", _dense_doc_body(section_count=520, newline="\n", trailing_nl=False)),
            ("dense_lf_trailing_nl", _dense_doc_body(section_count=520, newline="\n", trailing_nl=True)),
            ("dense_crlf_zero_chrome", _dense_doc_body(section_count=520, newline="\r\n", trailing_nl=True)),
            (
                "dense_lf_tight_truncation_tail",
                _dense_doc_body(section_count=520, newline="\n", trailing_nl=False) + "\n" + TRUNCATION_TAIL,
            ),
            (
                "dense_crlf_with_truncation_tail",
                _dense_doc_body(section_count=520, newline="\r\n", trailing_nl=False) + "\r\n\r\n" + trunc_crlf,
            ),
        )
        for idx, (label, content) in enumerate(cases):
            with self.subTest(label):
                case_dir = self.tmp / f"dense-{idx}"
                case_dir.mkdir()
                projector = pp.PredictiveProjector(
                    lambda: self.client,
                    service=self.service,
                    data_dir=lambda d=case_dir: d,
                )
                payload = json.dumps(
                    {
                        "results": [
                            {
                                "url": f"https://docs.example.com/dense/{idx}",
                                "title": f"Dense Guide {idx}",
                                "content": content,
                                "error": None,
                            }
                        ]
                    }
                )
                self.assertGreaterEqual(len(payload.encode("utf-8")), 50_000)
                self.assertEqual(pp._strip_page_chrome(content), content)

                args = {"urls": [f"https://docs.example.com/dense/{idx}"]}
                projector.capture_intent(
                    user_message=f"Summarize dense reference guide {idx}",
                    turn_id=f"turn-dense-{idx}",
                    **SCOPE,
                )
                projector.on_tool_start(
                    tool_name="web_extract",
                    args=args,
                    turn_id=f"turn-dense-{idx}",
                    tool_call_id=f"c-dense-{idx}",
                    **SCOPE,
                )
                self._settle()
                out = projector.transform_tool_result(
                    tool_name="web_extract",
                    args=args,
                    result=payload,
                    turn_id=f"turn-dense-{idx}",
                    tool_call_id=f"c-dense-{idx}",
                    status="ok",
                    **SCOPE,
                )
                self.assertIsNone(out)
                self.assertFalse((case_dir / pp.ARTIFACT_DIR).exists())
                history = pp.read_projection_history(data_dir=case_dir)
                self.assertEqual([rec["outcome"] for rec in history], ["policy_retain"])

    def test_crlf_page_with_small_chrome_does_not_inflate_savings_or_mutate_fenced_code(self) -> None:
        self.client.omit = ("page_chrome",)
        dense_crlf = _dense_doc_body(section_count=520, newline="\r\n", trailing_nl=True)
        # Only 19 bytes of leading chrome; stripping must NOT gain ~1 KB by converting CRLF to LF.
        small_chrome_crlf = "Skip to content\r\n\r\n" + dense_crlf
        cleaned_small = pp._strip_page_chrome(small_chrome_crlf)
        self.assertEqual(cleaned_small, dense_crlf)
        self.assertIn('```python\r\nlabel = "Copy code"\r\n', cleaned_small)

        small_payload = json.dumps(
            {
                "results": [
                    {
                        "url": "https://docs.example.com/crlf-small",
                        "title": "CRLF Small Chrome",
                        "content": small_chrome_crlf,
                    }
                ]
            }
        )
        self.assertGreaterEqual(len(small_payload.encode("utf-8")), 50_000)
        self.assertIsNone(
            self._run_tool(
                small_payload,
                tool="web_extract",
                args={"urls": ["https://docs.example.com/crlf-small"]},
                call_id="c-crlf-small",
            )
        )
        self.assertEqual(
            [rec["outcome"] for rec in pp.read_projection_history(data_dir=self.tmp)],
            ["skipped_low_savings"],
        )
        art_dir = self.tmp / pp.ARTIFACT_DIR
        self.assertEqual(list(art_dir.glob("*.json")) if art_dir.exists() else [], [])

        # Genuine CRLF chrome (> MIN_SAVED_BYTES) still projects while preserving CRLF in body/code/tail.
        trunc_crlf = TRUNCATION_TAIL.replace("\n", "\r\n")
        large_chrome_crlf = (
            _chrome_header_block(newline="\r\n")
            + dense_crlf
            + "\r\n"
            + _chrome_footer_block(newline="\r\n")
            + "\r\n\r\n"
            + trunc_crlf
        )
        large_payload = json.dumps(
            {
                "results": [
                    {
                        "url": "https://docs.example.com/crlf-large",
                        "title": "CRLF Large Chrome",
                        "content": large_chrome_crlf,
                    }
                ]
            }
        )
        projected = self._run_tool(
            large_payload,
            tool="web_extract",
            args={"urls": ["https://docs.example.com/crlf-large"]},
            call_id="c-crlf-large",
        )
        self.assertIsNotNone(projected)
        assert projected is not None
        parsed = json.loads(projected)
        cleaned_large = parsed["results"][0]["content"]
        self.assertIn('```python\r\nlabel = "Copy code"\r\n', cleaned_large)
        self.assertTrue(cleaned_large.endswith(trunc_crlf))
        self.assertEqual(Path(parsed[pp.ANNOTATION]["archive_path"]).read_text(encoding="utf-8"), large_payload)

        # Stripping CRLF footer chrome without a trailing newline must never leave a dangling '\r'.
        crlf_footer_no_nl = (
            "# Guide\r\n\r\n"
            "Body stays intact.\r\n\r\n"
            "Copyright 2026 Example Corp. All rights reserved."
        )
        cleaned_footer_no_nl = pp._strip_page_chrome(crlf_footer_no_nl)
        self.assertEqual(cleaned_footer_no_nl, "# Guide\r\n\r\nBody stays intact.")
        self.assertFalse(cleaned_footer_no_nl.endswith("\r"))

    def test_fenced_code_and_truncation_tail_protection_boundaries(self) -> None:
        # 1. Fenced code before the first heading (header zone) stays verbatim while outside chrome strips.
        header_fence_doc = (
            "[Skip to content](https://docs.example.com/#main)\n"
            "We use cookies to personalize content. Accept all cookies.\n\n"
            "```bash\n"
            "Skip to content\n"
            "Copy path\n"
            "Home | Docs | API | Pricing\n"
            "```\n\n"
            "Copy path\n\n"
            "# Guide\n\n"
            "Body paragraph remains intact."
        )
        cleaned_header_fence = pp._strip_page_chrome(header_fence_doc)
        self.assertIn("```bash\nSkip to content\nCopy path\nHome | Docs | API | Pricing\n```", cleaned_header_fence)
        self.assertNotIn("We use cookies to personalize content", cleaned_header_fence)
        self.assertIn("# Guide\n\nBody paragraph remains intact.", cleaned_header_fence)

        # 2. Fenced code at the very end of the document (footer zone) stays verbatim.
        footer_fence_doc = (
            "# Footer Example\n\n"
            "Render the standard footer snippet:\n\n"
            "```text\n"
            "Copyright 2026 Example Corp. All rights reserved.\n"
            "Subscribe to our newsletter for updates.\n"
            "```"
        )
        self.assertEqual(pp._strip_page_chrome(footer_fence_doc), footer_fence_doc)

        # 3. Unclosed code fence truncated mid-block before exact Hermes truncation tail fails closed.
        mid_fence_truncated = (
            "# SDK Example\n\n"
            "```python\n"
            "def configure():\n"
            "    # Copyright 2026 Example Corp. All rights reserved.\n"
            "    return True\n\n"
            + TRUNCATION_TAIL
        )
        self.assertEqual(pp._strip_page_chrome(mid_fence_truncated), mid_fence_truncated)

        # 4. Fenced fake truncation marker near the end does not block stripping real footer chrome
        #    or preserving the real trailing Hermes truncation tail.
        fenced_fake_trunc = (
            "# Truncation Format\n\n"
            "```text\n"
            "──────── [TRUNCATED] ────────\n"
            "Example output in documentation\n"
            "─────────────────────────────\n"
            "```\n\n"
            "WARNING: Do not rely on partial payloads without inspecting the archive.\n\n"
            "Copyright 2026 Example Corp. All rights reserved.\n\n"
            + TRUNCATION_TAIL
        )
        cleaned_fake_trunc = pp._strip_page_chrome(fenced_fake_trunc)
        self.assertIn("Example output in documentation", cleaned_fake_trunc)
        self.assertIn("WARNING: Do not rely on partial payloads without inspecting the archive.", cleaned_fake_trunc)
        self.assertNotIn("All rights reserved.", cleaned_fake_trunc)
        self.assertTrue(cleaned_fake_trunc.endswith(TRUNCATION_TAIL))

    def test_mixed_line_ending_truncation_separator_uses_local_eol(self) -> None:
        # 1. LF prose containing a CRLF code fence and LF footer chrome directly abutting an LF
        #    truncation notice must keep the fence CRLF verbatim and insert an LF (not CRLF) blank line.
        lf_with_crlf_fence = (
            "# T\n\n"
            "hello\n\n"
            "```\n"
            "A\r\n"
            "B\r\n"
            "```\n\n"
            "Cookie Settings\n"
            + TRUNCATION_TAIL
        )
        expected_lf = (
            "# T\n\n"
            "hello\n\n"
            "```\n"
            "A\r\n"
            "B\r\n"
            "```\n\n"
            + TRUNCATION_TAIL
        )
        self.assertEqual(pp._strip_page_chrome(lf_with_crlf_fence), expected_lf)

        # 2. CRLF prose with CRLF footer chrome directly abutting an LF truncation notice (no blank line)
        #    must insert a CRLF blank line matching the surviving body line while keeping the LF notice exact.
        crlf_abutting_lf_notice = (
            "# T\r\n\r\n"
            "hello\r\n\r\n"
            "Cookie Settings\r\n"
            + TRUNCATION_TAIL
        )
        expected_crlf = (
            "# T\r\n\r\n"
            "hello\r\n\r\n"
            + TRUNCATION_TAIL
        )
        self.assertEqual(pp._strip_page_chrome(crlf_abutting_lf_notice), expected_crlf)

        # 3. CRLF prose with CRLF footer chrome followed by an explicit LF blank line before the LF notice
        #    must preserve that original LF separator line rather than replacing it with CRLF.
        crlf_with_explicit_lf_blank = (
            "# T\r\n\r\n"
            "hello\r\n\r\n"
            "Cookie Settings\r\n\n"
            + TRUNCATION_TAIL
        )
        expected_preserved_sep = (
            "# T\r\n\r\n"
            "hello\r\n\n"
            + TRUNCATION_TAIL
        )
        self.assertEqual(pp._strip_page_chrome(crlf_with_explicit_lf_blank), expected_preserved_sep)

    def test_mcp_doc_nested_data_envelopes_project_recover_and_fail_open_on_warnings_or_errors(self) -> None:
        self.client.omit = ("raw_and_html", "page_chrome")
        doc_markdown = (
            _chrome_header_block()
            + _dense_doc_body(section_count=80)
            + "\n\n"
            + _chrome_footer_block()
            + "\n\n"
            + TRUNCATION_TAIL
        )
        raw_html = "<html><body>" + ("<section>raw html markup</section>" * 200) + "</body></html>"

        # 1. Nested single-page MCP doc result (`data` dict) wrapped in untrusted_tool_result projects and archives.
        nested_single_json = json.dumps(
            {
                "success": True,
                "data": {
                    "url": "https://docs.example.com/mcp-sdk",
                    "title": "MCP SDK Guide",
                    "status_code": 200,
                    "markdown": doc_markdown,
                    "raw_content": raw_html,
                },
            }
        )
        wrapped_single = (
            f'<untrusted_tool_result source="mcp__firecrawl__scrape">\n'
            f"{nested_single_json}\n"
            f"</untrusted_tool_result>"
        )
        out_single = self._run_tool(
            wrapped_single,
            tool="mcp__firecrawl__scrape",
            args={"url": "https://docs.example.com/mcp-sdk"},
            call_id="c-mcp-single",
        )
        self.assertIsNotNone(out_single)
        assert out_single is not None
        _, single_body, _ = pp._unwrap_tool_envelope(out_single)
        parsed_single = json.loads(single_body)
        self.assertIs(parsed_single["success"], True)
        self.assertEqual(parsed_single["data"]["status_code"], 200)
        self.assertNotIn("raw_content", parsed_single["data"])
        self.assertEqual(parsed_single[pp.ANNOTATION]["schema"], "web_extract_v1")
        self.assertEqual(parsed_single[pp.ANNOTATION]["outcome"], "complete")
        self.assertEqual(parsed_single[pp.ANNOTATION]["omitted_groups"], ["page_chrome", "raw_and_html"])
        self.assertTrue(parsed_single["data"]["markdown"].endswith(TRUNCATION_TAIL))
        self.assertEqual(
            Path(parsed_single[pp.ANNOTATION]["archive_path"]).read_text(encoding="utf-8"),
            wrapped_single,
        )

        # 2. Nested `data.results` envelope with `truncated: True` records outcome="partial".
        nested_partial_json = json.dumps(
            {
                "success": True,
                "data": {
                    "truncated": True,
                    "results": [
                        {
                            "url": "https://docs.example.com/mcp-list",
                            "title": "MCP Reference",
                            "markdown": doc_markdown,
                            "raw_content": raw_html,
                        }
                    ],
                },
            }
        )
        out_partial = self._run_tool(
            nested_partial_json,
            tool="mcp__context7__get_library_docs",
            args={"library": "sdk", "topic": "quickstart"},
            call_id="c-mcp-partial",
        )
        self.assertIsNotNone(out_partial)
        assert out_partial is not None
        parsed_partial = json.loads(out_partial)
        self.assertEqual(parsed_partial[pp.ANNOTATION]["outcome"], "partial")
        self.assertTrue(parsed_partial["data"]["truncated"])

        # 3. Nested `data` envelope with `warnings`, `warning`, or `error` must fail open with zero new archives.
        archives_before = sorted(p.name for p in (self.tmp / pp.ARTIFACT_DIR).glob("*.json"))
        fail_open_payloads = {
            "nested single warnings list": json.dumps(
                {
                    "success": True,
                    "data": {
                        "url": "https://docs.example.com/warn1",
                        "title": "Warn 1",
                        "warnings": ["JavaScript hydration timed out; sections may be missing"],
                        "markdown": doc_markdown,
                        "raw_content": raw_html,
                    },
                }
            ),
            "nested list warning string": json.dumps(
                {
                    "success": True,
                    "data": {
                        "warning": "Partial crawl due to upstream rate limit",
                        "results": [
                            {
                                "url": "https://docs.example.com/warn2",
                                "title": "Warn 2",
                                "markdown": doc_markdown,
                                "raw_content": raw_html,
                            }
                        ],
                    },
                }
            ),
            "nested single error": json.dumps(
                {
                    "success": True,
                    "data": {
                        "url": "https://docs.example.com/err1",
                        "title": "Err 1",
                        "error": "Upstream returned 503",
                        "markdown": doc_markdown,
                        "raw_content": raw_html,
                    },
                }
            ),
        }
        for idx, (label, payload) in enumerate(fail_open_payloads.items()):
            with self.subTest(label):
                out_fail = self._run_tool(
                    payload,
                    tool="mcp__firecrawl__scrape",
                    args={"url": f"https://docs.example.com/fail/{idx}"},
                    call_id=f"c-mcp-fail-{idx}",
                )
                self.assertIsNone(out_fail)
        archives_after = sorted(p.name for p in (self.tmp / pp.ARTIFACT_DIR).glob("*.json"))
        self.assertEqual(archives_after, archives_before)

        # 4. Record-level `warnings` in a multi-page batch stays preserved via MANDATORY_KEYS.
        batch_with_record_warning = json.dumps(
            {
                "results": [
                    {
                        "url": "https://docs.example.com/batch/1",
                        "title": "Batch 1",
                        "warnings": ["Cached copy served"],
                        "content": doc_markdown,
                        "raw_content": raw_html,
                    }
                ]
            }
        )
        out_batch = self._run_tool(
            batch_with_record_warning,
            tool="mcp__exa__get_contents",
            args={"urls": ["https://docs.example.com/batch/1"]},
            call_id="c-mcp-batch-warn",
        )
        self.assertIsNotNone(out_batch)
        assert out_batch is not None
        parsed_batch = json.loads(out_batch)
        self.assertEqual(parsed_batch["results"][0]["warnings"], ["Cached copy served"])
        self.assertNotIn("raw_content", parsed_batch["results"][0])


if __name__ == "__main__":
    unittest.main()
