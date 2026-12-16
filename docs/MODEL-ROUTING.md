# Approved model routing

**In short:** Switchyard can *recommend* which model should handle a task. You keep a list of models you've approved, with their cost, data rules, and capabilities. Jev judges which approved models fit the task, and code picks the cheapest one that qualifies. **It never switches your model.** Every result says `applied: false`, and changing models stays a deliberate step you take in Hermes.

There are two tools:

| Tool | Candidates come from | Use it when |
| --- | --- | --- |
| `jev_model_route` | The caller, in the tool call | You want a quick, bounded comparison of models you name |
| `jev_model_route_approved` | Your profile's approved registry (settings below) | You want a recommendation only from models you've vetted |

The registry is empty by default, so `jev_model_route_approved` recommends nothing until you configure it.

Both routing tools accept an optional `deadline_seconds` for all Jev batches in a recommendation. The default is 60 seconds. Use a positive number up to 600. If the approved route times out, it returns `provider_unavailable` and leaves the active model unchanged.

`jev_model_route_approved` evaluates only the active profile's locally configured, explicitly approved model registry. It is an advisory routing point: the result never changes the active Hermes model, provider, account, configuration, or fallback chain.

## Why this exists

The general `jev_model_route` tool accepts a caller-supplied candidate set. That is useful for bounded analysis, but it is not an authorization boundary. The approved-registry tool separates policy from model judgment:

1. The operator owns provider, model, account, authorization, data-class, capability, context, cost, version, and expiry metadata.
2. Code validates and filters that metadata locally.
3. Jev supplies only bounded capability-fit judgments for eligible candidates.
4. Code chooses the lowest-cost qualified candidate.
5. Hermes receives a typed recommendation with `applied: false`.

Jev never receives credentials or account secrets. It cannot invent authorization metadata, add candidates, switch the coordinator model, or select a fallback provider.

## Registry settings

The following settings are profile-scoped under `plugins.entries.hermes-switchyard.settings`:

- `approved_model_registry`: list of model records.
- `approved_model_registry_version`: non-empty operator-managed version.
- `approved_model_registry_valid_until`: timezone-aware ISO-8601 expiry.

Each model record has:

```json
{
  "id": "routine-worker",
  "provider": "openai-codex",
  "model": "gpt-5.6-luna-900k",
  "account": "included",
  "approved": true,
  "data_classes_allowed": ["public"],
  "tool_capabilities": ["terminal"],
  "context_limit": 900000,
  "cost": 0.0,
  "description": "Approved routine worker"
}
```

`provider`, `model`, and `account` are returned only as local recommendation metadata. They are not sent as policy facts for Jev to infer or change.

An empty, malformed, wholly unapproved, or expired registry makes no provider call. The result is `invalid_registry` or `stale_registry` with a stable local reason code.

## Tool contract

The caller supplies:

- public or sanitized task text;
- explicit requirements for data classes, tools, context, and budget;
- an optional bounded capability-fit threshold;
- optional `cache_context` when cost-aware cache advice is enabled;
- `public_or_sanitized_data_ack: true`.

Example model-facing call shape:

```json
{
  "task": "Choose an approved model for this public terminal task",
  "requirements": {
    "data_classes": ["public"],
    "tool_capabilities": ["terminal"],
    "context_limit": 32000,
    "budget": 1.0
  },
  "public_or_sanitized_data_ack": true
}
```

The typed response distinguishes:

- `selected`: recommendation available;
- `abstained`: no candidate met the Jev fit threshold;
- `budget_exhausted`: candidates were rejected by local budget policy;
- `stale_registry`: registry expiry passed;
- `invalid_registry`: local policy metadata is invalid;
- `provider_unavailable`: Jev transport failed;
- `invalid_response`: Jev selected an identifier absent from the registry.

A selected response includes the exact registry ID and local provider/model/account projection. It always includes `applied: false` and the policy text `active Hermes route is unchanged`.

### Optional cost-aware cache protection (`cache_cost_protection`)

Set `cache_cost_protection: true` to compare the input cost of reusing a warm prefix with the cost of sending it cold to a different qualified model. The tools accept explicit `cache_context` because Hermes tool dispatch lacks verified evidence about the prefix the next request will use. Provide the current candidate's exact ID, the observed read count, and the age of the evidence. Supply `uncached_input_tokens: 0` only when there is no additional uncached input. Omit unknown fields.

```json
{
  "current_candidate_id": "routine-worker",
  "cache_phase": "warm",
  "cached_tokens": 10000,
  "uncached_input_tokens": 0,
  "age_seconds": 3,
  "ttl_seconds": 120
}
```

The evidence expires after 300 seconds or at the supplied `ttl_seconds`, whichever comes first. A `pricing` card declares `unit` (`usd_per_token`, `usd_per_1k_tokens`, `usd_per_1m_tokens`, or the corresponding `credits_` unit), `input`, and `cache_read` rates as available. For a rate that changes above a whole-prompt `tier_threshold_tokens`, supply `input_above` or `cache_read_above`. Rates come from the approved registry, the generic tool caller's candidate cards, or Hermes' bundled first-party rate snapshot for matching routes. The existing ordinal `cost` still controls ranking and the routing budget. Subscription-included usage has no comparable token rate. Rate resolution is local.

`cache_advice` labels the evidence and rate sources and reports `estimate_only: true`. It gives `warm_prefix_cost`, `cold_prefix_cost`, and `incremental_cold_input_cost` when the rates support them, and `net_input_cost_delta` when the uncached input is known and priced. Both models use the supplied token counts for the comparison. The estimates exclude output, cache writes, and decision costs. The tools keep their original recommendation and use caller claims only for estimates.

A trusted Python integration may pass `trusted_cache_context=True` alongside the opt-in after verifying the context and rate assumptions. When both candidates qualify and the estimated net input increase reaches `cache_cost_min_incremental`, the advisory recommendation can retain the warm candidate. The lower ordinal-cost candidate appears as `alternative_selected` and, for the approved registry, `alternative_recommendation`. The result remains `applied: false`. Stale, incomplete, unpriced, or incompatible evidence leaves the ordinary recommendation in place.

## Applying a recommendation

By default, Switchyard does not apply a recommendation. The operator or coordinator uses Hermes' normal explicit model-selection workflow and its account, quota, and data controls. A recommendation grants no new provider, model, account, credential, or paid-fallback authority.

### Opt-in Desktop explicit-accept action (`approved_model_desktop_apply`, default `false`)

On **Hermes Agent v1.0.0+ Desktop and Web** (hosts that expose `ctx.emit_to_session`, `ctx.register_rpc`, `COMPOSER_AREAS.top`, `host.request`, and `surfaceModelSwitchConfirm` for guarded models), you can opt into a separate composer-top action banner by setting `approved_model_desktop_apply: true` in your profile's `plugins.entries.hermes-switchyard.settings` (restart the gateway and start a fresh session after changing):

- **`jev_model_route_approved` only, unchanged tool contract:** Only selected results from `jev_model_route_approved` emit a recommendation offer (`plugin.hermes-switchyard.model_route_recommendation`). `jev_model_route_approved` still returns `applied: false` and never mutates the model when called; `jev_model_route`, assistant text, and transcript directives never render an apply action. The offer target comes exclusively from the approved `recommendation`.
- **Separate UI lifecycle:** The banner registers its own `COMPOSER_AREAS.top` contribution (`switchyard-model-route-recommendation`), separate from inline activity notices (`activity_notice_enabled`) and their next-message preload expiry logic. It honors explicit **Dismiss**, backend clear/supersede events, bounded offer expiry (capped at 15 minutes and `approved_model_registry_valid_until`), and `ctx.onDispose` cleanup.
- **Deliberate click, session-only scope, native confirmation:** No implicit switch ever runs. Clicking **Switch for this session** first re-verifies the session-bound offer nonce, expiry, and current live profile approval constraints through `plugin.hermes-switchyard.model_route.authorize_apply` (`ctx.register_rpc`), then calls Hermes Desktop's `config.set` (`key: "model"`, `value: "<model> --provider <provider> --session"`) on the session's owning gateway (`host.request` for the active gateway, or `host.profileRoutes()` + `host.requestProfile()` for a uniquely matched secondary profile/connection; ambiguous or mismatched owners fail closed). This switches only the current session for subsequent turns (queued for the next turn when busy) and never silently edits global `config.yaml`. When Hermes returns `confirm_required: true` (expensive-model, data-policy, or large-context guard), the action routes through Hermes's native `surfaceModelSwitchConfirm` dialog and re-checks backend approval before resending `confirm_expensive_model: true`; builds without `surfaceModelSwitchConfirm` fail closed rather than bypassing confirmation.
- **Unsupported or older hosts:** Hosts without `ctx.emit_to_session` / `ctx.register_rpc` record `host_desktop_rpc_seam_unavailable` and stay recommend-only; Desktop builds without `host.request` show a non-actionable notice instead of an apply button.

## Verification boundary

Offline tests prove registry validation, expiry, cheapest-qualified selection, provider-failure classification, no automatic switch, synthetic offline Node Desktop banner interactions (session-only apply, native confirmation confirm/decline/stale/revoked/unsupported, replay/spoof/expiry/cross-profile/cross-session rejections, clear/dismiss/dispose), and pinned Hermes `PluginContext` RPC dispatch, `--session` argument parsing, and Desktop surface admission lint. They do not prove that a recommended model can complete an arbitrary task, that its account currently has quota, or live GUI rendering inside a running Electron Desktop window (real GUI check still pending).

## Hermes model-selection apply seam

> **For maintainers.** The rest of this page describes the available middleware seam, why application remains tabled, and the evidence needed before a future routing mode.

### Checked upstream status

The repository's reviewed Hermes Agent pin is commit `2e0157dd930767521e3f9ed1a7f61a7b59a0576d`. Hermes exposes `llm_request` middleware that can change a request's model string on the existing provider connection. This is a possible application seam for a future evaluated router, including cross-vendor models on OpenRouter; it does not by itself select another provider connection. Switchyard still returns `applied: false` and does not use the seam for model switching. The model-routing follow-up is tabled in #165. Its first candidate should preserve the parent conversation and prefix cache, consider delegated children only through supported public interfaces, and evaluate shadow/replay evidence before application.

### Required host contract

Switchyard needs a stable Hermes core API that can:

1. enumerate the selectable model routes and the host-owned provider, account, quota, data-class, and capability constraints;
2. apply one validated route through the normal Hermes model-selection path, with an explicit scope such as the next turn or the active session; and
3. report the applied route and the active-route readback, or a typed refusal, without changing credentials or inventing a fallback.

### Current Switchyard behavior

Switchyard keeps model routing recommend-only. It validates the approved registry locally, asks Jev for bounded capability fit, returns a typed receipt with `applied: false`, and leaves the active Hermes model unchanged. `register_model_route_adapter` probes known names for a future seam and records a safe no-op when none is present. `accept_model_route` refuses to apply a recommendation unless the host supplies an explicit apply callback. No silent model change or fallback is allowed.

### Behavior after the seam exists

After Hermes exposes the contract, Switchyard can register the supported callback, retain its local registry and policy checks, and pass only an explicitly accepted route to the host apply operation. It must set `applied: true` only after Hermes reports success and the active-route readback matches. A missing, rejected, or ambiguous host result remains `applied: false` with a typed reason. The recommendation and account boundary stay unchanged.

## Policy-owned adapter

The tested Hermes Agent **0.21.3+** hosts (pinned CI baseline `dad0057` and current tested checkouts; `0.21.4+` adds `llm_request` request middleware as noted above) do not expose a `PluginContext` host model-router API that can switch the active coordinator model through Hermes' model-selection path. Switchyard therefore ships a policy-owned adapter (introduced in `0.5.0`) that makes approved-registry routing mechanical without silently swapping models:

| Surface | Role |
| --- | --- |
| `jev_model_route` | Tool routing point for caller-supplied candidates |
| `jev_model_route_approved` | Tool routing point for the profile-owned approved registry |
| `hermes_switchyard.model_registry.route_model_from_registry` | Code-owned registry helper |
| `hermes_switchyard.model_route_adapter.recommend_model_route` | **First-class** coordinator entry: registry path + typed receipt |
| `hermes_switchyard.model_route_adapter.recommend_model_route_from_profile` | Profile-registry entry + typed receipt |
| `hermes_switchyard.model_route_adapter.register_model_route_adapter` | Probes Hermes for a future host model-router API; **safe no-op** on tested hosts |
| `hermes_switchyard.model_route_adapter.accept_model_route` | Explicit accept path; refuses unless the host supplies an apply callback |

### Receipt contract

Every adapter recommendation includes:

- `applied: false` — the active Hermes model is unchanged
- `no_fallback: true` — provider/model fallback is never invented
- `account_boundary` — recommendation grants no new account or credential authority
- `source` — `code_owned_registry` or `profile_owned_registry`
- `integration_point` — the callable coordinators should invoke
- Distinct `status` / `abstention_reason` values: `selected`, `abstained`, `empty_registry`, `stale_registry`, `no_eligible_candidates`, `budget_exhausted` / `invalid_registry` / `provider_unavailable` (profile path)

### Registration behavior on tested Hermes hosts

On plugin `register()`, Switchyard calls `register_model_route_adapter(ctx)`:

1. Probe for `register_model_router` / `register_model_selection_policy` / `register_model_route`, or a known model-selection hook name.
2. When absent (as on the pinned `0.21.3` CI baseline `dad0057` and current tested `0.21.4+` hosts that expose `llm_request` middleware but no model-router API), record `mode: noop_seam_unavailable` and leave the runtime model untouched.
3. If a future host exposes a supported method, register a **recommend-only** callback. Apply still requires `accept_model_route(..., apply_callback=...)`.

`hermes switchyard status --json` includes `model_route_adapter` so operators can see the registration receipt.

### Coordinator integration (mechanical)

```python
from hermes_switchyard.model_route_adapter import (
    recommend_model_route,
    accept_model_route,
)

receipt = recommend_model_route(
    task=public_task,
    requirements={
        "data_classes": ["public"],
        "tool_capabilities": ["terminal"],
        "context_limit": 32000,
        "budget": 1.0,
    },
    client=jev_client,
    public_or_sanitized_data_ack=True,
    registry=approved_candidates,  # code-owned; descriptions never confer approval
)
# receipt["applied"] is False. Use Hermes' normal explicit model workflow to change
# models, or pass an explicit apply_callback once a Hermes apply seam exists:
# accept_model_route(receipt, apply_callback=hermes_supported_apply)
```

### Honesty boundary

Shipping the adapter, docs, and tests for issue #11 makes integration mechanical and fail-closed. It does **not** mean Switchyard switches the active Hermes model: on the tested Hermes hosts (pinned `0.21.3` and `0.21.4+` with `llm_request`), `PluginContext` does not expose a host model-router API, so `mode: noop_seam_unavailable` and `applied: false` remain expected.
