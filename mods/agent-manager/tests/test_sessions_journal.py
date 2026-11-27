import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from am import sessions  # noqa: E402


class JournalFormats(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["HC_DELEGATE_HOME"] = self.tmp.name
        self.addCleanup(os.environ.pop, "HC_DELEGATE_HOME", None)

    def write(self, rows):
        Path(self.tmp.name, "costs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    def test_started_and_final_lines_merge_into_one_row(self):
        self.write([
            {"event": "started", "name": "p-probe", "session": {"kind": "claude", "session": "abc"}, "parent_session": "claude:def", "ts": "2026-01-01T00:00:00"},
            {"name": "p-probe", "session": {"kind": "claude", "session": "abc"}, "end_ts": "2026-01-01T00:05:00", "ended": "finished", "ts": "2026-01-01T00:05:00"},
        ])
        rows = sessions._journal()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session"], "abc")
        self.assertEqual(rows[0]["parent_session"], "claude:def")
        self.assertTrue(rows[0]["final"])

    def test_codex_prefix_is_kept(self):
        self.write([{"name": "c", "session": {"kind": "codex", "prefix": "01a21f19-e7a7"}, "ts": "2026-01-01T00:00:00"}])
        self.assertEqual(sessions._journal()[0]["session"], "01a21f19-e7a7")

    def test_same_session_reference(self):
        self.assertTrue(sessions._same("claude:a91b2f0c-adc0", "a91b2f0c-adc0"))
        self.assertTrue(sessions._same("codex:01a21f19", "01a21f19-e7a7-73e0"))
        self.assertTrue(sessions._same("a91b", "A91B2F0C"))
        self.assertFalse(sessions._same("claude:ffff", "a91b2f0c"))
        self.assertFalse(sessions._same(None, "a91b"))
        self.assertFalse(sessions._same("claude:", "a91b"))

    def test_hc_messages_count_as_prompts(self):
        self.assertEqual(sessions._text('<hc from="t1 t1-probe">DONE probe | OK</hc>'), "DONE probe | OK")
        self.assertEqual(sessions._text("<system-reminder>x</system-reminder>"), "")


if __name__ == "__main__":
    unittest.main()
