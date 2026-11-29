"""A repair conversation may access only its explicitly linked studio project.
No shell, deployment, model calls or cross-project writes are provided here.
"""
from studio_projects import ProjectLedger
from studio_service import Principal, StudioService
from studio_tools import StudioTools

TOOL_SPECS = [
    {"type":"function","name":"studio_read_linked_project","description":"读取本维修会话关联项目的任务与近期交接。不修改数据。",
     "inputSchema":{"type":"object","properties":{},"additionalProperties":False}},
    {"type":"function","name":"studio_leave_handoff","description":"在本会话关联项目中以自己的身份保存一条确有价值的简短工作记录。不启动其他成员，不更改任务进度。",
     "inputSchema":{"type":"object","properties":{"kind":{"type":"string","enum":["idea","discussion","handoff"]},
        "body":{"type":"string","maxLength":1500}},"required":["kind","body"],"additionalProperties":False}},
]

def project_excerpt(data):
    return {"title":data["title"],"description":data["description"][:1200],
            "tasks":[{"title":t["title"],"owner":t["owner"],"status":t["status"],"result":t["result"][:300]}
                     for t in data["tasks"][:30]],
            "notes":[{"author":n["author"],"kind":n["kind"],"body":n["body"][:300]}
                     for n in data["notes"][-8:]],
            "total_tasks":len(data["tasks"]),"total_notes":len(data["notes"])}


class LinkedStudio:
    def __init__(self, ledger, project_id, actor, members):
        self.project_id=project_id
        self.tools=StudioTools(StudioService(ledger,Principal(actor,False)),members)
        self.writes=0

    def read(self):
        return project_excerpt(self.tools.read_project(self.project_id))

    def dispatch(self,name,args):
        if not isinstance(args,dict):
            raise ValueError("invalid arguments")
        if name=="studio_read_linked_project" and not args:
            return self.read()
        if name=="studio_leave_handoff" and set(args)=={"kind","body"}:
            body=args["body"]
            if not isinstance(body,str) or not 1<=len(body.strip())<=1500:
                raise ValueError("record must be 1–1500 characters")
            if self.writes>=3:
                raise ValueError("three records per work turn maximum")
            result=self.tools.add_note(self.project_id,args["kind"],body)
            self.writes+=1
            return result
        raise ValueError("unavailable tool or invalid arguments")


def linked_studio(task,actor):
    pid=task.get("studio_project_id")
    if not pid:
        return None
    from config import DATA_DIR
    from repair_context import repair_names
    members=set(repair_names())-{"system","user"}
    return LinkedStudio(ProjectLedger(DATA_DIR/"family-studio"/"projects.sqlite3"),pid,actor,members)
