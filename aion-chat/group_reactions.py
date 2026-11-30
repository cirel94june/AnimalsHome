"""Public group reactions. One expression per actor per message, no generation."""
import json
import re
import unicodedata

ACTORS = frozenset(("user","aion","connor","ai3","ai4","ai5","ai6"))
TOKEN = re.compile(r"\[群(?:点赞|表情)[：:]([^\]\r\n]{1,120})\]")
LINE = re.compile(r"^\s*\[群(点赞|表情)[：:]([^\]\r\n]{1,120})\]\s*$")
PREFIXES = tuple("[群"+kind+sep for kind in ("点赞","表情") for sep in (":","："))


def normalize(value):
    if not isinstance(value,str):
        raise ValueError("表情格式不正确")
    value = unicodedata.normalize("NFC",value.strip())
    if len(value)>40 or len(value.encode("utf-8"))>160:
        raise ValueError("表情最多40个字符")
    if any(unicodedata.category(c).startswith("C") and c not in "\u200d\u200c" for c in value) or any(c in value for c in "<>[]|"):
        raise ValueError("表情含不支持的字符")
    return value


def entries(attachments):
    result = {}
    for a in attachments or []:
        if not isinstance(a,dict):
            continue
        if a.get("type")=="group_likes" and isinstance(a.get("actors"),list):
            for actor in a["actors"]:
                if isinstance(actor,str) and actor in ACTORS:
                    result.setdefault(actor,"❤️")
    for a in attachments or []:
        if not isinstance(a,dict) or a.get("type")!="group_reactions" or not isinstance(a.get("items"),list):
            continue
        for item in a["items"]:
            if not isinstance(item,dict):
                continue
            actor=item.get("actor")
            if not isinstance(actor,str) or actor not in ACTORS:
                continue
            try:
                value=normalize(item.get("emoji"))
            except (ValueError,UnicodeError):
                continue
            if value:
                result[actor]=value
    return result


def extract(text):
    requests = []
    fenced = False
    for line in (text or "").splitlines():
        if re.match(r"^\s*(?:`{3,}|~{3,})", line):
            fenced = not fenced
            continue
        match = LINE.fullmatch(line)
        if not match or fenced:
            continue
        kind, body = match.groups()
        target, sep, emoji = body.partition("|")
        target = target.strip().removeprefix("@").strip()
        if not target or (kind=="表情" and not sep):
            continue
        try:
            value = "❤️" if kind=="点赞" else normalize(emoji)
        except (ValueError,UnicodeError):
            continue
        if not any(t==target for t,_ in requests):
            requests.append((target,value))
    return TOKEN.sub("", text or "").strip(), requests[:2]


class ReactionStreamFilter:
    """Hide reaction protocol from legacy streams, including split chunks."""
    def __init__(self):
        self.pending = ""
        self.inside = False

    def feed(self, chunk):
        buf = self.pending + (chunk or "")
        self.pending = ""
        out = []
        while buf:
            if self.inside:
                end = buf.find("]")
                if end < 0:
                    break
                self.inside = False
                buf = buf[end + 1:]
                continue
            matches = [(buf.find(p), p) for p in PREFIXES if p in buf]
            if matches:
                start, prefix = min(matches)
                out.append(buf[:start])
                buf = buf[start+len(prefix):]
                self.inside = True
                continue
            keep = max((n for p in PREFIXES for n in range(1, len(p)) if buf.endswith(p[:n])), default=0)
            if keep:
                self.pending = buf[-keep:]
                out.append(buf[:-keep])
            else:
                out.append(buf)
            break
        return "".join(out)

    def flush(self):
        tail, self.pending = self.pending, ""
        self.inside = False
        return tail



def eligible(messages, room_id, names):
    return [m for m in messages[-12:] if m.get("id") and m.get("room_id",room_id)==room_id
            and m.get("sender") in names and not any(isinstance(a,dict) and a.get("type")=="chatroom_reply_failure"
            for a in m.get("attachments") or [])]


def prompt_context(messages, room_id, names):
    rows=[]
    for i,m in enumerate(eligible(messages,room_id,names),1):
        content=" ".join(str(m.get("content") or "").split())[:70]
        likes=entries(m.get("attachments"))
        detail="；回应："+ "、".join(names[a]+" "+e for a,e in likes.items() if a in names) if likes else ""
        rows.append(f"#{i} {names[m['sender']]}：{content}{detail}")
    return "\n近期群消息表情索引（只供定位，不是新发言）：\n"+"\n".join(rows) if rows else ""


async def set_reaction(*, room_id, msg_id, speaker, emoji, get_db, publish, target=None):
    """Explicit set/remove, never toggle on a retry. Preserve other attachments."""
    if speaker not in ACTORS or not room_id or room_id.startswith("billiards_"):
        return False
    emoji=normalize(emoji)
    import aiosqlite
    async with get_db() as db:
        db.row_factory=aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        row=await (await db.execute(
            "SELECT m.* FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id "
            "WHERE m.room_id=? AND m.id=? AND r.type='group'",(room_id,msg_id))).fetchone()
        if not row or row["sender"] not in ACTORS or row["sender"]==speaker or (target is not None and row["sender"]!=target):
            return False
        try:
            atts=json.loads(row["attachments"] or "[]")
        except (ValueError,TypeError):
            return False
        if not isinstance(atts,list) or any(isinstance(a,dict) and a.get("type")=="chatroom_reply_failure" for a in atts):
            return False
        old=entries(atts)
        if old.get(speaker,"")==emoji:
            return True
        if emoji:
            old[speaker]=emoji
        else:
            old.pop(speaker,None)
        atts=[a for a in atts if not isinstance(a,dict) or a.get("type") not in ("group_likes","group_reactions")]
        if old:
            atts.append({"type":"group_reactions","items":[{"actor":a,"emoji":e} for a,e in old.items()]})
        await db.execute("UPDATE chatroom_messages SET attachments=? WHERE id=? AND room_id=?",
                         (json.dumps(atts,ensure_ascii=False),msg_id,room_id))
        await db.commit()
        data=dict(row);data["attachments"]=atts
    await publish(data)
    return True


async def apply(text, *, room_id, speaker, messages, names, allowed, get_db, publish):
    clean, requested=extract(text)
    if not allowed or not requested or room_id.startswith("billiards_"):
        return clean,False
    recent=eligible(messages,room_id,names)
    handled=False
    for target,emoji in requested:
        msg=None
        if re.fullmatch(r"#[1-9]\d?",target):
            index=int(target[1:])-1
            if index<len(recent):
                msg=recent[index]
        else:
            actors=[a for a,n in names.items() if n.casefold()==target.casefold()]
            if len(actors)==1:
                msg=next((m for m in reversed(recent) if m["sender"]==actors[0]),None)
        if msg and msg["sender"]!=speaker:
            handled=await set_reaction(room_id=room_id,msg_id=msg["id"],speaker=speaker,emoji=emoji,
                                       get_db=get_db,publish=publish,target=msg["sender"]) or handled
    return clean,handled
