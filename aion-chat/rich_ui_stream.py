"""Incremental, bounded display-only payload isolation for chat streams.

No model calls, filesystem, network or command execution. Callers must feed
the same committed chunks to this filter *before* text-command or TTS handling,
and attach the result only when the reply is successfully completed.
"""
from contextlib import aclosing
import re

from rich_ui_protocol import OPEN, CLOSE, MAX_SPEC, validate_spec, FALLBACK
from stream_safety import StreamActivity

ATTACHMENT_TYPE = "rich_ui"
EMPTY_TEXT = "给你做了一个小界面。"
MAX_HEADER = 256
MAX_HIDDEN = 2 * MAX_SPEC + 4 * MAX_HEADER
_META_ATTACHMENT = "_rich_ui_attachment"
_META_SEEN = "_rich_ui_seen"
_ERROR_MARKER = re.compile(r"\[(?:CodexCLI|Gemini(?:CLI)?|AntigravityCLI|自定义中转站|硅基流动|中转站)?错误[^\]\n]*\]", re.I)


class RichUIStream:
    """Hold only a possible fence header, or the bounded UI payload.
    Ordinary prose is released immediately; newlines normalized to LF.
    """
    def __init__(self):
        self._line = ""
        self._plain = False
        self._discard_line = False
        self._fence = None
        self._body = []
        self._size = 0
        self._oversize = False
        self._count = 0
        self._spec = None
        self._seen_text = False
        self._cr = False
        self._finished = False
        self._accepted = False
        self._hidden = 0

    def _emit(self, text):
        if text.strip():
            self._seen_text = True
        return text

    def _close_rich(self, complete):
        self._count += 1
        self._spec = (validate_spec("\n".join(self._body))
                      if complete and not self._oversize and self._count == 1
                      else None)
        self._body = []
        self._size = 0
        self._oversize = False
        self._fence = None

    def _end_line(self, end):
        line, self._line = self._line, ""
        if self._discard_line:
            self._discard_line = False
            self._plain = False
            return ""
        if self._plain:
            self._plain = False
            return self._emit(end)
        if self._fence:
            char, length, rich = self._fence
            close = CLOSE.fullmatch(line)
            if close and close[1][0] == char and len(close[1]) >= length:
                if rich:
                    self._close_rich(True)
                    return ""
                self._fence = None
            elif rich:
                self._size += len(line) + 1
                if self._size > MAX_SPEC + 1:
                    self._oversize = True
                    self._body = []
                elif not self._oversize:
                    self._body.append(line)
                return ""
            return self._emit(line + end)
        match = OPEN.fullmatch(line)
        if match:
            # Reserve the exact protocol marker. Case/suffix variants are
            # quarantined but never activated, instead of exposing their body.
            info = match[2].strip()
            rich = match[1][0] == "`" and info.lower().startswith("aion-ui")
            self._fence = (match[1][0], len(match[1]), rich)
            if rich:
                self._oversize = info != "aion-ui"
                return ""
        return self._emit(line + end)

    def feed(self, chunk):
        if self._finished:
            raise RuntimeError("UI stream already finished")
        if not isinstance(chunk, str):
            raise TypeError("expected text")
        out = []
        # A previous CR may be followed by LF in a different provider chunk.
        for ch in chunk:
            if self._fence and self._fence[2]:
                self._hidden += 1
                if self._hidden > MAX_HIDDEN:
                    raise ValueError("UI payload exceeds stream limit")
            if ch == "\n" and self._cr:
                self._cr = False
                continue
            self._cr = ch == "\r"
            if ch in "\r\n":
                out.append(self._end_line("\n"))
                continue
            if self._discard_line:
                continue
            if self._plain:
                out.append(ch)
                if not ch.isspace():
                    self._seen_text = True
                continue
            self._line += ch
            rich = self._fence is not None and self._fence[2]
            if rich:
                if len(self._line) > MAX_SPEC + MAX_HEADER:
                    self._oversize = True
                    self._body = []
                    self._line = ""
                    self._discard_line = True
                continue
            stripped = self._line.lstrip(" ")
            indent = len(self._line) - len(stripped)
            # A normal line cannot turn into a standalone fence later.
            possible = indent <= 3 and (not stripped or stripped[0] in "`~")
            if possible and stripped:
                run = len(stripped) - len(stripped.lstrip(stripped[0]))
                possible = run >= 3 or run == len(stripped)
            if possible and len(self._line) > MAX_HEADER:
                # Fail closed on pathological fence headers instead of releasing
                # possible UI commands. A normal code block header remains tiny.
                if self._fence is None:
                    char = stripped[0]
                    self._fence = (char, 3, True)
                elif not self._fence[2]:
                    self._fence = (self._fence[0], self._fence[1], True)
                self._oversize = True
                self._line = ""
                self._discard_line = True
            elif not possible:
                self._plain = True
                out.append(self._emit(self._line))
                self._line = ""
        return "".join(out)

    def finish(self, *, success=True):
        if self._finished:
            raise RuntimeError("UI stream already finished")
        self._finished = True
        if not success:
            self._body = []
            self._spec = None
            self._line = ""
            return ""
        tail = self._end_line("") if self._line or self._plain or self._discard_line else ""
        if self._fence and self._fence[2]:
            self._close_rich(False)
        self._accepted = True
        if self._count and not self._spec:
            return tail + ("\n\n" if self._seen_text else "") + FALLBACK
        if self._spec and not self._seen_text:
            return tail + EMPTY_TEXT
        return tail

    def attachments(self):
        if not self._accepted or self._count != 1 or self._spec is None:
            return []
        return [{"type": ATTACHMENT_TYPE, "v": 1, "spec": self._spec}]


def validated_attachment(items):
    """Read only one valid server-produced UI attachment; no side effects."""
    candidates = [x for x in (items or []) if isinstance(x, dict) and x.get("type") == ATTACHMENT_TYPE]
    if len(candidates) != 1:
        return None
    item = candidates[0]
    if set(item) != {"type", "v", "spec"} or type(item.get("v")) is not int or item["v"] != 1:
        return None
    raw = validate_spec(item.get("spec"))
    return {"type": ATTACHMENT_TYPE, "v": 1, "spec": raw} if raw is not None else None


async def isolate_model_stream(source, meta, *, status_prefix, cancel_event=None):
    """Per-attempt model output wrapper, before all display/command processors.

    The provider call is constructed in the original route (usage attribution
    stays there). Hidden chunks still report StreamActivity for idle timers.
    Completion or fallback creates only a validated sidecar; cancellation,
    exceptions, provider errors, and a new attempt cannot reuse an old one.
    """
    meta.pop(_META_ATTACHMENT, None)
    meta.pop(_META_SEEN, None)
    filt = RichUIStream()
    completed = False
    error_tail = ""
    saw_error = False
    try:
        async with aclosing(source):
            async for chunk in source:
                if isinstance(chunk, StreamActivity) or not isinstance(chunk, str):
                    yield chunk
                    continue
                if status_prefix and chunk.startswith(status_prefix):
                    yield chunk
                    continue
                visible = filt.feed(chunk)
                if visible:
                    error_tail += visible
                    saw_error = saw_error or bool(_ERROR_MARKER.search(error_tail))
                    error_tail = error_tail[-512:]
                    yield visible
                elif chunk:
                    yield StreamActivity()
        ok = not saw_error and not meta.get("provider_error") and not (
            cancel_event is not None and cancel_event.is_set())
        tail = filt.finish(success=ok)
        if tail:
            yield tail
        if filt._count or filt._hidden:
            meta[_META_SEEN] = True
        if ok:
            atts = filt.attachments()
            if atts:
                meta[_META_ATTACHMENT] = atts[0]
        completed = True
    finally:
        if not completed:
            meta.pop(_META_ATTACHMENT, None)
            meta.pop(_META_SEEN, None)


def take_ui_attachments(meta, *, success=True):
    """Consume once at the final message save, not in diagnostic/log payloads."""
    if not isinstance(meta, dict):
        return []
    candidate = meta.pop(_META_ATTACHMENT, None)
    if not success or meta.get("provider_error"):
        return []
    item = validated_attachment([candidate])
    return [item] if item else []


def ui_seen(meta):
    """A transformed model reply must not be used for exact CLI resumption."""
    return isinstance(meta, dict) and bool(meta.get(_META_SEEN))


def without_ui_attachments(items):
    return [x for x in (items or []) if not isinstance(x, dict) or x.get("type") != ATTACHMENT_TYPE]
