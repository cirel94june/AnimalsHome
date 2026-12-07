"""Keep spurious conversation-lock claims out of future model history.

Inspired by the Telegram bot lock_guard (PRs #13/#14). This is a
prompt-history hygiene rule, not a way to override provider refusals.
Never alter stored or displayed messages, or filter human/system turns.
"""
import re

_CLAUSES = re.compile(r"[^。！？!?\n；;，,]+")
_QUOTED = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|\x60[^\x60]*\x60|"[^"]*"')
_NEGATION = re.compile(r"没有|没|未|并非|不是|不会被|并不|不再|尚未")
_GAP = r"(?:(?!解除|解锁|恢复|取消|撤销)[^，,])"
_CN = re.compile(rf"(?:这段|本次|当前|本轮|这个|此次|本|这)?(?:对话|会话|聊天){_GAP}{{0,16}}(?:已|现已|被|进入|处于){_GAP}{{0,8}}(?:锁定|锁死)")
_EN = re.compile(r"\b(?:this|the current) (?:conversation|chat|session) (?:has been|is now|is|was) (?:permanently )?locked\b", re.I)
_AI_SENDERS = frozenset(("assistant", "aion", "connor", "ai3", "ai4", "ai5", "ai6"))


def is_false_session_lock(text):
    """Conservative explicit lock claim, not a generic refusal or technical term."""
    if not isinstance(text, str) or not text:
        return False
    for clause in _CLAUSES.findall(_QUOTED.sub("", text)):
        # A hypothetical, quoted or technical discussion is not a claim
        # that the speaker's current conversation is actually locked.
        clause = clause.strip()
        if re.match(r"^(?:假设|如果|若|当|例如|比如|测试|检查|日志|服务器|系统|文档|代码|if\b|suppose\b|the logs?\b)", clause, re.I):
            continue
        match = _CN.match(clause)
        if match and not _NEGATION.search(clause[:match.end()]):
            return True
        match = _EN.match(clause)
        if match and not re.search(r"\b(?:not|never|no)\b", clause[:match.end()], re.I):
            return True
    return False


def is_lock_history_row(row):
    """Call before rendering speaker labels or grouping turns."""
    if not isinstance(row, dict):
        return False
    sender = row.get("sender")
    is_ai = sender in _AI_SENDERS if sender is not None else row.get("role") == "assistant"
    return is_ai and is_false_session_lock(row.get("content"))


def without_ai_locks(rows):
    return [row for row in (rows or []) if not is_lock_history_row(row)]
