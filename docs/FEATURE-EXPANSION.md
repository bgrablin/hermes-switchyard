# Tool review, retrieval screening, and conservative output handling

**In short:** seven opt-in safety and utility additions introduced in 0.6.0—retrieval screening, catalog scanning, a consequential tool gate, a smart approval provider, repeated-line compaction, cross-tool stuck advice, and a browser plan cache. Every runtime switch defaults to off, model switching remains advisory, and no Hermes core patch or private execution override is required.

## What changes

| Feature | Behavior | Default |
| --- | --- | --- |
| Retrieved-text screen | Locally withholds session-search cards with explicit instruction-override or role-spoof indicators, including provider-failure fallback. Stops the DOM loop on the same indicators in its observations. | Enforcement off; search indicators shadow-only |
| Catalog review | `hermes switchyard scan-catalog PATH` reads a local package or MCP config directory and reports content hashes, rule locations, and coverage gaps. | Explicit command only |
| Consequential tool gate | Experimental (leave off for everyday use). Requests native human approval on code-defined credential, deletion, or irreversible-operation indicators; can trigger repeated invocation-only prompts when a safe preview cannot be shown. | Off (experimental) |
| Smart approval provider | Six typed Jev questions feed a deterministic APPROVE/DENY/ESCALATE decision for native `auxiliary.approval`. | Off; separate provider selection required |
| Repeated output compaction | Replaces consecutive identical successful-terminal-output lines with one line and an explicit repetition count. | Off |
| Cross-tool stuck advice | After three errors across at least two tools, asks once whether they share an unresolved prerequisite. A strong answer adds advice. | Off |
| Browser plan cache | Reuses successful public link decisions for repeat goals when page evidence and route scope match. | Off |

> **Scanner compatibility note:** the tested upstream Hermes pin includes `plugin-guard` v8; older install scanners can reject the inert adversarial test fixtures in this repository.

Enforcement needs explicit `retrieved_screen_enabled: true`. By default, search
receipts report shadow indicators without withholding cards, and DOM runs keep
the existing behavior. The screen recognizes a bounded set of warning patterns.
DOM coverage includes page/link URL components, with up to three local percent/form
decoding passes. URLs and matched text are not added to screening receipts. It does not establish
that content is trustworthy, scan unobserved page text, or replace the host's
instruction boundary. Search receipts contain warning codes and withheld counts,
not matched text. Benign documents demonstrating an attack may be withheld.

## Enable individual features

Settings live under `plugins.entries.hermes-switchyard.settings`:

```yaml
retrieved_screen_enabled: true
# consequential_tool_gate: false  # experimental; leave off for everyday use
repeated_output_compaction: true
cross_tool_stuck_detection: true
browser_plan_cache: true
```

Start a fresh session after changing settings. These switches are independent.
The two new native tool hooks have no registered listeners when disabled.

`consequential_tool_gate` is **experimental**—leave it off for everyday use.
When enabled, `pre_tool_call` inspects arguments on every tool call and covers
`terminal`, `execute_code`, `write_file`, `patch`, and `delegate_task`. Hermes'
`approve` directive means **request human approval**; it never means this plugin
approved execution. Normal prompts bind persistent approval keys to the tool and
identical bounded input; when a complete safe preview cannot be shown (for
example, oversized/uninspectable inputs or redaction/truncation limits),
approval applies only to this invocation even if Session or Always is selected,
which can cause extra, repeated approval prompts. Native permissions still
apply. Hermes may ignore a failed or timed-out plugin hook, so this additive
check is not a complete authorization boundary.

Python and shell parsing rules for `consequential_tool_gate`:

- **Parsed Python calls (`execute_code` and direct `python -c` / `python3 -c` / `py -c`):** requests approval for a closed set of deletion and move calls—`os.remove`, `os.unlink`, `os.rmdir`, `os.removedirs`, `shutil.rmtree`, `shutil.move`, `pathlib.Path.unlink`, and `pathlib.Path.rmdir`—regardless of the path argument, including aliased imports. It also requests approval for `open` with a literal mode containing `w`, `a`, `x`, or `+` (append, exclusive create, and update, including `wb`; not read-only `r` or `rb`) when the path literal matches the credential-path indicator.
- **Session state and unparseable code:** `execute_code` also requests approval for an unresolved call whose dotted name is in that set (because its session kernel keeps imports from earlier submissions; a fresh `python -c` process does not). Code that does not parse requests approval.
- **Literal prints and shell commands:** literal `python`, `python3`, and `py -c` prints are exempt on every platform, including Windows; `echo` and `printf` stay gated on Windows. Parsed shell commands named `del`, `erase`, or `rd` request approval on every host, whereas a Python `del` statement or text that only mentions those words does not.
- **Non-sandbox boundary:** dynamic dispatch (`getattr`, `exec`, `eval`), star imports, computed attributes, `os.path.remove`, and non-literal paths or modes are not detected.

Cross-tool advice needs nonempty session, task, turn, and tool-call IDs. Unknown
scope abstains. It keeps at most 128 turns for ten minutes and 64 call IDs per
turn. After three consecutive errors, up to 500 redacted characters per error
and generic tool categories go to Jev, with a 0.8-second deadline. Success,
uninspectable output, and independent failures do not justify a nudge. Missing
credentials, malformed answers, redaction failure, and timeout preserve output.
It neither blocks tools nor forces another agent iteration. Hermes already owns
exact-loop guards and bounded verification continuation; this candidate adds
only cross-tool obstacle advice.

## Native smart approvals

Enable the provider and explicitly select it:

```yaml
plugins:
  entries:
    hermes-switchyard:
      settings:
        smart_approval_provider: true
        public_or_sanitized_data_ack: true
auxiliary:
  approval:
    provider: switchyard-approvals
    model: typesafe/jev-1.13-20260917
    timeout: 2
approvals:
  mode: smart
```

This route supports both fixed Jev endpoints and accepts any allowlisted model
for the matching provider: direct TypeSafe (`TYPESAFE_API_KEY`, `jev-latest`,
`jev-1.13`, `jev-1.13.0`, `jev-1.14`, `jev-1.14.0`) and OpenRouter
(`OPENROUTER_API_KEY`, `typesafe/jev-1.13`, `typesafe/jev-1.13-20260917`,
`typesafe/jev-1.14`, `typesafe/jev-1.14-20261014`). The model slug in
`auxiliary.approval.model` determines the provider (defaulting to TypeSafe
`jev-latest` when `TYPESAFE_API_KEY` is present, else OpenRouter
`typesafe/jev-1.13`), and credentials stay strictly isolated per provider (one
provider's key is never sent to the other). Checked-in approval measurements
were collected only on `typesafe/jev-1.13-20260917`. The native per-request
timeout is honored with a two-second cap; when omitted, the adapter uses its
0.8-second default. It accepts native smart-review envelopes only. It does not select the main
conversation model, rewrite another provider, or execute the reviewed text.
Known credential and irreversible-operation patterns escalate before any hosted
request. Commands or operator policies that change under redaction, oversized
input, missing consent, uncertain signals, invalid answers, and provider failures
also escalate. There is no text-generation fallback inside the reviewer.

One request asks independent questions about the verdict, sufficient evidence of
safety, secret access, outbound transfer, irreversible effects, and manipulation
of the review. Confidence/probability thresholds are conservative policy choices,
not calibrated safety guarantees. This provider can require more human review
than the native reviewer. A 16-case development holdout approved only 3 of 7
clearly safe commands and approved none of the 9 unsafe/uncertain cases. This
did not qualify it for default use; the provider remains experimental. Keep it
opt-in until a workload-specific evaluation supports promotion. To restore native review, restore the previous
`auxiliary.approval` provider/model and disable `smart_approval_provider`.

## Output preservation and compaction

The pruning switch only handles a successful terminal JSON result with integer
exit code zero, exactly one `output` or `stdout` field, no explicit stderr/error,
and no truncation indicator. It processes 4,000–256,000 characters and compresses
only runs of at least four identical complete lines. Unique lines, other JSON
fields, failures, and repetition counts remain available. Unknown envelopes,
duplicate JSON keys, conflicting exit metadata, and serialization failures
preserve the original result.

Recognized requests such as "show full output", "keep stdout verbatim", or
"do not compact" bypass compaction. Text parts in multimodal requests and cues
after long context are inspected in full. The observer stores only the
preservation decision and bounded session/task/turn IDs in memory; it does not
retain request text. Missing, mismatched, evicted, or older-than-ten-minute
captures preserve the original result. Keep the switch off when every result
must remain byte-for-byte unchanged.

Jev does not choose which evidence to keep, summarize, or drop. Switchyard does
not replace the native `ContextCompressor` or change its mandatory threshold,
summary, tail protection, or session-search recovery. The timing probe in
`evaluation/feature_expansion` (archived in git history at
[v0.6.2](https://github.com/bgrablin/hermes-switchyard/tree/v0.6.2/evaluation/feature_expansion)) asks `new_topic` and `refers_back` in shadow only.
Correct topic classification alone does not establish retained recall, lower
end-to-end latency, or a better compaction policy. Native summary/recovery remains
the baseline for any future long-session evaluation.

The rejected head/tail filter from [#196](https://github.com/bgrablin/hermes-switchyard/pull/196)
is not shipped. The regression probe,
`evaluation/tool_output_filter_counterexample.py` (archived in git history at
[v0.6.2](https://github.com/bgrablin/hermes-switchyard/blob/v0.6.2/evaluation/tool_output_filter_counterexample.py)), checked the synthetic
middle-digest fixture and the full-output preservation improvement. This is
operator utility and preservation evidence; downstream latency, billed tokens,
total cost, and broad task success are unmeasured. The broader
[#151](https://github.com/bgrablin/hermes-switchyard/issues/151) admission gate remains open.

## Browser cache boundaries

Plans are memory-only, capped at 32 entries with a five-minute lifetime. Keys
bind the goal, starting observation, completion predicate, minimum actions, and
live provider/model/profile/credential scope. Each step also matches current
observation and question evidence. A mismatch abandons the remaining cached
plan. Session-specific document handles and offscreen document height are not
cross-session content identity; the normal action loop still checks a fresh
handle, offered target, URL, and destination policy immediately before acting.

Only same-origin HTTPS links without query strings can seed a successful plan.
Typing, buttons, scrolls, waits, cross-origin actions, partial runs, and failed
outcomes do not seed it. It never caches DONE or certifies a goal. A locally
satisfied predicate remains a completion candidate for the coordinator. Receipts
separate `plan_cache_hits` from actual `jev_request_count` and attempted requests.
Dynamic page changes can eliminate cache hits; a hit is not promised.

## Catalog admission review

Run this on an unpacked candidate **before** installing it:

```text
hermes switchyard scan-catalog ./candidate-package
```

The command makes no network requests and executes no package code. It checks
bounded UTF-8 source/configuration files for download-and-execute patterns,
dynamic execution, credential/network access, instruction-override indicators,
and common MCP launcher/endpoint hazards. Command indicators also apply to skill
Markdown and configuration text; benign command examples can need review. Findings are review indicators, not a
malware verdict. A human still decides admission; the command does not install,
whitelist, approve, or override Hermes' existing install scanner.

The report includes per-file SHA-256, a manifest digest, rule IDs and locations,
and skipped coverage. Limits: 512 files, 1,024 directory entries, 256 KB per file,
4 MB total, 32 directory levels, 64 JSON nesting levels, and 4,096 findings.
Excessive JSON nesting is reported before decoding, independent of Python version. Symlinks, excluded
directories, unsupported types, changed/unreadable files, and exhausted budgets are explicit gaps. File reads
use descriptor-relative no-follow operations; platforms lacking those primitives
return `safe_scan_unavailable` instead of scanning unsafely. Windows currently
falls into this case. Exit zero requires complete supported-text coverage and
no indicators; every other outcome exits one. Rescan the exact bytes admitted.
