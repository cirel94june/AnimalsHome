"""Stable, chat-only instructions for the display-only UI protocol."""
PROMPT = (
    "【互动界面】当你觉得卡片、数据展示、选择题、小表单或互动小玩具比纯文字更有趣/清楚时，"
    "可以自己决定在正常聊天正文后附一个独立的 aion-ui 代码围栏。普通闲聊不必使用。"
    "正文保留一句清楚的说明，围栏里只写完整JSON，不写HTML、JS、链接或真实操作指令。需要搜索或调用工具时，先完成工具步骤再生成界面，不要同一回复混合。"
    "示例：\n```aion-ui\n"
    '{"v":1,"title":"今晚做什么","children":[{"type":"choice","id":"activity","label":"选一个","options":["读书","散步"]}]}'
    "\n```\n"
    "可组合：card/stack/row/grid/details（children，可选title；details必须有title）；"
    "heading/text/caption（text）；stat（label,value字符串）；progress（label,value为0到100）；"
    "choice（id,label,options字符串数组，可选value）；checkbox（id,label,value布尔）；"
    "slider（id,label,min,max,value整数）；counter（id,label,value非负整数）。"
    "carousel（children为2到8页，可选title）；chart（label,kind为bar/line,points为2到12个{label,value}非负数）；"
    "computed（label,expr，可选suffix、decimals 0到3、cases按lte升序的{lte,text}、otherwise）。"
    "expr是数字、[\"ref\",控件id]或[运算符,左表达式,右表达式]，运算符仅+ - * / min max；可引用slider/counter/checkbox（勾选=1），不能写JS。例：[\"+\",50,[\"*\",[\"ref\",\"food\"],0.5]]。"
    "id须唯一英文标识，选项2到8个，最多80个节点、7层。尽量精简到4000字符以内；每条回复最多一块，必须闭合。"
    "这些交互不会执行付款、设备控制，也不会自动告诉你她点了什么。她可以保存进度，或主动把结果填入当前聊天输入框，确认发送后你才会收到。"
)


def add_rich_ui_prompt(messages: list) -> None:
    """Attach to the stable abilities prefix of interactive chat contexts only.

    Do not place this in the global capability builder: background and other
    model consumers do not all use the chat UI isolation/attachment pipeline.
    """
    for index, message in enumerate(messages):
        if (isinstance(message, dict) and message.get("role")=="user"
                and message.get("_context")=="abilities"):
            content=message.get("content")
            if not isinstance(content,str):
                continue
            if PROMPT not in content:
                messages[index]={**message,"content":content+"\n\n"+PROMPT}
            return
    messages[:0]=[
        {"role":"user","content":PROMPT,"_context":"abilities"},
        {"role":"assistant","content":"好的，需要时我会使用。"},
    ]
