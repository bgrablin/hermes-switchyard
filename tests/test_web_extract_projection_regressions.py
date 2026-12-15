"""Dedicated offline regression suite for web_extract_v1 and MCP doc projection (#301)."""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import hermes_switchyard
from hermes_switchyard import egress_redaction, predictive_projection as pp
from hermes_switchyard.async_decisions import AsyncDecisionService

ROOT = Path(__file__).resolve().parent.parent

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


def _extended_doc_sidebar_links(count: int = 48, *, prefix: str = "Guide") -> list[str]:
    """Build a synthetic multi-section docs sidebar link tree (>30 lines)."""
    return [
        f"- [{prefix} Topic {idx:02d}](https://docs.example.com/en/latest/sdk/reference/topic-{idx:02d})"
        for idx in range(count)
    ]


def _extended_only_cluttered_doc(
    *,
    section_count: int = 500,
    newline: str = "\n",
    include_large_leading_sidebar: bool = False,
) -> tuple[str, list[str]]:
    """Build a >= 50 KB synthetic docs page with extended doc chrome missed by #318.

    Returns ``(full_content, main_text_anchors)`` where every entry in
    ``main_text_anchors`` must be preserved verbatim (100% main-text recall).
    """
    sidebar = _extended_doc_sidebar_links(48, prefix="SDK")
    drawer_nav = [
        f"- [API Endpoint {idx:02d}](https://docs.example.com/en/latest/api/endpoint-{idx:02d})"
        for idx in range(12)
    ]
    toc_links = [
        f"- [Section {idx:02d}](#section-{idx:02d})"
        for idx in range(10)
    ]
    lines: list[str] = []
    if include_large_leading_sidebar:
        lines.extend(sidebar)
        lines.append("")
    lines.extend(
        [
            "Docs / SDK / Quick start",
            "On this page   Install · Configure · Verify",
            "Docs / SDK / Quick start",
            "[Docs](https://docs.example.com/docs) / [SDK](https://docs.example.com/sdk) / Quick start",
            "",
            "## On this page",
            *toc_links,
            "",
        ]
    )

    body_lines: list[str] = [
        "# Quick start",
        "[#](#quick-start)",
        "",
        "Configure a client before its first request and confirm deterministic retry limits.",
        "",
        "Copy code",
        "```python",
        'label = "Copy code"',
        'anchor = "[#](#quick-start)"',
        "client.configure(label=label, timeout=30)",
        "```",
        "Copied!",
        "",
        "## Verify",
        "[Permalink](#verify)",
        "",
        "Select Copy code to copy the example, or consult On this page, we explain each flag below.",
        "WARNING: Back up cluster state and verify the SHA256 digest before enabling migrations.",
        "> [!WARNING] Never disable certificate verification on production endpoints.",
        "",
        "Copy",
        "~~~bash",
        "# Copy code inside a tilde code fence must remain verbatim.",
        "sdkctl verify --strict",
        "~~~",
        "",
        "Copy",
        "```json",
        '{"timeout": 30, "retries": 3}',
        "```",
        "",
        "Copy to clipboard",
        "````markdown",
        "```text",
        "Docs / SDK / Quick start",
        "On this page   Install · Configure · Verify",
        "Copy code",
        "[#](#quick-start)",
        "```",
        "````",
        "",
        "| Option | Default | Type | Purpose |",
        "| --- | --- | --- | --- |",
        "| timeout | 30 | int | Request deadline in seconds |",
        "| retries | 3 | int | Bounded retry attempts |",
        "",
        "### Related API Endpoints",
        *drawer_nav,
        "",
    ]

    main_anchors: list[str] = [
        "# Quick start",
        "Configure a client before its first request and confirm deterministic retry limits.",
        'label = "Copy code"',
        'anchor = "[#](#quick-start)"',
        "client.configure(label=label, timeout=30)",
        "## Verify",
        "Select Copy code to copy the example, or consult On this page, we explain each flag below.",
        "WARNING: Back up cluster state and verify the SHA256 digest before enabling migrations.",
        "> [!WARNING] Never disable certificate verification on production endpoints.",
        "# Copy code inside a tilde code fence must remain verbatim.",
        "sdkctl verify --strict",
        '{"timeout": 30, "retries": 3}',
        "````markdown",
        "| timeout | 30 | int | Request deadline in seconds |",
        "### Related API Endpoints",
        drawer_nav[0],
        drawer_nav[-1],
    ]

    for idx in range(section_count):
        prose = (
            f"Section {idx:03d}: Deterministic client configuration rule for pool worker {idx % 16} "
            "with bounded timeout, digest check, and explicit retry policy."
        )
        body_lines.append(prose)
        main_anchors.append(prose)
        if idx % 100 == 50:
            body_lines.extend(
                [
                    f"[Direct link to heading](https://docs.example.com/sdk#section-{idx:03d})",
                    f"[](#section-{idx:03d})",
                ]
            )
        if idx == 150:
            # Duplicated in-body copy of the API endpoint nav cluster (must be dropped while keeping 1st copy).
            body_lines.extend(["", *drawer_nav, ""])
        if idx == 300:
            # Duplicated in-body breadcrumb & repeated On-this-page TOC block.
            body_lines.extend(
                [
                    "",
                    "Docs / SDK / Quick start",
                    "[Docs](https://docs.example.com/docs) / [SDK](https://docs.example.com/sdk) / Quick start",
                    "",
                    "On this page",
                    *toc_links,
                    "",
                ]
            )
            if include_large_leading_sidebar:
                # Repeated full sidebar serialized again mid/late page (mobile + desktop drawer).
                body_lines.extend([*sidebar, ""])

    body_lines.extend(
        [
            "",
            "## Further Reading",
            "- [Configuration Reference](https://docs.example.com/config)",
            "- [Security Boundaries](https://docs.example.com/security)",
            "- [Troubleshooting Guide](https://docs.example.com/troubleshooting)",
            "- [Release Notes](https://docs.example.com/releases)",
            "",
            "Docs / SDK / Quick start",
            "[Docs](https://docs.example.com/docs) / [SDK](https://docs.example.com/sdk) / Quick start",
            "[¶](#end)",
            "",
            *TRUNCATION_TAIL.split("\n"),
        ]
    )
    main_anchors.extend(
        [
            "## Further Reading",
            "- [Configuration Reference](https://docs.example.com/config)",
            "- [Security Boundaries](https://docs.example.com/security)",
            "- [Troubleshooting Guide](https://docs.example.com/troubleshooting)",
            "- [Release Notes](https://docs.example.com/releases)",
            "──────── [TRUNCATED] ────────",
            "Full text saved to: cache/docs-sdk.md",
        ]
    )
    return newline.join(lines + body_lines), main_anchors


class ExtendedDocChromeProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        egress_redaction._reset_for_tests(lambda text: text, loaded=True)
        self.addCleanup(egress_redaction._reset_for_tests)
        self.tmp = Path(tempfile.mkdtemp(prefix="switchyard-ext-doc-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.client = _StubDecisionClient(omit=("page_chrome",))
        self.service = AsyncDecisionService()
        self.addCleanup(self.service.shutdown)

    def _settle(self) -> None:
        for future, _, _ in list(self.service._entries.values()):
            if not future.cancelled():
                future.exception(timeout=5)

    def _make_projector(self, *, extended_doc_chrome: bool, data_dir: Path | None = None) -> pp.PredictiveProjector:
        target = data_dir or self.tmp
        return pp.PredictiveProjector(
            lambda: self.client,
            extended_doc_chrome=extended_doc_chrome,
            service=self.service,
            data_dir=lambda d=target: d,
        )

    def _run_tool(
        self,
        projector: pp.PredictiveProjector,
        result: str,
        *,
        tool: str = "web_extract",
        args: dict[str, object] | None = None,
        call_id: str = "c-ext",
        turn_id: str = "turn-ext",
    ) -> str | None:
        tool_args = {"urls": ["https://docs.example.com/sdk"], "secret_arg": "never-egress-ext"} if args is None else args
        projector.capture_intent(
            user_message="Summarize SDK setup and verification requirements",
            turn_id=turn_id,
            **SCOPE,
        )
        projector.on_tool_start(
            tool_name=tool,
            args=tool_args,
            turn_id=turn_id,
            tool_call_id=call_id,
            **SCOPE,
        )
        self._settle()
        return projector.transform_tool_result(
            tool_name=tool,
            args=tool_args,
            result=result,
            turn_id=turn_id,
            tool_call_id=call_id,
            status="ok",
            **SCOPE,
        )

    def test_extended_doc_chrome_is_opt_in_default_off_and_projects_missed_clutter_when_enabled(self) -> None:
        # 1. Fixture with ONLY extended doc chrome missed by #318 (zero #318 header/footer chrome).
        content, anchors = _extended_only_cluttered_doc(
            section_count=520,
            newline="\n",
            include_large_leading_sidebar=False,
        )
        inner_json = json.dumps(
            {
                "results": [
                    {
                        "url": "https://docs.example.com/sdk",
                        "title": "Quick start",
                        "status_code": 200,
                        "content": content,
                        "error": None,
                    }
                ]
            }
        )
        wrapped = f'<untrusted_tool_result source="web_extract">\n{inner_json}\n</untrusted_tool_result>'
        self.assertGreaterEqual(len(wrapped.encode("utf-8")), 50_000)

        # Default projector (extended_doc_chrome=False) preserves exact #318 behavior: unchanged, policy_retain, no archive.
        default_dir = self.tmp / "default-off"
        default_dir.mkdir()
        default_projector = self._make_projector(extended_doc_chrome=False, data_dir=default_dir)
        self.assertIs(default_projector.status()["extended_doc_chrome"], False)
        self.assertEqual(pp._strip_page_chrome(content), content)
        self.assertIsNone(self._run_tool(default_projector, wrapped, call_id="c-def"))
        self.assertFalse((default_dir / pp.ARTIFACT_DIR).exists())
        self.assertEqual(
            [rec["outcome"] for rec in pp.read_projection_history(data_dir=default_dir)],
            ["policy_retain"],
        )

        # Opt-in projector (extended_doc_chrome=True) trims the missed chrome, clears MIN_SAVED_BYTES,
        # preserves 100% main-text recall, archives full original at 0600, supports repeat_bypass, and sends 0 B tool data.
        optin_dir = self.tmp / "opt-in"
        optin_dir.mkdir()
        optin_projector = self._make_projector(extended_doc_chrome=True, data_dir=optin_dir)
        self.assertIs(optin_projector.status()["extended_doc_chrome"], True)
        args = {"urls": ["https://docs.example.com/sdk"], "secret_arg": "never-egress-ext"}
        projected = self._run_tool(optin_projector, wrapped, args=args, call_id="c-optin")
        self.assertIsNotNone(projected)
        assert projected is not None

        bytes_before = len(wrapped.encode("utf-8"))
        bytes_after = len(projected.encode("utf-8"))
        self.assertTrue(projected.startswith('<untrusted_tool_result source="web_extract">\n'))
        self.assertTrue(projected.endswith("\n</untrusted_tool_result>"))

        _, projected_body, _ = pp._unwrap_tool_envelope(projected)
        parsed = json.loads(projected_body)
        note = parsed[pp.ANNOTATION]
        self.assertEqual(note["schema"], "web_extract_v1")
        self.assertEqual(note["omitted_groups"], ["page_chrome"])
        self.assertEqual(note["saved_bytes"], bytes_before - bytes_after)
        self.assertGreaterEqual(note["saved_bytes"], pp.MIN_SAVED_BYTES)

        cleaned = parsed["results"][0]["content"]
        # Missed chrome removed outside fences while identical strings inside the nested fence stay verbatim
        self.assertTrue(cleaned.startswith("# Quick start\n"))
        self.assertEqual(cleaned.count("On this page   Install · Configure · Verify"), 1)
        self.assertEqual(cleaned.count("Docs / SDK / Quick start"), 1)
        self.assertEqual(cleaned.count("\nCopy code\n"), 1)
        self.assertEqual(cleaned.count("\n[#](#quick-start)\n"), 1)
        self.assertNotIn("\n## On this page\n", cleaned)
        self.assertNotIn("\nCopy code\n```python", cleaned)
        self.assertNotIn("\nCopied!\n", cleaned)
        self.assertNotIn("\nCopy\n~~~bash", cleaned)
        self.assertNotIn("\nCopy to clipboard\n", cleaned)
        self.assertNotIn("\n[Permalink](#verify)\n", cleaned)
        self.assertNotIn("\n[Direct link to heading](", cleaned)
        self.assertNotIn("\n[](#section-050)\n", cleaned)
        self.assertNotIn("\n[¶](#end)", cleaned)
        self.assertNotIn("[Docs](https://docs.example.com/docs) / [SDK]", cleaned)
        # Body-only duplicated nav cluster kept ONCE (zero unique links lost), duplicate dropped
        self.assertEqual(cleaned.count("- [API Endpoint 00](https://docs.example.com/en/latest/api/endpoint-00)"), 1)
        self.assertEqual(cleaned.count("- [API Endpoint 11](https://docs.example.com/en/latest/api/endpoint-11)"), 1)
        # 100% main-text recall across every prose/warning/code/table/reference/truncation anchor
        for anchor in anchors:
            self.assertIn(anchor, cleaned)
        self.assertTrue(cleaned.endswith(TRUNCATION_TAIL))

        # Private 0600 local archive matches wrapped original verbatim
        archive = Path(note["archive_path"])
        self.assertEqual(archive.read_text(encoding="utf-8"), wrapped)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(archive.parent.stat().st_mode), 0o700)

        # Exact repeat call bypasses projection and returns full original
        self.assertIsNone(self._run_tool(optin_projector, wrapped, args=args, call_id="c-optin-repeat"))
        self.assertEqual(
            [rec["outcome"] for rec in pp.read_projection_history(data_dir=optin_dir)],
            ["projected", "repeat_bypass"],
        )

        # Zero tool-arg / tool-result egress to decision client
        sent = json.dumps(self.client.calls)
        for marker in ("never-egress-ext", "https://docs.example.com/sdk", "Section 000:", "Copy code", "Quick start"):
            self.assertNotIn(marker, sent)

    def test_extended_doc_chrome_large_sidebar_and_crlf_and_issue_301_excerpt(self) -> None:
        # 1. Exact Issue #301 synthetic excerpt: default keeps verbatim; opt-in strips only the 4 candidate lines.
        excerpt = (
            "Docs / SDK / Quick start\n"
            "On this page   Install · Configure · Verify\n"
            "Docs / SDK / Quick start\n"
            "# Quick start\n"
            "Configure a client before its first request.\n"
            "Copy code\n"
            "```python\n"
            'label = "Copy code"\n'
            "client.configure(label=label)\n"
            "```\n"
            "## Verify\n"
            "Select Copy code to copy the example.\n"
            + TRUNCATION_TAIL
        )
        expected_excerpt = (
            "# Quick start\n"
            "Configure a client before its first request.\n"
            "```python\n"
            'label = "Copy code"\n'
            "client.configure(label=label)\n"
            "```\n"
            "## Verify\n"
            "Select Copy code to copy the example.\n"
            + TRUNCATION_TAIL
        )
        self.assertEqual(pp._strip_page_chrome(excerpt), excerpt)
        self.assertEqual(pp._strip_page_chrome(excerpt, extended_doc_chrome=True), expected_excerpt)

        # 2. >= 50 KB CRLF cluttered docs fixture with >30-line leading sidebar + repeated sidebar in body.
        crlf_doc, anchors = _extended_only_cluttered_doc(
            section_count=500,
            newline="\r\n",
            include_large_leading_sidebar=True,
        )
        crlf_payload = json.dumps(
            {
                "success": True,
                "data": {
                    "url": "https://docs.example.com/sdk-crlf",
                    "title": "Quick start",
                    "markdown": crlf_doc,
                },
            }
        )
        self.assertGreaterEqual(len(crlf_payload.encode("utf-8")), 50_000)

        # Default (off) leaves lines >= 30 of the 48-line sidebar AND the repeated mid-page sidebar intact.
        default_cleaned = pp._strip_page_chrome(crlf_doc, extended_doc_chrome=False)
        self.assertIn("SDK Topic 47", default_cleaned)
        self.assertEqual(default_cleaned.count("SDK Topic 47"), 2)

        # Opt-in (on) strips the entire 48-line leading sidebar and its repeated mid-page copy while keeping CRLF.
        optin_dir = self.tmp / "crlf-optin"
        optin_dir.mkdir()
        optin_projector = self._make_projector(extended_doc_chrome=True, data_dir=optin_dir)
        out = self._run_tool(
            optin_projector,
            crlf_payload,
            tool="mcp__firecrawl__scrape",
            args={"url": "https://docs.example.com/sdk-crlf"},
            call_id="c-crlf-ext",
        )
        self.assertIsNotNone(out)
        assert out is not None
        parsed = json.loads(out)
        cleaned = parsed["data"]["markdown"]
        self.assertNotIn("SDK Topic 00", cleaned)
        self.assertNotIn("SDK Topic 47", cleaned)
        self.assertIn('```python\r\nlabel = "Copy code"\r\n', cleaned)
        self.assertTrue(cleaned.endswith(TRUNCATION_TAIL.replace("\n", "\r\n")))
        self.assertFalse(cleaned.endswith("\r"))
        for anchor in anchors:
            self.assertIn(anchor, cleaned)
        self.assertEqual(Path(parsed[pp.ANNOTATION]["archive_path"]).read_text(encoding="utf-8"), crlf_payload)

        # 3. Mixed EOL: extended body chrome directly abutting an LF truncation tail preserves local EOL separator.
        mixed_crlf_body_lf_tail = (
            "# Guide\r\n\r\n"
            "```python\r\n"
            "x = 1\r\n"
            "```\r\n"
            "Copy code\r\n"
            + TRUNCATION_TAIL
        )
        self.assertEqual(
            pp._strip_page_chrome(mixed_crlf_body_lf_tail, extended_doc_chrome=True),
            "# Guide\r\n\r\n```python\r\nx = 1\r\n```\r\n\r\n" + TRUNCATION_TAIL,
        )

    def test_extended_doc_chrome_dense_50kb_pages_stay_unchanged_without_archives(self) -> None:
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
                case_dir = self.tmp / f"ext-dense-{idx}"
                case_dir.mkdir()
                projector = self._make_projector(extended_doc_chrome=True, data_dir=case_dir)
                payload = json.dumps(
                    {
                        "results": [
                            {
                                "url": f"https://docs.example.com/ext-dense/{idx}",
                                "title": f"Dense Guide {idx}",
                                "content": content,
                                "error": None,
                            }
                        ]
                    }
                )
                self.assertGreaterEqual(len(payload.encode("utf-8")), 50_000)
                self.assertEqual(pp._strip_page_chrome(content, extended_doc_chrome=True), content)
                out = self._run_tool(
                    projector,
                    payload,
                    args={"urls": [f"https://docs.example.com/ext-dense/{idx}"]},
                    call_id=f"c-ext-dense-{idx}",
                    turn_id=f"turn-ext-dense-{idx}",
                )
                self.assertIsNone(out)
                self.assertFalse((case_dir / pp.ARTIFACT_DIR).exists())
                self.assertEqual(
                    [rec["outcome"] for rec in pp.read_projection_history(data_dir=case_dir)],
                    ["policy_retain"],
                )

    def test_extended_doc_chrome_negative_controls_preserve_unique_content(self) -> None:
        # 1. Single unlinked header breadcrumb, body-only plain A / B / C (even repeated),
        #    paths, math, code, prose mentioning TOC/copy/anchor labels, non-adjacent Copy code,
        #    single bare Copy before one fence, Copy:, ## Copy code, non-anchor On this page,
        #    level-1 # Table of contents, bullet Permalink, and unique Further Reading links.
        negative_controls = {
            "single_unlinked_header_breadcrumb": (
                "Docs / SDK / Quick start\n\n"
                "# Quick start\n\n"
                "Body paragraph stays intact."
            ),
            "repeated_body_plain_slash_triples": (
                "# Permission Model\n\n"
                "Read / Write / Execute\n\n"
                "Each mode is checked independently.\n\n"
                "Read / Write / Execute"
            ),
            "paths_math_and_expressions": (
                "# Paths and Formulas\n\n"
                "/usr/local/bin\n"
                "src/hermes_switchyard/predictive_projection.py\n"
                "1 / 2 / 3\n"
                "x = a / b / c"
            ),
            "prose_on_this_page_and_non_anchor_toc": (
                "# Overview\n\n"
                "On this page, we explain how to install, configure, and verify.\n\n"
                "On this page: follow the warning steps carefully.\n\n"
                "## On this page\n"
                "- [External Guide](https://docs.example.com/guide)\n"
                "- [External API](https://docs.example.com/api)\n"
                "- [External FAQ](https://docs.example.com/faq)"
            ),
            "level1_on_this_page_title": (
                "# On this page\n"
                "- [Overview](#overview)\n"
                "- [Install](#install)\n"
                "- [Verify](#verify)"
            ),
            "copy_non_adjacent_and_single_bare_copy_and_colon_and_heading": (
                "# Clipboard Controls\n\n"
                "Copy code\n\n"
                "Ordinary paragraph separating the label from any code block.\n\n"
                "Copy\n"
                "```bash\n"
                "cp a b\n"
                "```\n\n"
                "Copy:\n"
                "```bash\n"
                "cp c d\n"
                "```\n\n"
                "## Copy code\n"
                "```python\n"
                "Copy code\n"
                "```"
            ),
            "anchor_negative_controls": (
                "# Links\n\n"
                "- [Permalink](#install)\n"
                "See [Permalink](#install) for the exact heading.\n"
                "[Copy link](https://docs.example.com/share)\n"
                "[Installation](#install)"
            ),
            "prose_at_line_zero_blocks_extended_sidebar_scan": (
                "This specification defines the wire format.\n"
                + "\n".join(f"Intro line {idx:02d} explains normative requirement {idx}." for idx in range(32))
                + "\n"
                + "\n".join(f"- [RFC {idx}](https://docs.example.com/rfc-{idx})" for idx in range(6))
                + "\n\n# Section 1\n\nNormative details."
            ),
        }
        for label, doc in negative_controls.items():
            with self.subTest(label):
                self.assertEqual(pp._strip_page_chrome(doc, extended_doc_chrome=True), doc)

        # 2. Chrome-only page (>50 lines of sidebar + truncation notice) with no raw fallback fails closed.
        chrome_only_large = (
            "\n".join(_extended_doc_sidebar_links(55, prefix="Nav"))
            + "\n\n"
            + TRUNCATION_TAIL
        )
        self.assertEqual(pp._strip_page_chrome(chrome_only_large, extended_doc_chrome=True), "")
        kept_records, kept_omitted = pp._project_records(
            [{"url": "https://docs.example.com/nav-only", "title": "Nav", "content": chrome_only_large}],
            "web_extract_v1",
            ["page_chrome"],
            extended_doc_chrome=True,
        )
        self.assertEqual(kept_omitted, [])
        self.assertEqual(kept_records[0]["content"], chrome_only_large)

    def test_extended_doc_chrome_is_strictly_idempotent(self) -> None:
        cluttered_lf, _ = _extended_only_cluttered_doc(
            section_count=500, newline="\n", include_large_leading_sidebar=True
        )
        cluttered_crlf, _ = _extended_only_cluttered_doc(
            section_count=500, newline="\r\n", include_large_leading_sidebar=True
        )
        dense_lf = _dense_doc_body(section_count=500, newline="\n", trailing_nl=True)
        dense_crlf = _dense_doc_body(section_count=500, newline="\r\n", trailing_nl=True)
        stacked_widgets = (
            "## On this page\n\n\n"
            "- [One](#one)\n"
            "- [Two](#two)\n"
            "- [Three](#three)\n\n"
            "# Guide\n\n"
            "Copy code\n"
            "[Permalink](#example)\n\n\n"
            "```python\n"
            "x = 1\n"
            "```\n\n"
            "[Docs](/docs) / [SDK](/sdk) / Guide\n\n"
            "Body paragraph.\n\n"
            "[Docs](/docs) / [SDK](/sdk) / Guide\n"
        )
        for label, doc in (
            ("cluttered_lf_50kb", cluttered_lf),
            ("cluttered_crlf_50kb", cluttered_crlf),
            ("dense_lf_50kb", dense_lf),
            ("dense_crlf_50kb", dense_crlf),
            ("stacked_widgets_and_multi_blanks", stacked_widgets),
        ):
            with self.subTest(label):
                once = pp._strip_page_chrome(doc, extended_doc_chrome=True)
                twice = pp._strip_page_chrome(once, extended_doc_chrome=True)
                self.assertEqual(twice, once)

    def test_extended_doc_chrome_prefix_cap_no_heading_and_post_prose_reference_boundaries(self) -> None:
        link_styles = (
            ("short_le_100", lambda i: f"- [Topic {i:03d}](/docs/t-{i:03d})"),
            (
                "long_gt_100",
                lambda i: (
                    f"- [Topic {i:03d}](https://docs.example.com/en/latest/very/deep/reference/"
                    f"documentation/section/topic-{i:03d})"
                ),
            ),
        )
        for style_name, make_link in link_styles:
            for nl_name, nl in (("lf", "\n"), ("crlf", "\r\n")):
                # 1. Exact 400-line boundary before heading: <=400 stripped in 1 pass, >400 preserved intact.
                for count in (399, 400, 401, 405):
                    with self.subTest(case="heading_boundary", style=style_name, nl=nl_name, count=count):
                        doc = nl.join(
                            [make_link(i) for i in range(count)]
                            + ["", "# Title", "", "Body prose stays intact."]
                        )
                        once = pp._strip_page_chrome(doc, extended_doc_chrome=True)
                        twice = pp._strip_page_chrome(once, extended_doc_chrome=True)
                        self.assertEqual(twice, once)
                        if count <= pp._EXTENDED_HEADER_MAX_LINES:
                            self.assertEqual(once, nl.join(["# Title", "", "Body prose stays intact."]))
                        else:
                            self.assertEqual(once, doc)

                # 2. Split or mixed leading prefix crossing 400 must fail closed intact (never partial-strip).
                with self.subTest(case="split_and_mixed_over_limit", style=style_name, nl=nl_name):
                    split_doc = nl.join(
                        [make_link(i) for i in range(390)]
                        + [""]
                        + [make_link(i) for i in range(390, 410)]
                        + ["", "# Title", "", "Body prose."]
                    )
                    split_once = pp._strip_page_chrome(split_doc, extended_doc_chrome=True)
                    self.assertEqual(split_once, split_doc)
                    self.assertEqual(pp._strip_page_chrome(split_once, extended_doc_chrome=True), split_once)

                    mixed_doc = nl.join(
                        [f"[#](#h{i})" for i in range(5)]
                        + [make_link(i) for i in range(398)]
                        + ["", "# Title", "", "Body prose."]
                    )
                    mixed_once = pp._strip_page_chrome(mixed_doc, extended_doc_chrome=True)
                    self.assertEqual(mixed_once, mixed_doc)
                    self.assertEqual(pp._strip_page_chrome(mixed_once, extended_doc_chrome=True), mixed_once)

                # 3. No-heading pages enforce the same 400-line cap rather than stripping unbounded link catalogs.
                for count in (48, 399, 400, 401, 405):
                    with self.subTest(case="no_heading_boundary", style=style_name, nl=nl_name, count=count):
                        doc = nl.join(
                            [make_link(i) for i in range(count)]
                            + ["", "Body paragraph without any markdown heading."]
                        )
                        once = pp._strip_page_chrome(doc, extended_doc_chrome=True)
                        twice = pp._strip_page_chrome(once, extended_doc_chrome=True)
                        self.assertEqual(twice, once)
                        if count <= pp._EXTENDED_HEADER_MAX_LINES:
                            self.assertEqual(once, "Body paragraph without any markdown heading.")
                        else:
                            self.assertEqual(once, doc)

                # 4. Long genuine unique reference lists after ordinary prose stay intact (never sliced at 30).
                for count in (10, 50, 405):
                    with self.subTest(case="post_prose_unique_refs", style=style_name, nl=nl_name, count=count):
                        doc = nl.join(
                            ["Introductory paragraph describing the catalog.", ""]
                            + [make_link(i) for i in range(count)]
                            + ["", "# Title", "", "Body prose."]
                        )
                        once = pp._strip_page_chrome(doc, extended_doc_chrome=True)
                        self.assertEqual(once, doc)
                        self.assertEqual(pp._strip_page_chrome(once, extended_doc_chrome=True), once)

                # 5. Over-limit leading list + identical body duplicate keeps 1st intact and trims only duplicate.
                with self.subTest(case="over_limit_with_body_duplicate", style=style_name, nl=nl_name):
                    links405 = [make_link(i) for i in range(405)]
                    doc = nl.join(
                        links405
                        + ["", "# Title", "", "Body prose.", ""]
                        + links405
                        + ["", "Tail prose."]
                    )
                    once = pp._strip_page_chrome(doc, extended_doc_chrome=True)
                    twice = pp._strip_page_chrome(once, extended_doc_chrome=True)
                    self.assertEqual(twice, once)
                    self.assertEqual(once, nl.join(links405 + ["", "# Title", "", "Body prose.", "", "Tail prose."]))

        # Default-off baseline on leading short nav-link runs remains unchanged (30-line cap).
        short_40 = "\n".join([f"- [Topic {i:03d}](/docs/t-{i:03d})" for i in range(40)] + ["", "# Title", "", "Body."])
        default_out = pp._strip_page_chrome(short_40, extended_doc_chrome=False)
        self.assertNotIn("Topic 000", default_out)
        self.assertIn("Topic 030", default_out)
        self.assertIn("Topic 039", default_out)

    def test_extended_doc_chrome_registration_and_native_manifest_validation(self) -> None:
        class _Ctx:
            def __init__(self, cfg: dict[str, object]) -> None:
                self.cfg = dict(cfg)
                self.hooks: list[str] = []
                self.middleware: list[str] = []

            def get_config(self, key: str, default: object = None) -> object:
                return self.cfg.get(key, default)

            def register_hook(self, name: str, _cb: object) -> None:
                self.hooks.append(name)

            def register_middleware(self, name: str, _cb: object, **_kw: object) -> None:
                self.middleware.append(name)

            def register_tool(self, **_kw: object) -> None:
                pass

            def register_system_prompt_section(self, *_args: object, **_kw: object) -> None:
                pass

            def register_skill(self, *_args: object, **_kw: object) -> None:
                pass

            def register_auxiliary_task(self, *_args: object, **_kw: object) -> None:
                pass

            def register_delegation_provider(self, _p: object) -> None:
                pass

            def on_unload(self, _cb: object) -> None:
                pass

        hermes_switchyard.reset_runtime_status()
        self.addCleanup(hermes_switchyard.reset_runtime_status)
        base_off = {
            "automatic_skill_recommendation": False,
            "predictive_skill_staging": False,
            "cache_locked_compaction": False,
        }
        with tempfile.TemporaryDirectory(prefix="switchyard-ext-reg-") as home, mock.patch.dict(
            os.environ, {"HERMES_HOME": home}
        ), mock.patch.object(hermes_switchyard, "_secret", return_value=""):
            default_ctx = _Ctx(base_off)
            hermes_switchyard.register(default_ctx)
            self.assertEqual(default_ctx.hooks, ["pre_llm_call", "on_tool_start", "transform_tool_result"])
            self.assertEqual(default_ctx.middleware, [])
            self.assertIs(hermes_switchyard._RUNTIME_STATUS["predictive_field_projection"]["extended_doc_chrome"], False)

            optin_ctx = _Ctx({**base_off, "predictive_field_projection_doc_chrome": True})
            hermes_switchyard.register(optin_ctx)
            self.assertEqual(optin_ctx.hooks, ["pre_llm_call", "on_tool_start", "transform_tool_result"])
            self.assertEqual(optin_ctx.middleware, [])
            self.assertIs(hermes_switchyard._RUNTIME_STATUS["predictive_field_projection"]["extended_doc_chrome"], True)

            disabled_proj_ctx = _Ctx(
                {**base_off, "predictive_field_projection": False, "predictive_field_projection_doc_chrome": True}
            )
            hermes_switchyard.register(disabled_proj_ctx)
            self.assertEqual(disabled_proj_ctx.hooks, [])
            self.assertEqual(hermes_switchyard._RUNTIME_STATUS["predictive_field_projection"], {"enabled": False})

        # Actual pinned native Hermes manifest & settings-fields schema validation when Hermes is installed.
        try:
            from hermes_cli.plugins_manifest import validate_config_schema
            from hermes_cli.plugins_settings.fields import plugin_settings_fields
        except ModuleNotFoundError as exc:
            if exc.name not in {
                "hermes_cli",
                "hermes_cli.plugins_manifest",
                "hermes_cli.plugins_settings",
                "hermes_cli.plugins_settings.fields",
            }:
                raise
            self.skipTest(f"Native Hermes plugins_manifest unavailable on this host: {exc}")

        from ruamel.yaml import YAML

        parser = YAML(typ="safe", pure=True)
        parser.version = (1, 1)
        manifest = parser.load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
        schema = manifest["config_schema"]
        self.assertIn("predictive_field_projection_doc_chrome", schema)
        self.assertEqual(schema["predictive_field_projection_doc_chrome"]["type"], "bool")
        self.assertIs(schema["predictive_field_projection_doc_chrome"]["default"], False)
        self.assertEqual(
            validate_config_schema(
                "hermes-switchyard",
                schema,
                {"predictive_field_projection_doc_chrome": True},
            ),
            [],
        )
        with mock.patch("hermes_cli.config.load_config_readonly", return_value={}), mock.patch(
            "hermes_cli.config.get_env_value", return_value=""
        ):
            fields = {f["key"]: f for f in plugin_settings_fields("hermes-switchyard", ROOT)}
        self.assertIn("predictive_field_projection_doc_chrome", fields)
        self.assertEqual(fields["predictive_field_projection_doc_chrome"]["type"], "boolean")
        self.assertIs(fields["predictive_field_projection_doc_chrome"]["default"], False)


if __name__ == "__main__":
    unittest.main()
