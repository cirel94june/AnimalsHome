"""Family group likes: same-room recent messages only, no model calls."""
import json
import re

# Execute standalone directives only; strip protocol from visible output.
TOKEN = re.compile(r"\[群点赞[：:]([^\]\r\n]{1,80})\]")
LINE = re.compile(r"^\s*\[群点赞[：:]([^\]\r\n]{1,80})\]\s*$")
PREFIXES = ("[群点赞:", "[群点赞：")


def extract(text):
    names = []
    fenced = False
    for line in (text or "").splitlines():
        if re.match(r"^\s*(?:`{3,}|~{3,})", line):
            fenced = not fenced
            continue
        match = LINE.fullmatch(line)
        if match and not fenced:
            name = match[1].strip().removeprefix("@").strip()
            if name and name not in names:
                names.append(name)
    return TOKEN.sub("", text or "").strip(), names[:2]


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


async def apply(text, *, room_id, speaker, messages, names, allowed, get_db, publish):
    """Map a display name to the latest visible, eligible message.
    The model never controls the room or the identity that casts a like.
    """
    clean, requested = extract(text)
    if not allowed or not requested or room_id.startswith("billiards_"):
        return clean, False
    latest = {}
    for msg in reversed(messages[-12:]):
        sender = msg.get("sender")
        if sender == speaker or sender not in names or sender in latest:
            continue
        if not msg.get("id") or msg.get("room_id", room_id) != room_id:
            continue
        if any(isinstance(a,dict) and a.get("type")=="chatroom_reply_failure" for a in msg.get("attachments") or []):
            continue
        latest[sender] = msg["id"]
    handled = False
    for name in requested:
        matches = [actor for actor in latest if names[actor].casefold() == name.casefold()]
        if len(matches) != 1:
            continue
        target = matches[0]
        async with get_db() as db:
            import aiosqlite
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                "SELECT m.* FROM chatroom_messages m JOIN chatroom_rooms r ON r.id=m.room_id "
                "WHERE m.room_id=? AND m.id=? AND m.sender=? AND r.type='group'",
                (room_id,latest[target],target))).fetchone()
            if not row:
                continue
            try:
                attachments = json.loads(row["attachments"] or "[]")
            except (ValueError,TypeError):
                continue
            if not isinstance(attachments,list) or any(isinstance(a,dict) and a.get("type")=="chatroom_reply_failure" for a in attachments):
                continue
            reaction = next((a for a in attachments if isinstance(a,dict) and a.get("type")=="group_likes"),None)
            if reaction is None:
                reaction = {"type":"group_likes","actors":[]}
                attachments.append(reaction)
            actors = reaction.get("actors")
            if not isinstance(actors,list):
                continue
            handled = True
            if speaker in actors:
                continue
            actors.append(speaker)
            await db.execute("UPDATE chatroom_messages SET attachments=? WHERE id=? AND room_id=?",
                             (json.dumps(attachments,ensure_ascii=False),row["id"],room_id))
            await db.commit()
            result = dict(row)
            result["attachments"] = attachments
        await publish(result)
    return clean, handled
