import ast
import json
from pathlib import Path
import unittest

from rich_ui_prompt import PROMPT, add_rich_ui_prompt
from rich_ui_protocol import quarantine

ROOT=Path(__file__).parent

class PromptTests(unittest.TestCase):
    def test_example_is_valid_protocol(self):
        q=quarantine(PROMPT)
        self.assertIsNotNone(q.block)
        self.assertEqual(json.loads(q.block)["children"][0]["id"],"activity")

    def test_prefix_stable_and_idempotent(self):
        original={"role":"user","content":"existing","_context":"abilities"}
        live={"role":"user","content":"live dynamic","_context":"live"}
        messages=[original,{"role":"assistant","content":"ack"},live]
        add_rich_ui_prompt(messages)
        first=[dict(x) for x in messages]
        add_rich_ui_prompt(messages)
        self.assertEqual(messages,first)
        self.assertEqual(original["content"],"existing")
        self.assertEqual(messages[-1],live)
        self.assertIn(PROMPT,messages[0]["content"])

    def test_no_abilities_adds_stable_pair(self):
        old=[{"role":"user","content":"hi"}];messages=list(old)
        add_rich_ui_prompt(messages)
        self.assertEqual(messages[0]["content"],PROMPT)
        self.assertEqual(messages[1]["role"],"assistant")
        self.assertEqual(messages[2:],old)

    def test_only_chat_route_callers_and_all_model_loops_wrapped(self):
        for name,count in (("chat",8),("chatroom",22)):
            tree=ast.parse((ROOT/"routes"/(name+".py")).read_text())
            wrappers=[n for n in ast.walk(tree) if isinstance(n,ast.AsyncFor)
                and isinstance(n.iter,ast.Call) and isinstance(n.iter.func,ast.Name)
                and n.iter.func.id=="isolate_model_stream"]
            self.assertEqual(len(wrappers),count)
            for loop in ast.walk(tree):
                if not isinstance(loop,ast.AsyncFor) or not isinstance(loop.iter,ast.Call):continue
                c=loop.iter
                if isinstance(c.func,ast.Name) and c.func.id in ("stream_ai","_stream_connor_model") and len(c.args)>=3:
                    self.assertFalse(isinstance(c.args[2],ast.Name) and c.args[2].id=="usage_meta")
        self.assertNotIn("rich_ui_prompt",(ROOT/"capabilities.py").read_text())
        self.assertNotIn("rich_ui_prompt",(ROOT/"schedule.py").read_text())

if __name__=="__main__":unittest.main()
