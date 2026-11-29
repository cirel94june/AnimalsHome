"""Personal work scratchpad: named text pages, exact edits, bounded recovery.
No memory extraction, scheduling, model invocation, or credentials.
"""
from uuid import uuid4
from studio_projects import Conflict, _text

MAX_BODY = 6000
MAX_PAGES = 40
HISTORY = 10

class Notebook:
    def __init__(self, ledger, actor):
        self.ledger = ledger
        self.actor = _text(actor,128)
        with ledger._db() as db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS studio_notebook (
                id TEXT PRIMARY KEY, actor TEXT NOT NULL, title TEXT NOT NULL,
                body TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
                archived INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
              );
              CREATE TABLE IF NOT EXISTS studio_notebook_history (
                page_id TEXT NOT NULL REFERENCES studio_notebook(id),
                revision INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
                archived INTEGER NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY(page_id,revision)
              );
            """)

    def list(self):
        with self.ledger._db() as db:
            return [dict(r) for r in db.execute(
                """SELECT id,title,revision,updated_at,length(body) AS chars
                   FROM studio_notebook WHERE actor=? AND archived=0
                   ORDER BY updated_at DESC,rowid DESC""",(self.actor,))]

    def _page(self,db,page_id):
        row=db.execute("SELECT * FROM studio_notebook WHERE actor=? AND id=?",
                       (self.actor,page_id)).fetchone()
        if row is None: raise KeyError("page unavailable")
        return dict(row)

    def read(self,page_id):
        with self.ledger._db() as db:
            return self._page(db,page_id)

    def create(self,title,body):
        title=_text(title,120)
        body=_text(body,MAX_BODY)
        pid=uuid4().hex
        with self.ledger._db() as db:
            db.execute("BEGIN IMMEDIATE")
            count=db.execute("SELECT count(*) FROM studio_notebook WHERE actor=? AND archived=0",
                             (self.actor,)).fetchone()[0]
            if count>=MAX_PAGES: raise ValueError("archive an obsolete page first")
            db.execute("INSERT INTO studio_notebook(id,actor,title,body) VALUES(?,?,?,?)",
                       (pid,self.actor,title,body))
        return {"id":pid,"revision":0}

    def _change(self,page_id,revision,change):
        if type(revision) is not int or revision<0: raise ValueError("invalid revision")
        with self.ledger._db() as db:
            db.execute("BEGIN IMMEDIATE")
            old=self._page(db,page_id)
            if old["archived"]: raise ValueError("page archived")
            if old["revision"]!=revision: raise Conflict("read current page before editing")
            title,body,archived=change(old)
            db.execute("""INSERT INTO studio_notebook_history
                (page_id,revision,title,body,archived,updated_at) VALUES(?,?,?,?,?,?)""",
                (page_id,revision,old["title"],old["body"],old["archived"],old["updated_at"]))
            db.execute("""UPDATE studio_notebook SET title=?,body=?,archived=?,
                revision=revision+1,updated_at=CURRENT_TIMESTAMP WHERE id=? AND actor=?""",
                (title,body,archived,page_id,self.actor))
            db.execute("DELETE FROM studio_notebook_history WHERE page_id=? AND revision<?",
                       (page_id,revision-HISTORY+1))
        return {"id":page_id,"revision":revision+1}

    def edit(self,page_id,revision,old_text,new_text):
        if not isinstance(old_text,str) or not old_text or not isinstance(new_text,str):
            raise ValueError("exact nonempty old text required")
        def change(page):
            if page["body"].count(old_text)!=1: raise Conflict("text must match exactly once")
            return page["title"],_text(page["body"].replace(old_text,new_text,1),MAX_BODY),0
        return self._change(page_id,revision,change)

    def archive(self,page_id,revision):
        return self._change(page_id,revision,lambda p:(p["title"],p["body"],1))

def spec(name,description,properties):
    return {"type":"function","name":name,"description":description,
            "inputSchema":{"type":"object","properties":properties,
            "required":list(properties),"additionalProperties":False}}

S={"type":"string"}
R={"type":"integer","minimum":0}
NOTEBOOK_TOOLS=[
    spec("work_notes_list","查看自己笔记目录，每次10页；offset从0开始。",{"offset":R}),
    spec("work_notes_read","按页读取自己的工作笔记。",{"page_id":S}),
    spec("work_notes_create","随手记一页真正有用的工作笔记，非必需。",{"title":S,"body":S}),
    spec("work_notes_edit","按当前版本精确替换一段文字，不必重写整页。",{"page_id":S,"revision":R,"old_text":S,"new_text":S}),
    spec("work_notes_archive","收起已过时的笔记，保留内容，不再显示在默认目录。",{"page_id":S,"revision":R})
]
class NotebookTools:
    def __init__(self,ledger,actor):
        self.book=Notebook(ledger,actor)
    def page_index(self,offset):
        if type(offset) is not int or not 0<=offset<=MAX_PAGES:
            raise ValueError("invalid offset")
        rows=self.book.list()
        return {"pages":rows[offset:offset+10],"next_offset":offset+10 if offset+10<len(rows) else None}
    def dispatch(self,name,args):
        actions={"work_notes_list":(self.page_index,{"offset"}),
                 "work_notes_read":(self.book.read,{"page_id"}),
                 "work_notes_create":(self.book.create,{"title","body"}),
                 "work_notes_edit":(self.book.edit,{"page_id","revision","old_text","new_text"}),
                 "work_notes_archive":(self.book.archive,{"page_id","revision"})}
        if name not in actions or not isinstance(args,dict) or set(args)!=actions[name][1]:
            raise ValueError("invalid notebook tool arguments")
        return actions[name][0](**args)

def work_notebook(actor):
    from config import DATA_DIR
    from repair_context import repair_names
    from studio_projects import ProjectLedger
    if actor not in set(repair_names())-{"system","user"}:
        raise ValueError("not a configured animal")
    return NotebookTools(ProjectLedger(DATA_DIR/"family-studio"/"projects.sqlite3"),actor)
