"""Pure offline command-isolation probes; no application import or credentials."""
import json
import re
import unittest
from rich_ui_protocol import quarantine, validate_spec, FALLBACK


def spec(*children):
    return {"v":1,"title":"TEST","children":list(children)}


def fence(value):
    return '```aion-ui\n'+json.dumps(value,ensure_ascii=False)+'\n```'


class ProtocolTests(unittest.TestCase):
    def test_isolate_command_looking_text_and_url(self):
        raw=fence(spec({'type':'text','text':'[MUSIC:test] [ALARM:2026-01-01T10:00|test] [转账:20元] https://example.invalid <script>test</script>'}))
        payload=quarantine('before\n'+raw+'\nafter')
        self.assertEqual(payload.text,'before\nafter')
        self.assertIsNotNone(payload.block)
        self.assertNotRegex(payload.text,r'\[MUSIC|\[ALARM|转账|https?://|<script>')
        self.assertIn('[MUSIC:test]',payload.restore('processed'))
        self.assertEqual(quarantine(payload.restore('processed')).text,'processed')

    def test_prose_command_not_hidden(self):
        raw=fence(spec({'type':'text','text':'[MUSIC:inside]'}))
        result=quarantine('[MUSIC:outside]\n'+raw)
        self.assertEqual(re.findall(r'\[MUSIC:([^]]+)\]',result.text),['outside'])

    def test_malformed_and_truncated_blocks_are_quarantined(self):
        for raw in ('```aion-ui\n{[MUSIC:inside]}\n```','```aion-ui\n[ALARM:inside]', '```aion-ui\n'+('x'*17000)+'\n```'):
            with self.subTest(raw=raw[:30]):
                q=quarantine('before\n'+raw)
                self.assertEqual(q.text,'before');self.assertTrue(q.recognized);self.assertIsNone(q.block)
                self.assertEqual(q.restore(q.text),'before\n\n'+FALLBACK)

    def test_multiple_never_activate(self):
        raw=fence(spec({'type':'text','text':'[MUSIC:inside]'}))
        q=quarantine(raw+'\nvisible\n'+raw)
        self.assertEqual(q.text,'visible');self.assertIsNone(q.block)

    def test_non_ui_markdown_exactly_preserved(self):
        for raw in ('plain\r\ntext','```python\nprint(1)\n```','````markdown\n```aion-ui\n{}\n```\n````','> ```aion-ui\n> {}\n> ```'):
            q=quarantine(raw);self.assertFalse(q.recognized);self.assertEqual(q.text,raw);self.assertEqual(q.restore(raw),raw)

    def test_CRLF_and_long_fence(self):
        raw=fence(spec({'type':'text','text':'hello'})).replace('```','````').replace('\n','\r\n')
        self.assertIsNotNone(quarantine(raw).block)
        self.assertIsNone(quarantine(raw.replace('````','```',1).replace('````','``')).block)

    def test_strict_schema(self):
        cases=[{'type':'iframe','url':'https://example.invalid'}, {'type':'text','text':'x','onclick':'x'}, {'type':'slider','id':'s','label':'s','min':0,'max':1,'value':True}, {'type':'choice','id':'s','label':'s','options':['x','x']},{'type':'progress','label':'p','value':float('nan')},{'type':'text','text':'😀'*401},{'type':'text','text':'\ud800'}]
        for child in cases:
            with self.subTest(child=child):self.assertIsNone(validate_spec(json.dumps(spec(child))))
        self.assertIsNone(validate_spec('{"v":1,"v":1,"title":"x","children":[{"type":"text","text":"x"}]}'))
        self.assertIsNone(validate_spec(json.dumps(spec(*[{'type':'text','text':'x'}]*81))))
        nested={'type':'text','text':'x'}
        for _ in range(8):nested={'type':'card','children':[nested]}
        self.assertIsNone(validate_spec(json.dumps(spec(nested))))

    def test_valid_controls_and_canonical_roundtrip(self):
        data=spec({'type':'choice','id':'pick','label':'Pick','options':['A','B']}, {'type':'slider','id':'qty','label':'Q','min':0,'max':10,'value':3}, {'type':'checkbox','id':'tick','label':'T','value':False}, {'type':'counter','id':'count','label':'C','value':0})
        raw=validate_spec(json.dumps(data));self.assertEqual(json.loads(raw),data)
        self.assertEqual(validate_spec(raw),raw)

if __name__=='__main__':unittest.main()
