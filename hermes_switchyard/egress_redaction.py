"""Redact user text before it goes to Jev.

Switchyard does not keep its own secret-pattern list. It uses the Hermes
scrubber: the public ``ctx.redact_text(text, force=True)`` on Hermes 1.0+, set
by ``register()`` through :func:`use_host_redactor`, else the egress scrubber
``agent.redact.redact_for_egress``. Both fail closed. When neither is available
(older Hermes), callers get ``None`` and send only non-text metadata.

The Hermes scrubber targets credentials. Switchyard adds masks for shapes
it does not cover: lowercase secret assignments/flags (including numeric
values such as ``token=999999``, ``pin=4321``, ``otp=123456``, ``passcode``,
and ``secret``) and Luhn-valid payment card numbers. Masking never blocks, so
a false match costs one hidden word and the decision still runs. All patterns
are bounded.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from .host_compat import host_attr

REDACTION_UNAVAILABLE_REASON = "redaction_unavailable"
_HERMES_UNAVAILABLE_MARKER = "[redaction-unavailable]"

_redactor: Callable[[str], str] | None = None
_redactor_loaded = False
_host_redactor: Callable[[str], str] | None = None


def _load_redactor() -> Callable[[str], str] | None:
    global _redactor, _redactor_loaded
    if _host_redactor is not None:
        return _host_redactor
    if not _redactor_loaded:
        redact_for_egress = host_attr("agent.redact", "redact_for_egress")
        _redactor = redact_for_egress if callable(redact_for_egress) else None
        _redactor_loaded = True
    return _redactor


def use_host_redactor(redactor: Callable[[str], str] | None) -> None:
    """Prefer the plugin context's public redactor over the ``agent.redact`` fallback.

    Passing ``None`` clears any previously registered host redactor so subsequent
    registrations or tests fall back cleanly instead of keeping a stale context.
    """
    global _host_redactor
    _host_redactor = redactor if callable(redactor) else None


# Bounded: 13-19 digits with optional single space/dash separators. Linear time.
_CARD_RE = re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])")
# Mirrors Hermes' egress bearer sweep, which ``ctx.redact_text`` does not run.
_BEARER_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])(bearer\s+)[A-Za-z0-9._~+/-]{20,}=*")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(authorization[ \t]*[:=][ \t]*(?:(?:bearer|basic|token)[ \t]+)?)"
    r"(?![<$%{*\[])([^\s\"'`,;()\[\]{}]{1,256})"
)


_PIN_OTP_SUFFIXES: frozenset[str] = frozenset(
    {"code", "num", "number", "val", "value", "digit", "digits", "secret", "token", "key"}
)
_AUTH_ONLY_SUFFIXES: frozenset[str] = frozenset({"code", "secret", "token", "key"})
_NON_SECRET_PIN_WORDS: frozenset[str] = frozenset(
    {
        "alpin",
        "backspin",
        "bobbypin",
        "bootp",
        "bowlingpin",
        "chinquapin",
        "clothespin",
        "cotterpin",
        "crankpin",
        "dowelpin",
        "flatspin",
        "hairpin",
        "hatpin",
        "kingpin",
        "linchpin",
        "lupin",
        "lynchpin",
        "ninepin",
        "outspin",
        "overpin",
        "overspin",
        "pippin",
        "pistonpin",
        "prepin",
        "pushpin",
        "repin",
        "rollingpin",
        "safetypin",
        "sidespin",
        "spin",
        "stickpin",
        "tailspin",
        "tenpin",
        "terpin",
        "terrapin",
        "tiepin",
        "topspin",
        "underpin",
        "underspin",
        "unpin",
        "wheelspin",
        "wristpin",
    }
)
_HARDWARE_PIN_PREFIXES: frozenset[str] = frozenset(
    {
        "adc",
        "analog",
        "audio",
        "bl",
        "blue",
        "board",
        "boot",
        "btn",
        "button",
        "buzzer",
        "can",
        "ce",
        "chip",
        "clk",
        "clock",
        "cs",
        "csn",
        "dac",
        "data",
        "dc",
        "debug",
        "dht",
        "digital",
        "dio",
        "dir",
        "display",
        "echo",
        "en",
        "enable",
        "encoder",
        "fan",
        "gnd",
        "gpio",
        "green",
        "hall",
        "heater",
        "i2c",
        "in",
        "input",
        "int",
        "interrupt",
        "io",
        "ir",
        "irq",
        "latch",
        "lcd",
        "led",
        "lora",
        "mic",
        "miso",
        "mosi",
        "motor",
        "neo",
        "oled",
        "onewire",
        "out",
        "output",
        "pir",
        "pixel",
        "power",
        "pump",
        "pwm",
        "pwr",
        "red",
        "relay",
        "rf",
        "rgb",
        "rst",
        "rx",
        "sck",
        "scl",
        "sclk",
        "sda",
        "sensor",
        "servo",
        "speaker",
        "spi",
        "ss",
        "status",
        "step",
        "strap",
        "switch",
        "temp",
        "tft",
        "touch",
        "trig",
        "trigger",
        "tx",
        "uart",
        "vcc",
        "wake",
        "wakeup",
    }
)
_LABEL_SPLIT_RE = re.compile(r"[_.-]+")
_KEY_CLEAN_RE = re.compile(r"[^A-Za-z0-9_.-]+$")
_PIN_OTP_SUFFIX_RE = (
    r"(?:[_-]?(?:code|num(?:ber)?|val(?:ue)?|digit(?:s)?|secret|token|key))"
)
_SECRET_WORD = (
    r"(?:pass(?:word|wd|phrase|code)|pwd|secret|token|"
    r"api[_-]?key|access[_-]?key|private[_-]?key|credentials?|"
    r"(?:pin|otp|totp|hotp)(?:" + _PIN_OTP_SUFFIX_RE + r")?)"
)
_ASSIGN_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])([A-Za-z0-9_.-]{0,40}" + _SECRET_WORD + r"[\"']?\]?\s{0,3}[:=]\s{0,3}[\"']?)"
    r"(?![<$%{*])([^\s\"'`,;()\[\]{}]{1,256})"
)
_FLAG_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9-])(--?[A-Za-z0-9_-]{0,40}" + _SECRET_WORD + r"[= ]\s{0,3}[\"']?)"
    r"(?![<$%{*-])([^\s\"'`,;()\[\]{}]{1,256})"
)


def _is_non_secret_pin_label(prefix: str) -> bool:
    """Exclude English words ending in ``pin`` (e.g. ``spin``) and GPIO pin settings (e.g. ``led_pin``)."""
    label = _KEY_CLEAN_RE.sub("", prefix).lstrip("-").lower()
    if not label:
        return False
    tokens = [tok for tok in _LABEL_SPLIT_RE.split(label) if tok]
    if not tokens:
        return False

    suffix = ""
    if len(tokens) >= 2 and tokens[-1] in _PIN_OTP_SUFFIXES:
        suffix = tokens[-1]
        core = tokens[-2]
        preceding = tokens[:-2]
    else:
        core = tokens[-1]
        preceding = tokens[:-1]
        for candidate in _PIN_OTP_SUFFIXES:
            if core.endswith(candidate) and len(core) > len(candidate):
                stem = core[: -len(candidate)]
                if stem.endswith(("pin", "otp", "totp", "hotp")):
                    suffix = candidate
                    core = stem
                    break

    if suffix in _AUTH_ONLY_SUFFIXES:
        return False
    if core in _NON_SECRET_PIN_WORDS:
        return True
    if core.endswith("pin"):
        if core == "pin" and preceding and preceding[-1] in _HARDWARE_PIN_PREFIXES:
            return True
        if len(core) > 3 and core[:-3] in _HARDWARE_PIN_PREFIXES:
            return True
    return False


def _mask_value(match: re.Match[str]) -> str:
    value = match.group(2)
    if value == "***" or value.lower() in {"true", "false", "none", "null"}:
        return match.group(0)
    if _is_non_secret_pin_label(match.group(1)):
        return match.group(0)
    return match.group(1) + "***"


def _luhn_ok(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = ord(char) - 48
        if index % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def _mask_card(match: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    return "[card]" if _luhn_ok(digits) else match.group(0)


def _mask_auth_header(match: re.Match[str]) -> str:
    value = match.group(2)
    if value == "***" or value.lower() in {"true", "false", "none", "null"}:
        return match.group(0)
    return match.group(1) + "[redacted]"


def mask_personal_data(text: str) -> str:
    """Mask secret assignments and flags Hermes misses, card numbers, and bearer values."""
    text = _AUTH_HEADER_RE.sub(_mask_auth_header, text)
    text = _BEARER_RE.sub(r"\1[redacted]", text)
    text = _ASSIGN_RE.sub(_mask_value, text)
    text = _FLAG_RE.sub(_mask_value, text)
    return _CARD_RE.sub(_mask_card, text)


def redaction_available() -> bool:
    return _load_redactor() is not None


def redact_for_jev(text: str) -> tuple[str | None, str | None]:
    """Return ``(redacted_text, None)`` or ``(None, reason)`` when text must not be sent."""
    redactor = _load_redactor()
    if redactor is None:
        return None, REDACTION_UNAVAILABLE_REASON
    try:
        redacted = redactor(text)
    except Exception:  # noqa: BLE001 -- fail closed
        return None, REDACTION_UNAVAILABLE_REASON
    if not isinstance(redacted, str) or redacted == _HERMES_UNAVAILABLE_MARKER:
        return None, REDACTION_UNAVAILABLE_REASON
    return mask_personal_data(redacted), None


def _reset_for_tests(redactor: Callable[[str], str] | None = None, *, loaded: bool = False) -> None:
    global _redactor, _redactor_loaded, _host_redactor
    _redactor = redactor
    _redactor_loaded = loaded
    _host_redactor = None
