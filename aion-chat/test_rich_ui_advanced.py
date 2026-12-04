import json
from pathlib import Path
import unittest
from rich_ui_protocol import validate_spec
from rich_ui_stream import RichUIStream
from rich_ui_prompt import PROMPT

CASES=json.loads(Path(__file__).with_name("rich_ui_advanced_fixtures.json").read_text())

class AdvancedTests(unittest.TestCase):
    def test_shared_schema_fixtures(self):
        for case in CASES:
            with self.subTest(case=case["label"]):
                raw=json.dumps(case["spec"],ensure_ascii=False,separators=(",",":"))
                self.assertEqual(validate_spec(raw) is not None,case["valid"])
    def test_advanced_stream_keeps_data_out_of_prose(self):
        spec=CASES[0]["spec"]
        raw=json.dumps(spec,ensure_ascii=False,separators=(",",":"))
        f=RichUIStream()
        text="说明\n```aion-ui\n"+raw+"\n```\n结束"
        visible="".join(f.feed(c) for c in text)+f.finish()
        self.assertEqual(visible,"说明\n结束")
        self.assertEqual(json.loads(f.attachments()[0]["spec"]),spec)
    def test_prompt_documents_new_types(self):
        for word in ("carousel","chart","computed","ref","min max"):
            self.assertIn(word,PROMPT)

if __name__=="__main__":unittest.main()
