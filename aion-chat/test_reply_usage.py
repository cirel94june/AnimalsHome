import asyncio

import pytest

import ai_providers
import reply_usage
import usage_log


@pytest.mark.parametrize('raw,prompt,total,read', [
    ({'prompt_tokens_details': {'cached_tokens': 60}}, 100, 100, 60),
    ({'input_tokens_details': {'cached_tokens': 0}}, 100, 100, 0),
    ({'prompt_cache_hit_tokens': 70}, 100, 100, 70),
    ({'cachedContentTokenCount': 80}, 100, 100, 80),
    ({'input_tokens': 20, 'cache_read_input_tokens': 70, 'cache_creation_input_tokens': 10}, 20, 100, 70),
])
def test_provider_formats_use_total_input_including_cache(raw, prompt, total, read):
    meta = {'prompt_tokens': prompt, 'completion_tokens': 2, 'raw': raw}
    reply_usage.observe(meta, True)
    receipt = reply_usage.attachments(meta)[0]
    assert receipt['input_tokens'] == total
    assert receipt['cache_read_tokens'] == read
    assert receipt['cache_reported_calls'] == 1
    assert 'raw' not in receipt


@pytest.mark.parametrize('raw', [{}, {'cached_tokens': None}, {'cached_tokens': -1}, {'cached_tokens': 101}])
def test_missing_or_invalid_cache_is_not_a_reported_zero(raw):
    meta = {'prompt_tokens': 100, 'raw': raw}
    reply_usage.observe(meta, True)
    assert reply_usage.attachments(meta)[0]['cache_reported_calls'] == 0


def test_real_wrapper_aggregates_and_does_not_reuse_stale_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(usage_log, 'USAGE_DB', tmp_path/'usage.db')
    monkeypatch.setitem(ai_providers.MODELS, 'test-receipt', {'provider': 'custom_openai', 'model': 'test'})
    responses = iter([
        {'prompt_tokens': 100, 'completion_tokens': 2, 'raw': {'cached_tokens': 60}},
        {'prompt_tokens': 50, 'completion_tokens': 3, 'raw': {'cached_tokens': 20}},
        {},
    ])

    async def provider(messages, key, meta, *a, **kw):
        meta.update(next(responses))
        yield 'ok'

    monkeypatch.setattr(ai_providers, '_stream_ai', provider)
    meta = {}

    async def run():
        for _ in range(3):
            assert ''.join([s async for s in ai_providers.stream_ai([], 'test-receipt', meta)]) == 'ok'
    asyncio.run(run())
    receipt = reply_usage.attachments(meta)[0]
    assert (receipt['calls'], receipt['reported_calls'], receipt['cache_reported_calls']) == (3, 2, 2)
    assert (receipt['input_tokens'], receipt['cache_read_tokens'], receipt['output_tokens']) == (150, 80, 5)
    assert reply_usage.attachments({}) == []  # Old replies are not backfilled with invented numbers.


@pytest.mark.parametrize('raw,expected_prompt,expected_output', [
    ({'input_tokens': 90, 'output_tokens': 7, 'cache_read_input_tokens': 40}, 90, 7),
    ({'promptTokenCount': 80, 'candidatesTokenCount': 6, 'cachedContentTokenCount': 30}, 80, 6),
])
def test_compatible_usage_aliases_are_normalized(raw, expected_prompt, expected_output):
    meta = {}
    ai_providers._apply_openai_compatible_usage_meta(meta, raw)
    assert meta['prompt_tokens'] == expected_prompt
    assert meta['completion_tokens'] == expected_output
    assert meta['raw'] == raw


def test_late_compatible_zero_does_not_erase_cache_hit():
    meta = {}
    ai_providers._apply_openai_compatible_usage_meta(meta, {
        'prompt_tokens': 100, 'completion_tokens': 1,
        'prompt_tokens_details': {'cached_tokens': 60},
    })
    ai_providers._apply_openai_compatible_usage_meta(meta, {
        'prompt_tokens': 100, 'completion_tokens': 2,
        'prompt_tokens_details': {'cached_tokens': 0},
    })
    assert meta['raw']['prompt_tokens_details']['cached_tokens'] == 60
    assert meta['completion_tokens'] == 2


def test_cache_creation_and_reasoning_are_persisted_without_raw_payload():
    meta = {'prompt_tokens': 100, 'completion_tokens': 4, 'raw': {
        'prompt_tokens_details': {'cached_tokens': 0, 'cache_creation_tokens': 70},
        'completion_tokens_details': {'reasoning_tokens': 3},
    }}
    reply_usage.observe(meta, True)
    receipt = reply_usage.attachments(meta)[0]
    assert receipt['cache_reported_calls'] == 1
    assert receipt['cache_creation_tokens'] == 70
    assert receipt['reasoning_tokens'] == 3
    assert 'raw' not in receipt


def test_ephemeral_reason_and_content_prefix_are_persisted_without_private_data():
    meta = {'prompt_tokens': 100, 'raw': {'cached_tokens': 0},
            'codex_session_mode': 'ephemeral', 'codex_ephemeral_reason': 'attachments',
            '_cache_request_shape': {'shared_content_prefix_messages': 12,
                                     'content_ids': ['private hash'], 'prompt': 'private text'}}
    reply_usage.observe(meta, True)
    receipt = reply_usage.attachments(meta)[0]
    assert receipt['codex_ephemeral_reason'] == 'attachments'
    assert receipt['cache_debug'] == {'shared_content_prefix_messages': 12}
    meta['codex_ephemeral_reason'] = 'private text'
    assert 'codex_ephemeral_reason' not in reply_usage.attachments(meta)[0]
    meta['codex_ephemeral_reason'] = 'attachments'
    meta['codex_session_mode'] = 'resumed'
    assert 'codex_ephemeral_reason' not in reply_usage.attachments(meta)[0]
