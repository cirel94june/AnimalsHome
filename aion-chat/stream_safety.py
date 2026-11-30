"""Bounded, conservative validation for streamed model text."""

from __future__ import annotations

import asyncio
import inspect
import re
import time
import zlib
from dataclasses import dataclass
from typing import AsyncIterable, Awaitable, Callable


@dataclass(frozen=True)
class StreamSafetyPolicy:
    max_chars: int
    total_timeout: float
    idle_timeout: float = 60.0
    quarantine_chars: int = 600


@dataclass(frozen=True)
class StreamSafetyResult:
    committed_text: str
    stop_reason: str | None = None
    notice: str = ""
    diagnostic_error: str | None = None


class StreamActivity(str):
    """Upstream progress that refreshes idle time without exposing text."""

    def __new__(cls):
        return super().__new__(cls, "")


CHAT_STREAM_POLICY = StreamSafetyPolicy(
    max_chars=6_000,
    total_timeout=900.0,
    idle_timeout=300.0,
    quarantine_chars=120,
)
THEATER_STREAM_POLICY = StreamSafetyPolicy(
    max_chars=24_000,
    total_timeout=900.0,
    idle_timeout=600.0,
    quarantine_chars=120,
)


_STOP_NOTICES = {
    "quality": "回复内容异常，已自动停止生成。",
    "length": "回复内容过长，已自动停止生成。",
    "idle_timeout": "回复等待超时，已自动停止生成。",
    "total_timeout": "回复生成超时，已自动停止生成。",
    "transport": "回复连接中断，已自动停止生成。",
}
# 回复失败时按原因说清楚（验收清单 A6）：不再一律写「连接中断」。顺序有讲究：先认「没有线路」，再认 HTTP 状态码。
_FAILURE_RULES: tuple[tuple[re.Pattern, str], ...] = tuple((re.compile(p, re.I), text) for p, text in (
    (r"还没有能用的线路|未知模型|未知 provider|线路已停用|no route|model not found|model_not_found|does not exist",
     "没有可用的线路（这位 AI 没选模型，或选的线路已停用 / 不存在）"),
    (r"\b40[13]\b|unauthori[sz]ed|forbidden|invalid[ _-]?api[ _-]?key|incorrect api key|authentication|鉴权|无效的令牌|令牌|余额不足|insufficient[ _-]?(?:balance|quota)",
     "线路拒绝了请求（钥匙无效、没权限或余额不足）"),
    (r"\b429\b|rate[ _-]?limit|too many requests|usage limit|quota|限流|频率",
     "线路限流或额度用完了，稍后再试"),
    (r"\brefusal\b|refused to (?:answer|respond|comply|help)|content[ _-]?(?:filter|policy)|\bsafety\b|prohibited|moderation|违规|敏感|拒绝回答",
     "模型拒绝回答（触发了线路或模型的内容限制）"),
    (r"get file data failed|media conversion|unsupported image|invalid image|image decode|image format",
     "线路无法处理媒体附件（可能包含历史截图），请检查图片兼容性"),
    (r"\b5\d\d\b|bad gateway|service unavailable|overloaded|internal server error|upstream",
     "线路那边出错了（中转站或模型服务暂时不可用）"),
    (r"timeout|timed out|超时",
     "线路太久没有回应"),
    (r"connect|connection|refused|unreachable|name or service|getaddrinfo|dns|ssl|certificate|disconnected|"
     r"peer closed|remoteprotocol|readerror|network|网络|无法连接|连接",
     "连不上线路（中转站或网络连不通）"),
))
_SECRET = re.compile(r"(?i)(sk-[A-Za-z0-9_-]{4})[A-Za-z0-9_-]+|(bearer\s+)[^\s\"']+")


def describe_failure(detail: str | None) -> str:
    """把模型线路返回的错误归成几类人能看懂的原因；认不出就返回空串。"""
    text = str(detail or "")
    for pattern, reason in _FAILURE_RULES:
        if pattern.search(text):
            return reason
    return ""


def failure_detail_snippet(detail: str | None, limit: int = 80) -> str:
    """原始错误的短摘录（遮住钥匙），附在原因后面方便排查。"""
    text = _SECRET.sub(lambda m: (m.group(1) or m.group(2) or "") + "…", " ".join(str(detail or "").split()))
    return text if len(text) <= limit else text[: limit - 1] + "…"


_DISALLOWED_CONTROL = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f]"
)
_SURROGATE = re.compile("[\ud800-\udfff]")
_REPLACEMENT_RUN = re.compile("�{8,}")
_ESCAPED_BINARY_RUN = re.compile(
    r"(?:(?:\\x[0-9a-fA-F]{2})|(?:\\u00[0-9a-fA-F]{2})){12,}"
)
_BASE64_TOKEN = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{320,}={0,2}(?![A-Za-z0-9+/])")
_HEX_TOKEN = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{480,}(?![0-9a-fA-F])")
_PROTOCOL_LINE = re.compile(r"(?im)^\s*(?:data|event|id)\s*:")
_PROTOCOL_FIELDS = re.compile(
    r'(?i)"(?:choices|delta|finish_reason|usage|object|created|model)"\s*:'
)


def _looks_corrupt(text: str) -> bool:
    if not text:
        return False
    if (
        _DISALLOWED_CONTROL.search(text)
        or _SURROGATE.search(text)
        or _REPLACEMENT_RUN.search(text)
        or _ESCAPED_BINARY_RUN.search(text)
    ):
        return True

    for match in _BASE64_TOKEN.finditer(text):
        token = match.group(0).rstrip("=")
        if len(set(token)) >= 16:
            return True
    for match in _HEX_TOKEN.finditer(text):
        if len(set(match.group(0))) >= 8:
            return True

    protocol_lines = len(_PROTOCOL_LINE.findall(text))
    protocol_fields = len(_PROTOCOL_FIELDS.findall(text))
    if protocol_lines >= 3 and protocol_fields >= 4:
        return True

    if len(text) < 1_200:
        return False

    signals = 0
    encoded = text.encode("utf-8", errors="ignore")
    if encoded and len(zlib.compress(encoded, level=1)) / len(encoded) < 0.09:
        signals += 1

    nonempty_lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(nonempty_lines) >= 12:
        unique_ratio = len(set(nonempty_lines)) / len(nonempty_lines)
        if unique_ratio < 0.18:
            signals += 1

    unusual = sum(
        1
        for char in text
        if not (
            char.isalnum()
            or char.isspace()
            or char.isalpha()
            or char in "，。！？；：、,.!?;:'\"“”‘’()[]{}<>《》—…_-+*/=|`~@#$%^&\\"
            or ord(char) >= 0x1F000  # emoji and pictographs
        )
    )
    if unusual / len(text) > 0.55:
        signals += 1

    return signals >= 2


class StreamSafetyGuard:
    """Hold a small suffix until it is safe to expose to UI and TTS."""

    def __init__(self, policy: StreamSafetyPolicy):
        self.policy = policy
        self._buffer = ""
        self._committed_chars = 0
        self._stop_reason: str | None = None

    @property
    def stop_reason(self) -> str | None:
        return self._stop_reason

    def _stop(self, reason: str) -> None:
        self._stop_reason = reason
        self._buffer = ""

    def feed(self, text: str) -> str:
        if self._stop_reason or not text:
            return ""

        candidate = self._buffer + text
        remaining = self.policy.max_chars - self._committed_chars
        if len(candidate) > remaining:
            allowed = candidate[:max(0, remaining)]
            if _looks_corrupt(allowed):
                self._stop("quality")
                return ""
            self._stop_reason = "length"
            self._buffer = ""
            self._committed_chars += len(allowed)
            return allowed

        if _looks_corrupt(candidate):
            self._stop("quality")
            return ""

        self._buffer = candidate
        release_chars = len(self._buffer) - self.policy.quarantine_chars
        if release_chars <= 0:
            return ""

        committed = self._buffer[:release_chars]
        self._buffer = self._buffer[release_chars:]
        self._committed_chars += len(committed)
        return committed

    def finish(self) -> StreamSafetyResult:
        if self._stop_reason:
            return StreamSafetyResult(
                committed_text="",
                stop_reason=self._stop_reason,
                notice=_STOP_NOTICES[self._stop_reason],
            )

        tail = self._buffer
        self._buffer = ""
        if _looks_corrupt(tail):
            self._stop_reason = "quality"
            return StreamSafetyResult(
                committed_text="",
                stop_reason="quality",
                notice=_STOP_NOTICES["quality"],
            )
        self._committed_chars += len(tail)
        return StreamSafetyResult(committed_text=tail)


async def _deliver(
    callback: Callable[[str], object | Awaitable[object]],
    text: str,
) -> None:
    if not text:
        return
    result = callback(text)
    if inspect.isawaitable(result):
        await result


async def _close_async_iterator(iterator, source) -> None:
    close = getattr(iterator, "aclose", None) or getattr(source, "aclose", None)
    if close is not None:
        await close()


async def consume_safe_stream(
    source: AsyncIterable[str | StreamActivity],
    policy: StreamSafetyPolicy,
    on_commit: Callable[[str], object | Awaitable[object]],
    *,
    clock: Callable[[], float] = time.monotonic,
) -> StreamSafetyResult:
    """Consume a provider stream and expose only validated text."""

    guard = StreamSafetyGuard(policy)
    iterator = source.__aiter__()
    started_at = clock()
    committed_parts: list[str] = []
    diagnostic_error: str | None = None

    while guard.stop_reason is None:
        total_remaining = policy.total_timeout - (clock() - started_at)
        if total_remaining <= 0:
            guard._stop("total_timeout")
            break
        wait_seconds = min(policy.idle_timeout, total_remaining)
        try:
            chunk = await asyncio.wait_for(iterator.__anext__(), wait_seconds)
        except StopAsyncIteration:
            break
        except TimeoutError:
            reason = (
                "total_timeout"
                if clock() - started_at >= policy.total_timeout
                else "idle_timeout"
            )
            guard._stop(reason)
            break
        except Exception as error:
            diagnostic_error = str(error)
            guard._stop("transport")
            break

        if isinstance(chunk, StreamActivity):
            continue

        committed = guard.feed(chunk)
        if committed:
            committed_parts.append(committed)
            await _deliver(on_commit, committed)

    result = guard.finish()
    if result.committed_text:
        committed_parts.append(result.committed_text)
        await _deliver(on_commit, result.committed_text)

    if result.stop_reason:
        await _close_async_iterator(iterator, source)

    notice = result.notice
    if result.stop_reason == "transport":
        reason = describe_failure(diagnostic_error) or "连接中断"
        notice = f"回复失败：{reason}，已自动停止生成。"
    return StreamSafetyResult(
        committed_text="".join(committed_parts),
        stop_reason=result.stop_reason,
        notice=notice,
        diagnostic_error=diagnostic_error,
    )
