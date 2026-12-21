"""Normalize only explicit, consistent cache-read token counts."""
_READ_KEYS = (
    "cache_read_input_tokens", "cachedContentTokenCount", "cached_input_tokens",
    "cached_tokens", "prompt_cache_hit_tokens",
)


def reported_cache_read(usage, *, max_tokens=9007199254740991, ints_only=False):
    """Return None for unknown, invalid or conflicting reports; zero is valid."""
    if not isinstance(usage, dict):
        return None
    values = [usage[k] for k in _READ_KEYS if k in usage]
    for k in ("prompt_tokens_details", "input_tokens_details"):
        detail = usage.get(k)
        if isinstance(detail, dict) and "cached_tokens" in detail:
            values.append(detail["cached_tokens"])
    numbers = []
    for value in values:
        valid_type = type(value) is int or (not ints_only and type(value) is float)
        if not valid_type or not 0 <= value <= max_tokens or value != int(value):
            return None
        numbers.append(int(value))
    return numbers[0] if numbers and len(set(numbers)) == 1 else None
