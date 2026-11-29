import unittest
from repair_usage import WorkUsage

class WorkUsageTest(unittest.TestCase):
    def test_cumulative_not_sum(self):
        u=WorkUsage()
        u.observe({"total":{"inputTokens":100,"outputTokens":5,"cachedInputTokens":20}})
        u.observe({"total":{"inputTokens":200,"outputTokens":10,"cachedInputTokens":40}})
        self.assertEqual(u.receipt()["inputTokens"],200)
        self.assertEqual(u.receipt()["cachedInputTokens"],40)
    def test_resumed_delta(self):
        u=WorkUsage(True,{"inputTokens":200,"outputTokens":10,"cachedInputTokens":40})
        u.observe({"total":{"inputTokens":300,"outputTokens":15,"cachedInputTokens":80}})
        self.assertEqual(u.receipt()["inputTokens"],100)
        self.assertEqual(u.receipt()["cachedInputTokens"],40)
    def test_unknown_not_zero(self):
        u=WorkUsage(True)
        u.observe({"total":{"inputTokens":1000,"outputTokens":20}})
        self.assertFalse(u.receipt()["reported"])
        self.assertNotIn("inputTokens",u.receipt())
    def test_reset_and_missing(self):
        u=WorkUsage(True,{"inputTokens":200,"outputTokens":20})
        u.observe({"total":{"inputTokens":100,"outputTokens":10}})
        self.assertFalse(u.receipt()["reported"])
        self.assertFalse(WorkUsage().receipt()["reported"])
    def test_notebook_counts_no_content(self):
        u=WorkUsage()
        u.notebook({"body":"private note"},{"id":"x"})
        r=u.receipt()
        self.assertEqual(r["notebook_calls"],1)
        self.assertGreater(r["notebook_chars"],0)
        self.assertNotIn("private",str(r))
