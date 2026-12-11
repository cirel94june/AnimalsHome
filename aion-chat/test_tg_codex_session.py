"""Synthetic TG-only continuation plans; no real SDK or Telegram calls."""
import pytest

import tg_codex_session as s

A="a"*64
B="b"*64
ACCOUNT="c"*64
USAGE={"inputTokens":100,"outputTokens":5,"cachedInputTokens":30}
FIRST=[{"role":"user","content":"first private question"}]
NEXT=FIRST+[{"role":"assistant","content":"first reply"},
            {"role":"user","content":"next private question"}]


def start(reg,rows=FIRST,**changes):
    args=dict(actor="connor",chat_kind="private",scope=A,account_binding=ACCOUNT,
              model="gpt-fixture",route_revision="rev1",fixed_context="fixture persona",messages=rows)
    args.update(changes)
    return reg.begin(**args)


def confirm(reg,plan,**changes):
    args=dict(scope=plan.scope,completed=True,thread_id="thread-fixture",
              usage=USAGE,reply="first reply",committed_reply="first reply")
    args.update(changes)
    return reg.confirm(plan,**args)


def first(reg):
    plan=start(reg)
    assert not plan.resume_thread_id
    assert confirm(reg,plan)
    return plan


def test_confirmed_private_continuation_sends_only_new_rows():
    reg=s.Sessions()
    first(reg)
    plan=start(reg,NEXT)
    assert plan.resume_thread_id=="thread-fixture" and plan.turns==2
    assert plan.previous_usage==USAGE
    assert "next private question" in plan.prompt
    assert "first private question" not in plan.prompt
    assert "first reply" not in plan.prompt
    assert "fixture persona" not in plan.prompt
    for secret in ("thread-fixture","next private question",A,ACCOUNT):
        assert secret not in repr(plan)
    assert confirm(reg,plan,reply="second reply",committed_reply="second reply")


@pytest.mark.parametrize("changes",[
    {"scope":B},{"account_binding":"d"*64},{"model":"different-model"},
    {"route_revision":"rev2"},{"fixed_context":"changed persona"},
])
def test_changed_scope_account_model_route_or_context_never_resumes(changes):
    reg=s.Sessions();first(reg)
    plan=start(reg,NEXT,**changes)
    assert not plan.resume_thread_id
    assert "first private question" in plan.prompt
    assert "next private question" in plan.prompt


@pytest.mark.parametrize("actor,kind",[("aion","private"),("ai3","private"),
    ("connor","public_group"),("connor","private_group"),("connor","home")])
def test_only_fox_private_tg_scope(actor,kind):
    with pytest.raises(s.Refused,match="scope_not_supported"):
        start(s.Sessions(),actor=actor,chat_kind=kind)


@pytest.mark.parametrize("rows",[
    [{"role":"user","content":"edited"}]+NEXT[1:],
    NEXT[1:],
    FIRST+[{"role":"assistant","content":"changed saved reply"},NEXT[-1]],
    FIRST+[NEXT[1],{"role":"assistant","content":"interleaved"},NEXT[-1]],
    FIRST+[NEXT[-1]],
])
def test_edited_trimmed_missing_or_interleaved_transcript_starts_new(rows):
    reg=s.Sessions();first(reg)
    assert not start(reg,rows).resume_thread_id


@pytest.mark.parametrize("changes",[
    {"completed":False},{"committed_reply":"edited"},{"committed_reply":None},
    {"thread_id":""},{"usage":{"inputTokens":True,"outputTokens":5}},
    {"usage":{"inputTokens":10}},{"scope":B},
])
def test_missing_or_unconfirmed_receipt_never_resumes(changes):
    reg=s.Sessions();plan=start(reg)
    assert not confirm(reg,plan,**changes)
    assert not start(reg,NEXT).resume_thread_id


def test_superseded_generation_and_route_forget():
    reg=s.Sessions();first(reg)
    old=start(reg,NEXT)
    fresh=start(reg,NEXT)
    assert not fresh.resume_thread_id
    assert not confirm(reg,old)
    assert confirm(reg,fresh)
    reg.forget(A)
    assert not start(reg,NEXT+[{"role":"assistant","content":"first reply"},NEXT[-1]]).resume_thread_id


def test_native_thread_mismatch_rejected_and_separate_registries():
    reg=s.Sessions();first(reg)
    assert not start(s.Sessions(),NEXT).resume_thread_id
    plan=start(reg,NEXT)
    assert plan.resume_thread_id
    assert not confirm(reg,plan,thread_id="different-thread")
    assert not start(reg,NEXT).resume_thread_id
    reg=s.Sessions();first(reg)
    plan=start(reg,scope=B)
    assert not confirm(reg,plan)


def test_ttl_turn_cap_and_bounded_scopes(monkeypatch):
    now=[100.0]
    monkeypatch.setattr(s.time,"monotonic",lambda:now[0])
    reg=s.Sessions();first(reg)
    now[0]+=s.IDLE_SECONDS+1
    assert not start(reg,NEXT).resume_thread_id
    reg=s.Sessions();first(reg)
    monkeypatch.setattr(s,"MAX_TURNS",1)
    assert not start(reg,NEXT).resume_thread_id
    monkeypatch.setattr(s,"MAX_SCOPES",1)
    reg=s.Sessions();first(reg)
    plan=start(reg,scope=B)
    assert confirm(reg,plan,thread_id="other-thread")
    assert len(reg._states)==1 and A not in reg._states
    assert not start(reg,NEXT).resume_thread_id


def test_malformed_or_oversize_payload_refused_without_raw_text():
    reg=s.Sessions()
    for rows in ([{"role":"system","content":"not trusted"}],
                 [{"role":"user","content":"text","attachments":[]}],
                 [{"role":"user","content":[{"type":"image"}]}],
                 [{"role":"assistant","content":"no user"}],
                 [{"role":"user","content":"x"*(s.MAX_PROMPT_BYTES+1)}]):
        with pytest.raises(s.Refused):
            start(reg,rows)
    with pytest.raises(s.Refused):
        start(reg,scope="caller-picked-id")
    with pytest.raises(s.Refused):
        start(reg,account_binding="")
    with pytest.raises(s.Refused):
        start(reg,[{"role":"user","content":chr(0xd800)}])


def test_delta_budget_falls_back_to_full_without_reusing_thread(monkeypatch):
    reg=s.Sessions();first(reg)
    monkeypatch.setattr(s,"MAX_DELTA_BYTES",1)
    plan=start(reg,NEXT)
    assert not plan.resume_thread_id
    assert "first private question" in plan.prompt
