"""Session discovery uses isolated homes and a fake terminal controller."""
import datetime
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core'))
from am import sessions


class SessionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {'HOME': str(self.home), 'AM_HOME': str(self.home / 'am'),
                                          'CODEX_HOME': str(self.home / '.codex'),
                                          'CLAUDE_CONFIG_DIR': str(self.home / '.claude'),
                                          'HC_DELEGATE_HOME': str(self.home / 'delegate'),
                                          'PATH': str(self.home / 'bin') + os.pathsep + os.environ['PATH']})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.now = time.time()
        self.sid = '01999999-aaaa-7aaa-aaaa-aaaaaaaaaaaa'
        self.cid = '01999999-bbbb-7bbb-bbbb-bbbbbbbbbbbb'
        self.folder = self.home / 'project'
        self.folder.mkdir()
        self.claude = self.home / '.claude/projects/project' / (self.cid + '.jsonl')
        self.write(self.claude, [
            {'type': 'user', 'timestamp': '2026-01-01T00:00:00Z', 'cwd': str(self.folder), 'message': {'role': 'user', 'content': '<system-reminder>ignore</system-reminder>'}},
            {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'ignore'}]}},
            {'type': 'user', 'message': {'role': 'user', 'content': '<command-name>/clear</command-name><command-args></command-args>'}},
            {'type': 'user', 'message': {'role': 'user', 'content': 'First\nquestion'}},
            {'type': 'user', 'message': {'role': 'user', 'content': 'Second question'}},
            {'type': 'ai-title', 'aiTitle': 'Old title'}, {'type': 'custom-title', 'customTitle': 'New title'}])
        self.codex = self.home / '.codex/sessions/2026/01/01' / ('rollout-test-' + self.sid + '.jsonl')
        self.write(self.codex, [
            {'type': 'session_meta', 'timestamp': '2026-01-01T00:00:00Z', 'payload': {'id': self.sid, 'cwd': str(self.home / 'missing'), 'originator': 'codex_cli_rs'}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '<environment_context>skip</environment_context>'}]}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Codex question'}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Codex question'}]}}])
        db = sqlite3.connect(self.home / '.codex/state_5.sqlite')
        db.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT, cwd TEXT, name TEXT, archived INTEGER, updated_at INTEGER)')
        db.execute('INSERT INTO threads VALUES (?, ?, ?, ?, 0, 0)', (self.sid, str(self.codex), str(self.folder), 'Thread title'))
        db.commit(); db.close()
        session_file = self.home / '.claude/sessions/4242.json'
        session_file.parent.mkdir(parents=True)
        session_file.write_text(json.dumps({'pid': 4242, 'sessionId': self.cid}))
        bin_dir = self.home / 'bin'
        bin_dir.mkdir()
        hc = bin_dir / 'hc'
        hc.write_text('#!' + sys.executable + '\nimport json,sys\nprint(json.dumps(' + repr({'terminals': [{'address': 't1', 'agent': 'claude-code'}, {'address': 't2', 'agent': 'codex'}]}) + ' if sys.argv[1] == "ls" else (' + repr({'foreground': {'pid': 4242}}) + ' if sys.argv[2] == "t1" else ' + repr({'title': 'Session ' + self.sid, 'foreground': {}}) + ')))\n')
        hc.chmod(0o755)

    def write(self, path, records):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps(r) + '\n' for r in records))

    def test_listing_and_running(self):
        result = sessions.list_sessions()['sessions']
        self.assertEqual(len(result), 2)
        rows = {r['agent']: r for r in result}
        self.assertEqual(rows['claude']['first_prompt'], 'First question')
        self.assertEqual(rows['claude']['messages'], 2)
        self.assertEqual(rows['claude']['title'], 'New title')
        self.assertEqual(rows['codex']['title'], 'Thread title')
        self.assertEqual(rows['codex']['messages'], 1)
        self.assertEqual(rows['claude']['terminal'], 't1')
        self.assertEqual(rows['codex']['terminal'], 't2')
        self.assertTrue(rows['claude']['cwd_exists'])
        self.assertFalse(rows['codex']['cwd_exists'])
        self.assertEqual(rows['codex']['resume']['argv'], ['codex', 'resume', self.sid])
        self.assertEqual(rows['claude']['resume']['argv'], ['claude', '--resume', self.cid])
        self.assertEqual(len(sessions.list_sessions(limit=1)['sessions']), 1)
        os.utime(self.claude, (self.now - 10000, self.now - 10000))
        self.assertEqual(len(sessions.list_sessions(hours=1)['sessions']), 1)

    def test_cache_reuse_and_invalidation(self):
        sessions.list_sessions()
        with patch.object(sessions, '_parse', wraps=sessions._parse) as parse:
            sessions.list_sessions()
            self.assertEqual(parse.call_count, 0)
            with self.claude.open('a') as f:
                f.write(json.dumps({'type': 'ai-title', 'aiTitle': 'Changed'}) + '\n')
            result = sessions.list_sessions()
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(next(x for x in result['sessions'] if x['agent'] == 'claude')['title'], 'Changed')

    def test_helper_grouping_and_expired(self):
        journal = self.home / 'delegate/costs.jsonl'
        now = self.claude.stat().st_mtime
        stamp = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat()
        self.write(journal, [{'session': self.sid, 'parent_session': self.cid, 'parent': 't1', 'name': 'helper', 'task': 'Do\nwork', 'model': 'gpt-test', 'effort': 'low', 'ts': stamp}])
        rows = sessions.list_sessions()['sessions']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['helpers'][0]['id'], self.sid)
        self.assertEqual(rows[0]['helpers'][0]['task'], 'Do work')
        self.assertEqual(rows[0]['helpers'][0]['resume']['argv'], ['codex', 'resume', self.sid])
        entry = json.loads(journal.read_text()); entry.pop('parent_session'); entry['ts'] = datetime.datetime.fromtimestamp(now - 500, datetime.timezone.utc).isoformat()
        self.write(journal, [entry])
        rows = sessions.list_sessions()['sessions']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['helpers'], [])

    def test_helper_metadata_and_noninteractive(self):
        journal = self.home / 'delegate/costs.jsonl'
        self.write(journal, [{'session': {'kind': 'claude', 'session': self.cid}, 'name': 'helper', 'parent': 't0', 'task': 'Task'}])
        extra = self.codex.parent / 'rollout-extra.jsonl'
        self.write(extra, [{'type': 'session_meta', 'payload': {'id': 'noninteractive', 'originator': 'exec'}},
                           {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'ignored'}}])
        rows = sessions.list_sessions()['sessions']
        self.assertEqual(len(rows), 2)
        self.assertEqual(next(r for r in rows if r['id'] == self.cid)['helper'], {'name': 'helper', 'parent': 't0', 'task': 'Task'})
