from dataclasses import replace
import pytest
import tg_codex_receipt as receipt
from tg_codex_transport import Result
from test_tg_codex_transport import plan

def result(total,thread="thread-1"):
    return Result("fixture reply",thread,total)

def test_new_thread_reported_usage_no_text_or_native_id():
    p=plan()
    assert receipt.usage(p,result({"inputTokens":20,"outputTokens":3,"cachedInputTokens":5,"unknown":9}))=={
        "inputTokens":20,"outputTokens":3,"cachedInputTokens":5}

def test_resume_delta_and_optional_missing_is_unknown():
    p=replace(plan(),resume_thread_id="thread-1",turns=2,
              previous_usage={"inputTokens":20,"outputTokens":3,"cachedInputTokens":5})
    assert receipt.usage(p,result({"inputTokens":32,"outputTokens":7,"reasoningOutputTokens":2}))=={
        "inputTokens":12,"outputTokens":4}

@pytest.mark.parametrize("total",[None,{},{"inputTokens":True,"outputTokens":1},
                                  {"inputTokens":-1,"outputTokens":1},
                                  {"inputTokens":20,"outputTokens":10**9+1}])
def test_bad_or_missing_usage_never_zero(total):
    assert receipt.usage(plan(),result(total)) is None

def test_regression_wrong_thread_and_missing_previous_refused():
    p=replace(plan(),resume_thread_id="thread-1",turns=2,
              previous_usage={"inputTokens":20,"outputTokens":3})
    assert receipt.usage(p,result({"inputTokens":19,"outputTokens":5})) is None
    assert receipt.usage(p,result({"inputTokens":21,"outputTokens":5},"different")) is None
    assert receipt.usage(replace(p,previous_usage=None),result({"inputTokens":21,"outputTokens":5})) is None
