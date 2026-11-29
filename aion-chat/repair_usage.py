"""Numeric, per-work-turn usage receipt, with no model calls or prompt storage."""
import json

FIELDS = ("inputTokens", "outputTokens", "cachedInputTokens", "reasoningOutputTokens")

def counters(value):
    if not isinstance(value, dict):
        return None
    clean = {k:value[k] for k in FIELDS
             if type(value.get(k)) is int and 0 <= value[k] <= 2**53-1}
    if not all(k in clean for k in FIELDS[:2]):
        return None
    if clean.get("cachedInputTokens",0) > clean["inputTokens"]:
        clean.pop("cachedInputTokens",None)
    return clean

class WorkUsage:
    def __init__(self, resumed=False, baseline=None):
        self.before = counters(baseline) if resumed else dict.fromkeys(FIELDS,0)
        self.total = None
        self.invalid = False
        self.notebook_calls = 0
        self.notebook_chars = 0

    def observe(self, data):
        value = counters(data.get("total")) if isinstance(data,dict) else None
        if value is None:
            return
        if self.total and any(value[k] < self.total[k] for k in FIELDS[:2]):
            self.invalid = True
        self.total = value

    def notebook(self, arguments, result):
        self.notebook_calls += 1
        self.notebook_chars += len(json.dumps(arguments,ensure_ascii=False)) + len(json.dumps(result,ensure_ascii=False))

    def receipt(self):
        result = {"notebook_calls":self.notebook_calls,"notebook_chars":self.notebook_chars,
                  "reported":False}
        if self.invalid or self.total is None or self.before is None:
            return result
        if any(self.total[k] < self.before[k] for k in FIELDS[:2]):
            return result
        for k in FIELDS:
            if k in self.total and k in self.before and self.total[k]>=self.before[k]:
                result[k]=self.total[k]-self.before[k]
        if result.get("cachedInputTokens",0)>result["inputTokens"]:
            result.pop("cachedInputTokens",None)
        result["reported"]=True
        return result

def load_baseline(store,task_id,thread_id):
    try:
        data=json.loads(store.runtime("work_usage:"+task_id) or "{}")
        if data.get("thread_id")==thread_id:
            return counters(data.get("total"))
    except (ValueError,TypeError,AttributeError):
        pass
    return None

def save_baseline(store,task_id,thread_id,total):
    store.runtime("work_usage:"+task_id,json.dumps({"thread_id":thread_id,"total":total}))
