import pytest
import tg_codex_binding as b

SECRET=b"s"*32

def auth(account="fixture-account",token="fixture-token"):
    return {"auth_mode":"chatgpt","tokens":{"account_id":account,"access_token":token}}

def scope(**changes):
    args=dict(actor="connor",chat_kind="private",paired_owner_id=1234,
              sender_id=1234,chat_id=1234)
    args.update(changes)
    return b.private_scope(SECRET,**args)

def test_same_account_refresh_and_opaque_scope():
    value=b.account_binding(SECRET,auth(),auth(token="refreshed"))
    assert value==b.account_binding(SECRET,auth(token="other"),auth())
    assert len(value)==64 and "fixture" not in value
    assert value!=scope()
    assert scope()==scope()
    assert scope(paired_owner_id=1235,sender_id=1235,chat_id=1235)!=scope()

@pytest.mark.parametrize("changes",[
    {"actor":"aion"},{"actor":"ai3"},{"chat_kind":"group"},
    {"chat_id":-1234},{"chat_id":1235},{"sender_id":1235},
    {"paired_owner_id":None},{"sender_id":True},{"chat_id":"1234"}])
def test_wrong_actor_or_pairing_refused(changes):
    with pytest.raises(b.Refused):
        scope(**changes)

@pytest.mark.parametrize("value",[
    None,{},{"auth_mode":"api_key","OPENAI_API_KEY":"fixture"},
    {"auth_mode":"chatgpt","tokens":[]},
    {"auth_mode":"chatgpt","tokens":{"account_id":"fixture-account"}},
    {**auth(),"OPENAI_API_KEY":"unexpected"},
    auth(account="another-account"),auth(account=" fixture-account"),
])
def test_invalid_or_different_profile_refused(value):
    with pytest.raises(b.Refused):
        b.account_binding(SECRET,auth(),value)
    with pytest.raises(b.Refused):
        b.account_binding(SECRET,value,auth())

def test_account_and_secret_change_binding():
    assert b.account_binding(SECRET,auth(),auth())!=b.account_binding(
        SECRET,auth("other"),auth("other"))
    with pytest.raises(b.Refused):
        b.account_binding(b"short",auth(),auth())
    assert b.account_binding(SECRET,auth(),auth())!=b.account_binding(b"t"*32,auth(),auth())

def test_group_scope_distinct_from_private_and_other_groups():
    args=dict(actor="connor",paired_owner_id=1234,sender_id=2345,chat_id=-1234,chat_kind="small_group")
    small=b.group_scope(SECRET,**args)
    assert small!=scope()
    assert small!=b.group_scope(SECRET,**{**args,"chat_kind":"big_group"})
    assert small!=b.group_scope(SECRET,**{**args,"chat_id":-4321})
    assert small==b.group_scope(SECRET,**{**args,"sender_id":3456})
    for changes in ({"actor":"aion"},{"chat_id":1234},{"chat_kind":"private"},{"sender_id":-5}):
        with pytest.raises(b.Refused):b.group_scope(SECRET,**{**args,**changes})
