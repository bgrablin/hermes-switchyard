"""Model-facing schemas for the bounded Jev decision plugin."""

from .cache_cost_advice import MAX_TOKEN_COUNT, PRICE_UNITS
from .client import DEFAULT_OPERATION_DEADLINE_SECONDS, MAX_OPERATION_DEADLINE_SECONDS
from .routing import (
    DEFAULT_MODEL_CAPABILITY_FIT_THRESHOLD,
    DEFAULT_SKILL_CHOICE_CONFIDENCE_THRESHOLD,
    DEFAULT_SKILL_NEEDS_THRESHOLD,
    DEFAULT_SKILL_WINNING_PROBABILITY_THRESHOLD,
)
from .session_search_rerank import (
    DEFAULT_CHOICE_CONFIDENCE_THRESHOLD as DEFAULT_SESSION_SEARCH_CHOICE_CONFIDENCE_THRESHOLD,
    DEFAULT_MAX_CARD_CHARS,
    DEFAULT_WINNING_PROBABILITY_THRESHOLD as DEFAULT_SESSION_SEARCH_WINNING_PROBABILITY_THRESHOLD,
    MAX_CANDIDATES as MAX_SESSION_SEARCH_CANDIDATES,
    MAX_CARD_CHARS as MAX_SESSION_SEARCH_CARD_CHARS,
)

_HOTKEYS = [
    "SUBMIT", "CANCEL", "SAVE", "UNDO", "REDO", "SELECT_ALL", "COPY", "FIND",
    "NEXT_TAB", "PREVIOUS_TAB", "NEW_TAB", "BOLD", "ITALIC", "UNDERLINE",
    "TAB", "SHIFT_TAB", "ARROW_UP", "ARROW_DOWN", "ARROW_LEFT", "ARROW_RIGHT",
    "PAGE_UP", "PAGE_DOWN", "HOME", "END", "SPACE",
]

_ACKNOWLEDGEMENT = {
    "type": "boolean",
    "default": True,
    "description": (
        "Standing plugin consent is on by default after install. Omit this field to use that standing "
        "setting. Pass false to refuse this call. Turn the plugin default off with "
        "hermes config set plugins.entries.hermes-switchyard.settings.public_or_sanitized_data_ack false. "
        "This is a caller attestation, not DLP or authorization."
    ),
}

_DEADLINE = {
    "type": "number",
    "exclusiveMinimum": 0,
    "maximum": MAX_OPERATION_DEADLINE_SECONDS,
    "default": DEFAULT_OPERATION_DEADLINE_SECONDS,
    "description": "Aggregate wall-clock deadline for this bounded operation; no retry or provider fallback is added.",
}

COMPUTER_USE = {
    "name": "jev_computer_use",
    "description": (
        "Bounded multi-step GUI loop. A start_url or https URL in the goal selects the DOM browser loop: "
        "one Jev request per step chooses operation and click target together, then the page is clicked. "
        "Hermes computer_use is not between those clicks. Desktop apps without a URL use the configured Hermes computer-use driver. "
        "DONE produces completion_candidate with verified=false. Only public or sanitized pages may be sent. "
        "The DOM backend runs a fresh headless profile, can type into ordinary text fields when "
        "text_inputs are supplied, and cannot upload, authenticate, or join an existing signed-in "
        "session; those goals return unsupported_capability with a request-free reason code, and the "
        "result reports its backend, session_mode, browser, and confinement. A desktop run that finds no "
        "compatible controls, or whose driver reports an unsupported action, returns unsupported_capability."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "goal": {"type": "string", "minLength": 1, "description": "Complete GUI goal and all constraints."},
            "app": {
                "type": "string",
                "minLength": 1,
                "description": "Required non-empty target application. For web goals this is informational.",
            },
            "start_url": {
                "type": "string",
                "minLength": 8,
                "maxLength": 2048,
                "description": "Optional public https URL. If omitted, a https URL in the goal is used. Either form selects the DOM browser loop.",
            },
            "max_steps": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Hard action budget."},
            "min_actions_before_done": {
                "type": "integer", "minimum": 0, "maximum": 99,
                "description": "Minimum actions before completion_candidate is offered.",
            },
            "allowed_hotkeys": {
                "type": "array",
                "default": [],
                "items": {"type": "string", "enum": _HOTKEYS},
                "uniqueItems": True,
                "description": "Explicit semantic hotkeys permitted for this call. Omitted means no hotkeys.",
            },
            "text_inputs": {
                "type": "array", "maxItems": 16,
                "items": {
                    "type": "object",
                    "properties": {
                        "field_label": {"type": "string", "minLength": 1, "maxLength": 128},
                        "value": {"type": "string", "minLength": 1, "maxLength": 2000},
                    },
                    "required": ["field_label", "value"],
                    "additionalProperties": False,
                },
                "description": (
                    "Optional bounded caller values matched locally to one exact visible field label and "
                    "never sent to Jev. On the DOM backend these values enable TYPE_TEXT for ordinary text "
                    "fields; a typing goal without values returns unsupported_capability with "
                    "dom_text_input_value_required before any provider request."
                ),
            },
            "completion_condition": {
                "type": "object",
                "minProperties": 1,
                "properties": {
                    "url_equals": {"type": "string", "maxLength": 200, "description": "Exact public https URL."},
                    "url_contains": {"type": "string", "maxLength": 200, "description": "Required URL substring."},
                    "title_contains": {"type": "string", "maxLength": 200, "description": "Required page-title substring."},
                    "text_contains": {"type": "string", "maxLength": 200, "description": "Required visible-text substring."},
                    "element_label": {"type": "string", "maxLength": 200, "description": "Required exact offered element label."},
                },
                "additionalProperties": False,
                "description": (
                    "Optional bounded completion predicate for a web goal, evaluated locally after every action. "
                    "The loop stops without another Jev decision once it is satisfied; Jev never sees or relaxes it. "
                    "The result stays completion_candidate with verified=false."
                ),
            },
            "public_or_sanitized_data_ack": _ACKNOWLEDGEMENT,
            "deadline_seconds": _DEADLINE,
        },
        "required": ["goal", "app"],
        "additionalProperties": False,
    },
}

SKILL_SELECT = {
    "name": "jev_skill_select",
    "description": (
        "Advisory-only choice among an explicit candidate set. It never loads a skill or mutates a prompt. "
        "It abstains when the uncalibrated Choice confidence, intended yes/no needs_skill probability, or "
        "winning probability is below the caller's bounded policy thresholds. Candidate identifiers are exact "
        "and cannot be trimmed; correctness calibration is not independently established."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "task": {"type": "string"},
            "candidates": {
                "type": "array", "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "minLength": 1},
                        "description": {"type": "string"},
                    },
                    "required": ["name", "description"],
                    "additionalProperties": False,
                },
            },
            "choice_confidence_threshold": {
                "type": "number", "minimum": 0, "maximum": 1,
                "default": DEFAULT_SKILL_CHOICE_CONFIDENCE_THRESHOLD,
                "description": "Uncalibrated local policy threshold; correctness calibration is not independently established.",
            },
            "needs_skill_threshold": {
                "type": "number", "minimum": 0, "maximum": 1,
                "default": DEFAULT_SKILL_NEEDS_THRESHOLD,
                "description": "Uncalibrated local policy threshold for intended yes/no needs_skill probability; calibration is not independently established.",
            },
            "winning_probability_threshold": {
                "type": "number", "minimum": 0, "maximum": 1,
                "default": DEFAULT_SKILL_WINNING_PROBABILITY_THRESHOLD,
                "description": "Uncalibrated local policy threshold for the winning Choice distribution entry.",
            },
            "public_or_sanitized_data_ack": _ACKNOWLEDGEMENT,
            "deadline_seconds": _DEADLINE,
        },
        "required": ["task", "candidates"],
        "additionalProperties": False,
    },
}

MULTI_SKILL_SELECT = {
    "name": "jev_skill_select_many",
    "description": (
        "Typed advisory multi-skill selection. It scores every exact candidate independently and returns a list; "
        "it never loads a skill, mutates a prompt, or reuses the single-choice selection contract."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "task": {"type": "string"},
            "candidates": {
                "type": "array", "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "minLength": 1},
                        "description": {"type": "string"},
                    },
                    "required": ["name", "description"],
                    "additionalProperties": False,
                },
            },
            "selection_threshold": {
                "type": "number", "minimum": 0, "maximum": 1,
                "default": DEFAULT_SKILL_NEEDS_THRESHOLD,
            },
            "max_selections": {"type": "integer", "minimum": 1},
            "public_or_sanitized_data_ack": _ACKNOWLEDGEMENT,
            "deadline_seconds": _DEADLINE,
        },
        "required": ["task", "candidates"],
        "additionalProperties": False,
    },
}

_MODEL_PRICING_SCHEMA = {
    "type": "object",
    "properties": {
        "unit": {"type": "string", "enum": sorted(PRICE_UNITS)},
        "input": {"type": "number", "minimum": 0, "description": "Uncached input rate in the declared unit."},
        "cache_read": {"type": "number", "minimum": 0, "description": "Cached input read rate in the declared unit."},
        "tier_threshold_tokens": {
            "type": "integer", "minimum": 1, "maximum": MAX_TOKEN_COUNT,
            "description": "Prompt length above which the whole-request tier applies.",
        },
        "input_above": {"type": "number", "minimum": 0},
        "cache_read_above": {"type": "number", "minimum": 0},
    },
    "required": ["unit"],
    "additionalProperties": False,
    "description": "Caller-supplied rates for an estimate. The cost field still controls routing budget and rank.",
}

_CACHE_CONTEXT_SCHEMA = {
    "type": "object",
    "properties": {
        "current_candidate_id": {"type": "string", "minLength": 1, "description": "Exact ID of the warm candidate."},
        "cached_tokens": {"type": "integer", "minimum": 0, "maximum": MAX_TOKEN_COUNT},
        "uncached_input_tokens": {"type": "integer", "minimum": 0, "maximum": MAX_TOKEN_COUNT},
        "cache_phase": {"type": "string", "enum": ["warm", "cold", "unknown"]},
        "age_seconds": {"type": "number", "minimum": 0},
        "ttl_seconds": {"type": "number", "exclusiveMinimum": 0},
    },
    "additionalProperties": False,
    "description": (
        "Optional caller-supplied prefix evidence for an estimate with cache_cost_protection enabled. "
        "Use only when the next request will reuse the observed prefix. Omit fields that are unknown."
    ),
}

_MODEL_CANDIDATE_PROPERTIES = {
    "id": {"type": "string", "minLength": 1},
    "description": {"type": "string"},
    "approved": {"type": "boolean"},
    "data_classes_allowed": {
        "type": "array", "items": {"type": "string", "minLength": 1}, "uniqueItems": True,
        "description": "Explicit data classes this candidate may receive; never inferred from description.",
    },
    "tool_capabilities": {
        "type": "array", "items": {"type": "string", "minLength": 1}, "uniqueItems": True,
        "description": "Explicit tool capabilities; never inferred from description.",
    },
    "context_limit": {"type": "integer", "minimum": 1, "description": "Candidate context-token limit."},
    "cost": {"type": "number", "minimum": 0, "description": "Candidate unit cost used for code-owned cheapest selection."},
    "registry_generation": {
        "type": "integer",
        "minimum": 1,
        "description": "Generation of the code-owned approved registry that produced this candidate.",
    },
}



ASSESS = {
    "name": "jev_assess",
    "description": (
        "General TypeSafe Jev assessment boundary. Send public or sanitized structured state and any number of "
        "atomic Choice, Score, and Noul questions. Oversized independent question sets are split into bounded "
        "provider requests and recombined. Jev returns typed answers; code and the caller own policy and side effects."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            # Hermes tries to parse strings as JSON for object and array members of a type list.
            "state": {
                "anyOf": [{"type": "string"}, {"type": "object"}, {"type": "array"}],
                "description": "Public or already-sanitized text, object, or array to evaluate.",
            },
            "questions": {
                "type": "object",
                "minProperties": 1,
                "maxProperties": 16320,
                "additionalProperties": {
                    "oneOf": [
                        {
                            "type": "object",
                            "properties": {
                                "type": {"const": "choice"},
                                "instructions": {"type": "string", "minLength": 1},
                                "criteria": {
                                    "type": "object", "minProperties": 1, "maxProperties": 255,
                                    "additionalProperties": {"type": "string"},
                                },
                            },
                            "required": ["type", "instructions", "criteria"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "type": {"const": "score"},
                                "instructions": {"type": "string", "minLength": 1},
                                "criteria": {
                                    "type": "array", "minItems": 2, "maxItems": 10,
                                    "items": {"type": "string"},
                                },
                            },
                            "required": ["type", "instructions", "criteria"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "type": {"const": "noul"},
                                "instructions": {"type": "string", "minLength": 1},
                                "criteria": {"type": "object", "additionalProperties": {"type": "string"}},
                            },
                            "required": ["type", "instructions"],
                            "additionalProperties": False,
                        },
                    ],
                },
            },
            "public_or_sanitized_data_ack": _ACKNOWLEDGEMENT,
            "deadline_seconds": _DEADLINE,
        },
        "required": ["state", "questions"],
        "additionalProperties": False,
    },
}

MODEL_ROUTE = {
    "name": "jev_model_route",
    "description": (
        "Advisory closed-set model routing. Code first filters explicit approved candidates by data classes, "
        "tool capabilities, context limit, and budget/cost; descriptions never supply policy metadata. Jev then "
        "provides an intended yes/no capability-fit probability for each eligible candidate, and code chooses the "
        "cheapest candidate above the bounded local policy threshold. No automatic fallback and no runtime model "
        "change; probability calibration is not independently established."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "task": {"type": "string"},
            "requirements": {
                "type": "object",
                "properties": {
                    "data_classes": {"type": "array", "items": {"type": "string", "minLength": 1}, "uniqueItems": True},
                    "tool_capabilities": {"type": "array", "items": {"type": "string", "minLength": 1}, "uniqueItems": True},
                    "context_limit": {"type": "integer", "minimum": 1},
                    "budget": {"type": "number", "minimum": 0},
                    "registry_generation": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Code-owned registry generation; mismatched or missing candidate generations abstain as stale_registry.",
                    },
                },
                "additionalProperties": False,
                "default": {},
            },
            "candidates": {
                "type": "array", "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": _MODEL_CANDIDATE_PROPERTIES,
                    "required": ["id", "description", "approved", "cost"],
                    "additionalProperties": False,
                },
            },
            "capability_fit_threshold": {
                "type": "number", "minimum": 0, "maximum": 1,
                "default": DEFAULT_MODEL_CAPABILITY_FIT_THRESHOLD,
                "description": "Uncalibrated local policy threshold for intended yes/no fit probabilities; calibration is not independently established.",
            },
            "public_or_sanitized_data_ack": _ACKNOWLEDGEMENT,
            "deadline_seconds": _DEADLINE,
        },
        "required": ["task", "candidates"],
        "additionalProperties": False,
    },
}

MODEL_ROUTE_APPROVED = {
    "name": "jev_model_route_approved",
    "description": (
        "Advisory model recommendation from the active profile's code-owned approved registry. "
        "Supply a public/sanitized task and optional requirements, fit threshold and deadline. Provider, model, account, "
        "authorization, context, and cost metadata come from local configuration. The tool never switches "
        "the active Hermes model or falls back to another provider."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "task": {"type": "string"},
            "requirements": MODEL_ROUTE["parameters"]["properties"]["requirements"],
            "capability_fit_threshold": MODEL_ROUTE["parameters"]["properties"]["capability_fit_threshold"],
            "deadline_seconds": _DEADLINE,
            "public_or_sanitized_data_ack": _ACKNOWLEDGEMENT,
        },
        "required": ["task"],
        "additionalProperties": False,
    },
}


def model_route_schema(*, approved_registry: bool, cache_cost_protection: bool) -> dict:
    schema = MODEL_ROUTE_APPROVED if approved_registry else MODEL_ROUTE
    if not cache_cost_protection:
        return schema
    parameters = schema["parameters"]
    properties = {**parameters["properties"], "cache_context": _CACHE_CONTEXT_SCHEMA}
    if not approved_registry:
        candidates = properties["candidates"]
        items = candidates["items"]
        properties["candidates"] = {
            **candidates,
            "items": {
                **items,
                "properties": {
                    **items["properties"],
                    "provider": {"type": "string", "minLength": 1},
                    "model": {"type": "string", "minLength": 1},
                    "base_url": {"type": "string", "description": "Endpoint for the declared provider and model."},
                    "pricing": _MODEL_PRICING_SCHEMA,
                },
            },
        }
    return {
        **schema,
        "description": (
            "Advisory approved model routing by eligibility, fit, and ordinal cost. "
            "Optional cache context and rates provide an input-cost estimate only."
        ),
        "parameters": {**parameters, "properties": properties},
    }


SESSION_SEARCH_RERANK = {
    "name": "jev_session_search_rerank",
    "description": (
        "Advisory re-rank of a Hermes session_search FTS shortlist. Call stock session_search "
        "first (higher limit / compact detail), then pass ordered candidate cards plus the recall "
        "question here. Jev Choices a session_id (and optionally a match_message_id among anchors "
        "that include distinguishing previews). Cards are redacted and length-capped within an "
        "aggregate request budget; full transcripts are never sent by default. Fail-open returns "
        "the first FTS candidate when Jev is unavailable, down, or below confidence thresholds."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "minLength": 1,
                "description": "User recall question used to re-rank the FTS shortlist.",
            },
            "candidates": {
                "type": "array",
                "maxItems": MAX_SESSION_SEARCH_CANDIDATES,
                "items": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "minLength": 1, "maxLength": 128},
                        "title": {"type": "string", "maxLength": 120},
                        "snippet": {
                            "type": "string",
                            "maxLength": MAX_SESSION_SEARCH_CARD_CHARS,
                            "description": "Compact FTS match preview; never a full transcript.",
                        },
                        "match_message_ids": {
                            "type": "array",
                            "maxItems": 8,
                            "items": {"type": "string", "minLength": 1, "maxLength": 128},
                            "description": "Optional message-id anchors; without previews, multi-anchor Choice is skipped.",
                        },
                        "match_anchors": {
                            "type": "array",
                            "maxItems": 8,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "message_id": {"type": "string", "minLength": 1, "maxLength": 128},
                                    "preview": {"type": "string", "maxLength": 160},
                                },
                                "required": ["message_id"],
                                "additionalProperties": False,
                            },
                            "description": "Preferred anchors with redacted previews for an optional second Choice.",
                        },
                    },
                    "required": ["session_id"],
                    "additionalProperties": False,
                },
                "description": (
                    "Ordered FTS shortlist (stock session_search order). Empty list returns status=empty "
                    "with no provider call. At most 32 cards."
                ),
            },
            "choice_confidence_threshold": {
                "type": "number",
                "minimum": 0,
                "maximum": 1,
                "default": DEFAULT_SESSION_SEARCH_CHOICE_CONFIDENCE_THRESHOLD,
                "description": "Uncalibrated local policy threshold; below this the tool fail-opens to FTS order.",
            },
            "winning_probability_threshold": {
                "type": "number",
                "minimum": 0,
                "maximum": 1,
                "default": DEFAULT_SESSION_SEARCH_WINNING_PROBABILITY_THRESHOLD,
                "description": "Uncalibrated local policy threshold for the winning Choice mass; below this fail-opens.",
            },
            "max_card_chars": {
                "type": "integer",
                "minimum": 64,
                "maximum": MAX_SESSION_SEARCH_CARD_CHARS,
                "default": DEFAULT_MAX_CARD_CHARS,
                "description": "Per-card text cap after redaction before the card is sent to Jev.",
            },
            "pick_match_message": {
                "type": "boolean",
                "default": True,
                "description": "When true and the winner has message anchors with previews, run an optional second Choice.",
            },
            "public_or_sanitized_data_ack": _ACKNOWLEDGEMENT,
            "deadline_seconds": _DEADLINE,
        },
        "required": ["query", "candidates"],
        "additionalProperties": False,
    },
}
