"""Small, numeric usage receipt for one reply; never store provider payloads."""
import math

import usage_log
from cache_read_usage import reported_cache_read


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0 or value > 9007199254740991 or not math.isfinite(value) or value != int(value):
        return None
    return int(value)


def observe(meta, reported):
    receipt = meta.setdefault('_reply_usage', {
        'calls': 0, 'reported_calls': 0, 'cache_reported_calls': 0, 'output_reported_calls': 0,
        'input_tokens': 0, 'output_tokens': 0, 'cache_read_tokens': 0,
        'cache_creation_reported_calls': 0, 'cache_creation_tokens': 0,
        'reasoning_reported_calls': 0, 'reasoning_tokens': 0,
    })
    receipt['calls'] += 1 + (_number(meta.pop('_reply_extra_calls', 0)) or 0)
    if not reported:
        return
    prompt = _number(meta.get('prompt_tokens'))
    if prompt is None:
        return
    raw = meta.get('raw')
    raw = raw if isinstance(raw, dict) else {}
    reported_read = reported_cache_read(raw)
    native = usage_log._input_excludes_cache(raw)
    write_candidates = [raw.get(key) for key in (
        'cache_creation_input_tokens', 'cache_write_input_tokens') if key in raw]
    creation = raw.get('cache_creation')
    if isinstance(creation, dict):
        parts = [_number(creation[key]) for key in (
            'ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens') if key in creation]
        if parts:
            if native:
                write_candidates.append(sum(parts) if all(x is not None for x in parts) else None)
            else:
                write_candidates.extend(parts)
    for key in ('prompt_tokens_details', 'input_tokens_details'):
        detail = raw.get(key)
        if isinstance(detail, dict):
            write_candidates.extend(detail.get(child) for child in (
                'cache_creation_tokens', 'cache_write_tokens') if child in detail)
    write_values = [_number(value) for value in write_candidates]
    consistent_write = (write_values[0] if write_values and None not in write_values
                        and len(set(write_values)) == 1 else None)
    if native:
        read = _number(raw.get('cache_read_input_tokens'))
        write = _number(raw.get('cache_creation_input_tokens'))
        if read is None or write is None or reported_read != read or consistent_write != write:
            return  # Without a reliable denominator, leave this call unreported.
        prompt = _number(prompt + read + write)
        if prompt is None:
            return
    receipt['reported_calls'] += 1
    receipt['input_tokens'] += prompt
    output = _number(meta.get('completion_tokens'))
    if output is not None:
        receipt['output_reported_calls'] += 1
        receipt['output_tokens'] += output
    if reported_read is not None and reported_read <= prompt:
        receipt['cache_reported_calls'] += 1
        receipt['cache_read_tokens'] += reported_read
    if native:
        receipt['cache_creation_reported_calls'] += 1
        receipt['cache_creation_tokens'] += write
    elif write_values and None not in write_values:
        receipt['cache_creation_reported_calls'] += 1
        receipt['cache_creation_tokens'] += usage_log.cache_tokens(raw)[1]
    details = raw.get('completion_tokens_details') or {}
    reasoning = _number(details.get('reasoning_tokens')) if isinstance(details, dict) else None
    if reasoning is None:
        reasoning = _number(raw.get('reasoning_output_tokens'))
    if reasoning is not None:
        receipt['reasoning_reported_calls'] += 1
        receipt['reasoning_tokens'] += reasoning


def attachments(meta):
    receipt = (meta or {}).get('_reply_usage')
    if not receipt:
        return []
    # Explicit allowlist: no raw usage, model credentials, prompts or reasoning.
    keys = ('calls', 'reported_calls', 'cache_reported_calls', 'output_reported_calls', 'input_tokens',
            'output_tokens', 'cache_read_tokens', 'cache_creation_reported_calls',
            'cache_creation_tokens', 'reasoning_reported_calls', 'reasoning_tokens')
    item = {'type': 'reply_usage', **{key: receipt[key] for key in keys}}
    trace = (meta or {}).get('_cache_request_shape')
    if isinstance(trace, dict):
        allowed = (
            'provider', 'model', 'scope', 'conversation_id', 'route_id', 'context_limit', 'messages',
            'fixed_messages', 'fixed_bytes', 'fixed_id', 'request_bytes', 'approx_tokens', 'stream',
            'same_fixed_prefix', 'shared_prefix_messages', 'shared_content_prefix_messages',
            'marked_messages', 'options_id',
        )
        item['cache_debug'] = {key: trace[key] for key in allowed if key in trace}
    sections = (meta or {}).get("_context_sections")
    if isinstance(sections, dict):
        from cache_request_trace import CONTEXT_SECTIONS
        clean_sections = {}
        for key in CONTEXT_SECTIONS:
            value = sections.get(key)
            if isinstance(value, dict):
                chars, size = _number(value.get("chars")), _number(value.get("bytes"))
                if chars is not None and size is not None:
                    clean_sections[key] = {"chars": chars, "bytes": size}
        if clean_sections:
            item["context_sections"] = clean_sections
    for key in ("codex_prompt_chars", "codex_prompt_bytes"):
        value = _number((meta or {}).get(key))
        if value is not None:
            item[key] = value
    session_mode = (meta or {}).get("codex_session_mode")
    if session_mode in ("new", "resumed", "ephemeral", "resume_fallback"):
        item["codex_session_mode"] = session_mode
    session_reason = (meta or {}).get("codex_session_reason")
    if session_reason in ("no_confirmed_thread", "fixed_context_changed", "idle_expired",
                          "turn_limit", "history_changed", "saved_reply_not_next",
                          "no_new_messages", "context_budget", "validated_continuation"):
        item["codex_session_reason"] = session_reason
    ephemeral_reason = (meta or {}).get("codex_ephemeral_reason")
    if session_mode == "ephemeral" and ephemeral_reason in (
            "route_disallowed", "disabled", "missing_room", "not_seeded",
            "superseded_generation", "attachments", "context_shape",
            "prompt_budget", "planner_error", "image_attachment"):
        item["codex_ephemeral_reason"] = ephemeral_reason
    sources = (meta or {}).get('usage_sources')
    if isinstance(sources, dict):
        item['usage_sources'] = {
            str(key): (str(value) if value is not None else None)
            for key, value in sources.items()
        }
    return [item]
