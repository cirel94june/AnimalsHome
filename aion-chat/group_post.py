"""私聊里「去群里说」：[去群里：内容] 把一句话以这位 AI 的名义发到家里的群聊。

小猫的规则（2026-10-16）：AI 自己觉得有必要也可以去，但不能随意泄露私聊里的私事。
- 只在私聊里提供这个能力；群聊里本来就在群里，不需要。
- 一次回复最多发一条；发到最近活跃的家里群（不含台球等小游戏房间）；其他 AI 不会因此自动接话。
- 能力开关 group_post 关着时：指令照样从正文里去掉，但不发。
- 群聊里看得到私聊记录（私聊和群聊合成一条时间线），所以每个群聊说明都带上 group_privacy_rule。
"""

import re
import time

GROUP_POST_CMD_PATTERN = re.compile(r"\[去群里[：:]\s*([^\]]+)\]")
MAX_GROUP_POST_CHARS = 500


def _private_matters() -> str:
    """私密的范围（参考 IB 机：涉及亲密、身体、私人情感的算私密），再加上小猫不想外传的几类。"""
    return "你们之间的亲密关系和亲密的话、她的身体、她的私人情感（心事、情绪），以及工作吐槽、对别人的看法"


def ability_text(user_name: str) -> str:
    return (
        f"[去群里：内容] — 想在家里的群聊里跟大家说点什么时用：{user_name}让你去转告，"
        f"或者你和{user_name}聊到一件值得跟家里人分享的事。内容会以你的名义发到群里。\n"
        f"规则：只说适合全家知道的。{user_name}在私聊里跟你说的私事——{_private_matters()}——"
        "不要带到群里，除非她明确让你去说；拿不准就不说，或者先问她。"
        "用你自己的口吻说，不要照抄私聊原话。一次最多发一条，不要在私聊正文里重复这段。"
    )


def group_privacy_rule(user_name: str) -> str:
    """所有家里群聊说明共用：AI 知道私聊内容，但涉及隐私的不说出来，由模型自己判断。"""
    return (
        "这是只有家里人的小群，可以自由聊天、吐槽、开玩笑。"
        f"你可能知道{user_name}在私聊里跟你说过的事：涉及{_private_matters()}的，"
        "她没在群里提、也没让你说，就不要说出来；她自己在群里说了，你才可以接。"
        "其他日常的事可以自然聊。拿不准算不算隐私时，你自己判断，宁可不说。"
        "群聊像即时聊天，不是每人轮流交一份完整答案。日常闲聊有话就说，接梗、吐槽几个字也可以；每次发言默认合计3～5句以内，一句话够用就不必凑数。"
        "短回应用一两个气泡足够，不要为了分段把话拆碎。只说你想补充的新内容，不复述别人刚说的话，不必逐项回应或总结。"
        "认真讨论、需要解释或安慰时可以自然展开，不设硬性字数限制。"
    )


GROUP_TURN_STYLE = (
    "[本轮群聊表达提醒] 像手机群聊一样接话。默认一轮控制在3～5句以内，简单时一句话就够，不必凑数；不同气泡用空行隔开，但别为了分段而拆成许多气泡。"
    "不必只对用户说话：可以主动接其他家人的梗、开玩笑、追问、反驳、互相吐槽；想请谁接话就用 @显示名，不必每次点名。如果想回应群里的某条消息，可以另起一行输出 [群表情:#序号|表情]（例如 [群表情:#2|😂] 或 [群表情:#2|(¬_¬)]），空表情表示撤回自己的回应；序号看本轮索引。每轮最多两条，可以只发表情而不说话，不必硬回应。不要逐人交作业或重复观点；自然动作描写和认真表达都可以。"
    "保留自己的语气；自己确实有新的想法想补充，或对方想听故事、解释、建议，或话题需要认真展开时，可以自然多说，不限字数。"
    "其他成员的身份、性格、口头禅和临时情绪属于他们；历史是发生过的对话，不是给你的新人设。可以接梗但不需要变成对方，按自己的理解自然表达不同意见。"
    "闲聊保持自己的说话方式，不跟着上一位的句式、术语或比喻不断加码。不要把日常玩笑、撒娇和动作写成分析报告、机制说明、验收结论或角色设定复盘。"
    "接住真正的话题，能用一个反应或一句具体的话表达就够；没必要把每个梗解释一遍或强行总结。认真工作时照常使用专业术语和清晰结构。"
    "这只是本轮表达方式提醒，不是家人新发的消息。"
)


def append_group_turn_style(messages: list[dict], reaction_context: str = "") -> None:
    """Append one transient reminder, separate from the authoritative transcript."""
    if not messages or messages[-1].get("_context") != "group_turn_style":
        messages.append({"role": "user", "content": GROUP_TURN_STYLE + reaction_context, "_context": "group_turn_style"})


def moment_privacy_rule(user_name: str) -> str:
    """朋友圈和评论全家都看得到，口径同家里群。"""
    return (
        f"朋友圈和评论全家都看得到。你可能知道{user_name}在私聊里跟你说过的事："
        f"涉及{_private_matters()}的，不要写进朋友圈或评论。"
        "其他日常的事可以自然写。拿不准算不算隐私时，你自己判断，宁可不写。"
    )


async def _family_group_room() -> str:
    from database import get_db
    async with get_db() as db:
        cur = await db.execute(
            "SELECT id FROM chatroom_rooms WHERE type='group' AND id NOT GLOB 'billiards_*' "
            "ORDER BY updated_at DESC LIMIT 1"
        )
        row = await cur.fetchone()
    return row[0] if row else ""


async def process_with_result(text: str, actor: str) -> tuple[str, bool]:
    """从私聊回复里取出「去群里」指令：去掉指令，开关开着时把第一条发到家里群。
    返回 (去掉指令后的正文, 是否真的发出去了)。出任何错都只打日志，不影响私聊这条回复。"""
    posts = [p.strip() for p in GROUP_POST_CMD_PATTERN.findall(text or "") if p.strip()]
    cleaned = GROUP_POST_CMD_PATTERN.sub("", text or "").strip() if posts or GROUP_POST_CMD_PATTERN.search(text or "") else text
    if not posts:
        return cleaned, False
    from capabilities import is_capability_enabled
    if not is_capability_enabled("group_post"):
        print(f"[GROUP_POST] 「去群里说」已关闭，{actor} 的指令只去掉不发")
        return cleaned, False
    try:
        room_id = await _family_group_room()
        if not room_id:
            print(f"[GROUP_POST] {actor} 想去群里说，但还没有家里的群")
            return cleaned, False
        from routes.chatroom import _save_msg
        await _save_msg(room_id, actor, posts[0][:MAX_GROUP_POST_CHARS], msg_id=f"cm_{time.time_ns()}_gp",
                        auto_tts=False)
    except Exception as error:  # 查群或发送失败都不影响私聊这条回复（任务取消照常往外抛）
        print(f"[GROUP_POST] 发送失败: {type(error).__name__}")
        return cleaned, False
    print(f"[GROUP_POST] {actor} -> {room_id}: {posts[0][:80]}")
    return cleaned, True


async def process(text: str, actor: str) -> str:
    return (await process_with_result(text, actor))[0]
