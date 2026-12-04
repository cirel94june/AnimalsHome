"""Owner's explicit UI progress save, scoped to an existing AI message.

No new database schema, no model invocation, no command processing.
A revision check prevents overwriting progress saved by a different device.
"""
import json
from typing import Any
from pydantic import BaseModel, Field, StrictInt
from rich_ui_protocol import validate_spec

MAX_REV = 2**31 - 1
CONTROL_TYPES = {"choice", "checkbox", "slider", "counter"}
ACTORS = {"aion","connor","ai3","ai4","ai5","ai6"}


class StateConflict(Exception):
    pass


class StateMissing(Exception):
    pass


class StateInvalid(Exception):
    pass


class UIStateRequest(BaseModel):
    spec: str = Field(max_length=16000)
    revision: StrictInt = Field(ge=0, lt=MAX_REV)
    values: dict[str, Any] = Field(max_length=80)


def validate_values(raw, values):
    spec = validate_spec(raw)
    if spec is None or not isinstance(values, dict) or len(values)>80:
        raise StateInvalid("invalid interface state")
    fields={}
    def walk(children):
        for node in children:
            if node["type"] in CONTROL_TYPES:
                fields[node["id"]]=node
            if "children" in node:
                walk(node["children"])
    walk(json.loads(spec)["children"])
    if not fields or set(values)-set(fields):
        raise StateInvalid("invalid controls")
    clean={}
    for key,val in values.items():
        field=fields[key];typ=field["type"]
        ok=(typ=="choice" and isinstance(val,str) and val in field["options"]
            or typ=="checkbox" and type(val) is bool
            or typ=="slider" and type(val) is int and field["min"]<=val<=field["max"]
            or typ=="counter" and type(val) is int and 0<=val<=100000)
        if not ok:
            raise StateInvalid("invalid control value")
        clean[key]=val
    return clean


def current_state(item):
    if set(item)-{"type","v","spec","state"} or item.get("type")!="rich_ui" or type(item.get("v")) is not int or item["v"]!=1:
        raise StateInvalid("invalid attachment")
    raw=item.get("spec")
    if validate_spec(raw) is None:
        raise StateInvalid("invalid spec")
    state=item.get("state",{"revision":0,"values":{}})
    if not isinstance(state,dict) or set(state)!={"revision","values"} or type(state["revision"]) is not int or not 0<=state["revision"]<=MAX_REV:
        raise StateInvalid("invalid state revision")
    return {"revision":state["revision"],"values":validate_values(raw,state["values"])}


async def save_state(db, kind, scope, message_id, body):
    """Own transaction, caller supplies dedicated connection; all writes scoped."""
    if kind=="conv":
        table,scope_col,actor_col,allowed="messages","conv_id","role",{"assistant"}
    elif kind=="room":
        table,scope_col,actor_col,allowed="chatroom_messages","room_id","sender",ACTORS
    else:
        raise StateInvalid("invalid chat kind")
    # Identifiers above are selected from constants, not request data.
    await db.execute("BEGIN IMMEDIATE")
    try:
        cur=await db.execute(f"SELECT {actor_col}, attachments FROM {table} WHERE id=? AND {scope_col}=?",(message_id,scope))
        row=await cur.fetchone()
        if not row or row[0] not in allowed:
            raise StateMissing("message not found")
        try:
            atts=json.loads(row[1] or "[]")
        except (ValueError,TypeError):
            raise StateMissing("interface not found")
        if not isinstance(atts,list):
            raise StateMissing("interface not found")
        candidates=[(i,x) for i,x in enumerate(atts) if isinstance(x,dict) and x.get("type")=="rich_ui"]
        if len(candidates)!=1:
            raise StateMissing("interface not found")
        idx,item=candidates[0]
        if item.get("spec")!=body.spec:
            raise StateConflict("interface changed")
        state=current_state(item)
        values=validate_values(body.spec,body.values)
        if state["revision"]!=body.revision:
            # Retry after an ambiguous response is safe, but never overwrite.
            if state["values"]==values:
                await db.rollback()
                return state
            raise StateConflict("progress changed on another device")
        if state["values"]==values:
            await db.rollback()
            return state
        new={"revision":state["revision"]+1,"values":values}
        atts[idx]={**item,"state":new}
        await db.execute(f"UPDATE {table} SET attachments=? WHERE id=? AND {scope_col}=?",(json.dumps(atts,ensure_ascii=False),message_id,scope))
        await db.commit()
        return new
    except BaseException:
        await db.rollback()
        raise
