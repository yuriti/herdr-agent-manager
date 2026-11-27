import unittest
from unittest import mock

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from am import sessions  # noqa: E402


class ArgvSessions(unittest.TestCase):
    def test_ids_from_live_agent_command_lines(self):
        ps = "\n".join([
            "/usr/bin/claude --session-id 11111111-2222-3333-4444-555555555555 --allowed x",
            "claude --resume AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
            "codex resume 01a21f0c-b261-7c50-8921-2aaac6084dd3",
            "vim --session-id 99999999-2222-3333-4444-555555555555",
        ])
        with mock.patch.object(sessions.subprocess, "run", return_value=mock.Mock(stdout=ps)):
            found = sessions._argv_sessions()
        self.assertEqual(found, {"11111111-2222-3333-4444-555555555555",
                                 "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                                 "01a21f0c-b261-7c50-8921-2aaac6084dd3"})

    def test_ps_failure_means_nothing_found(self):
        with mock.patch.object(sessions.subprocess, "run", side_effect=OSError):
            self.assertEqual(sessions._argv_sessions(), set())


if __name__ == "__main__":
    unittest.main()
