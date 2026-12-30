"""Filter raw tool-call markup leaked into assistant text.

Small or free models occasionally ignore the offered tool schemas and write
their native tool-call syntax (``<|tool_call|>...``, ``<tool_call>...``,
``[TOOL_CALLS]...``) straight into the answer.  That markup is not a runnable
tool call — the provider already returned it as plain content — so the chat
must not show it to the Player.  The filter streams safe text through and, if
a marker appears, drops the rest of the turn and replaces it with a short
explanation.
"""

from __future__ import annotations

import re

LEAKED_TOOL_MARKUP_NOTICE = (
    "The model tried to call a tool that is not available in this chat, so "
    "its malformed reply was hidden. If you asked for current facts, check "
    "the Web Search setting in Settings, then try again."
)

# ``<|tool_call|>``-style tokens are matched generically first, then keep only
# the names that belong to tool/chat protocols.  ``<tool_call>``-style XML and
# the Hermes ``[TOOL_CALLS]`` marker are covered separately.
_SPECIAL_TOKEN_RE = re.compile(r"<\|([^|>\n]{1,80})\|>")
_XML_MARKER_RE = re.compile(
    r"</?(?:tool_call|tool_calls|function_call|function)\b[^>\n]*>",
    re.IGNORECASE,
)
_BRACKET_MARKER_RE = re.compile(r"\[TOOL_CALLS?\]", re.IGNORECASE)
_TOKEN_HINTS = (
    "tool",
    "call",
    "function",
    "search",
    "research",
    "fetch",
    "query",
    "argument",
    "parameter",
    "invoke",
    "python",
)
_XML_PREFIXES = (
    "<tool_call",
    "</tool_call",
    "<tool_calls",
    "</tool_calls",
    "<function_call",
    "</function_call",
    "<function",
    "</function",
)
_BRACKET_PREFIXES = ("[TOOL_CALLS]", "[TOOL_CALL]")


def _special_token_is_marker(match: re.Match[str]) -> bool:
    name = match.group(1).strip().lower().lstrip("/")
    return any(hint in name for hint in _TOKEN_HINTS)


def _first_marker_index(text: str) -> int | None:
    """Index of the earliest complete tool-protocol marker, if any."""
    candidates: list[int] = []
    for match in _SPECIAL_TOKEN_RE.finditer(text):
        if _special_token_is_marker(match):
            candidates.append(match.start())
    for pattern in (_XML_MARKER_RE, _BRACKET_MARKER_RE):
        match = pattern.search(text)
        if match:
            candidates.append(match.start())
    return min(candidates) if candidates else None


def _partial_marker_start(text: str) -> int:
    """Start of a trailing fragment that could still become a marker."""
    # An opened ``<|...`` without its closing ``|>`` yet.
    token_start = text.rfind("<|")
    if token_start != -1 and "|>" not in text[token_start + 2 :]:
        return token_start

    lower = text.lower()

    for prefix in _XML_PREFIXES:
        start = lower.rfind(prefix)
        if start != -1 and ">" not in text[start:]:
            return start

    # A short suffix like ``<``, ``<to`` or ``[TOOL`` may be the beginning of
    # one of the markers above.
    for marker in (*_XML_PREFIXES, *_BRACKET_PREFIXES, "<|"):
        lowered = marker.lower()
        limit = min(len(lowered), len(lower))
        for length in range(limit, 0, -1):
            if lower.endswith(lowered[:length]):
                return len(text) - length
    return len(text)


class ToolMarkupFilter:
    """Incremental filter for leaked tool-call markup in streamed content."""

    def __init__(self) -> None:
        self._buffer = ""
        self._leaked = False
        self._emitted = False

    @property
    def leaked(self) -> bool:
        return self._leaked

    def feed(self, delta: str) -> str:
        """Return the safe prefix of ``delta`` and hold any marker fragment."""
        if self._leaked:
            return ""
        if not delta:
            return ""

        self._buffer += delta
        marker_start = _first_marker_index(self._buffer)
        if marker_start is not None:
            safe = self._buffer[:marker_start]
            self._buffer = ""
            self._leaked = True
            return self._emit(safe)

        hold = _partial_marker_start(self._buffer)
        safe = self._buffer[:hold]
        self._buffer = self._buffer[hold:]
        return self._emit(safe)

    def flush(self) -> str:
        """Release held text, or the notice when markup was suppressed."""
        if self._leaked:
            self._buffer = ""
            notice = LEAKED_TOOL_MARKUP_NOTICE
            if self._emitted:
                notice = "\n\n" + notice
            self._emitted = True
            return notice
        safe = self._buffer
        self._buffer = ""
        return self._emit(safe)

    def _emit(self, text: str) -> str:
        if text:
            self._emitted = True
        return text


def sanitize_tool_markup(text: str) -> str:
    """Return ``text`` with malformed tool-call markup removed or replaced."""
    if not text:
        return ""
    tool_filter = ToolMarkupFilter()
    return tool_filter.feed(text) + tool_filter.flush()
