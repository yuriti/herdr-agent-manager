"""Recent resumable sessions, using bounded transcript reads and a disposable cache."""
from __future__ import annotations

import datetime
from contextlib import closing
import json
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path

from .fsutil import atomic_write
from .registry import am_home
from .usage import (CODEX_TITLE, claude_session_for_pid, codex_home,
                    codex_rollout, codex_thread_by_name)

CHUNK = 256 * 1024


def _records(path):
    """Read complete lines from the head and tail, never the middle of a large file."""
    with path.open('rb') as f:
        head = f.read(CHUNK)
        size = f.seek(0, os.SEEK_END)
        if size <= CHUNK:
            data = head
        elif size <= 2 * CHUNK:
            f.seek(CHUNK)
            data = head + f.read(CHUNK)
        else:
            f.seek(-CHUNK, os.SEEK_END)
            tail = f.read(CHUNK)
            data = head[:head.rfind(b'\n') + 1] + tail[tail.find(b'\n') + 1:]
    for line in data.splitlines():
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                yield obj
        except (ValueError, UnicodeDecodeError):
            continue


def _text(value):
    if isinstance(value, list):
        value = ' '.join(x.get('text', '') for x in value if isinstance(x, dict) and x.get('type') in ('text', 'input_text'))
    if not isinstance(value, str):
        return ''
    value = re.sub(r'<hc\b[^>]*>(.*?)</hc\s*>', r' \1 ', value, flags=re.I | re.S)   # hc send messages are real prompts
    value = re.sub(r'<system-reminder\b[^>]*>.*?</system-reminder\s*>', ' ', value, flags=re.I | re.S)
    value = re.sub(r'<(?:local-command-caveat|local-command-stdout|command-name|command-message|command-args|environment_context|instructions|user_instructions)\b[^>]*>.*?</[^>]+>', ' ', value, flags=re.I | re.S)
    value = ' '.join(value.split())
    if value.startswith(('<', '# AGENTS.md instructions', 'AGENTS.md instructions')):
        return ''
    return value


def _timestamp(value):
    try:
        return datetime.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, AttributeError):
        return None


def _parse(path, agent):
    sid = path.stem if agent == 'claude' else None
    cwd = None
    started = None
    title = None
    prompts = []
    last_prompt = None
    for record in _records(path):
        started = started or _timestamp(record.get('timestamp'))
        if agent == 'claude':
            cwd = cwd or record.get('cwd')
            if record.get('type') in ('ai-title', 'custom-title'):
                title = record.get('aiTitle') or record.get('customTitle') or title
            msg = record.get('message') or {}
            if record.get('type') != 'user' or record.get('isMeta') or not isinstance(msg, dict) or msg.get('role') != 'user':
                continue
            prompt = _text(msg.get('content'))
        else:
            payload = record.get('payload') or {}
            if record.get('type') == 'session_meta':
                if payload.get('originator') not in (None, 'codex_cli_rs'):
                    return None
                sid, cwd = payload.get('id'), payload.get('cwd')
                started = _timestamp(payload.get('timestamp')) or started
            if record.get('type') == 'event_msg' and payload.get('type') == 'user_message':
                prompt = _text(payload.get('message'))
            elif record.get('type') == 'response_item' and payload.get('type') == 'message' and payload.get('role') == 'user':
                prompt = _text(payload.get('content'))
            else:
                continue
        if prompt and (agent != 'codex' or prompt != last_prompt):
            prompts.append(prompt)
            last_prompt = prompt
    if not sid or not prompts:
        return None
    return {'agent': agent, 'id': sid, 'cwd': cwd, 'title': _text(title)[:80] or prompts[0][:80],
            'first_prompt': prompts[0][:200], 'started_ts': started, 'messages': len(prompts)}


def _running():
    result = {}
    try:
        proc = subprocess.run(['hc', 'ls', '--json'], capture_output=True, text=True, timeout=3, check=True)
        terminals = json.loads(proc.stdout).get('terminals', [])
    except (OSError, ValueError, subprocess.SubprocessError):
        return result
    for terminal in terminals:
        address = terminal.get('address')
        if not address:
            continue
        try:
            proc = subprocess.run(['hc', 'get', address, '--json'], capture_output=True, text=True, timeout=3, check=True)
            info = json.loads(proc.stdout)
            foreground = info.get('foreground') or {}
            agent = terminal.get('agent') or (info.get('status') or {}).get('app')
            if agent == 'claude-code' and foreground.get('pid'):
                session = claude_session_for_pid(int(foreground['pid'])) or {}
                sid = session.get('sessionId')
            elif agent == 'codex':
                title = info.get('title') or terminal.get('title') or ''
                match = CODEX_TITLE.search(title)
                found = codex_rollout(match.group(1).lower()) if match else codex_thread_by_name(title, foreground.get('cwd') or info.get('cwd'))
                sid = found[1] if found else None
            else:
                continue
            if sid:
                result[sid] = address
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            continue
    return result


SESSION_ARG = re.compile(r'(?:--session-id[ =]|--resume[ =]|\bresume )([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})', re.I)


def _argv_sessions():
    """Session ids named in live claude/codex command lines (background jobs, terminals outside Herdr)."""
    try:
        proc = subprocess.run(['ps', '-axo', 'command='], capture_output=True, text=True, timeout=3, check=True)
    except (OSError, subprocess.SubprocessError):
        return set()
    found = set()
    for line in proc.stdout.splitlines():
        if 'claude' in line or 'codex' in line:
            found.update(m.lower() for m in SESSION_ARG.findall(line))
    return found


CACHE_VERSION = 2   # bump when _parse changes, so cached rows are parsed again


def _same(value, sid):
    """A journal session reference ("<id>", "claude:<id>", "codex:<id prefix>") names session sid."""
    if not isinstance(value, str) or not value or not sid:
        return False
    ref = value.split(':', 1)[1] if value.split(':', 1)[0] in ('claude', 'codex') and ':' in value else value
    return bool(ref) and sid.lower().startswith(ref.lower())


def _journal():
    """One row per helper session: its "started" line merged with its final line."""
    path = Path(os.environ.get('HC_DELEGATE_HOME') or Path.home() / '.config/herdr-delegate') / 'costs.jsonl'
    merged = {}
    try:
        with path.open() as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                session = row.get('session')
                ref = None
                if isinstance(session, dict):
                    ref = session.get('session') or session.get('prefix')
                elif isinstance(session, str):
                    ref = session
                if not ref:
                    continue
                key = (row.get('name'), ref)
                final = row.get('event') != 'started' or merged.get(key, {}).get('final', False)
                merged[key] = {**merged.get(key, {}), **{k: v for k, v in row.items() if v is not None}, 'session': ref, 'final': final}
    except OSError:
        return []
    return list(merged.values())


def _names():
    try:
        with closing(sqlite3.connect((codex_home() / 'state_5.sqlite').resolve().as_uri() + '?mode=ro', uri=True, timeout=0.3)) as db:
            return dict(db.execute('SELECT id, name FROM threads WHERE name IS NOT NULL').fetchall())
    except sqlite3.Error:
        return {}


def list_sessions(hours=72, limit=40):
    cache_path = am_home() / 'state/sessions-cache.json'
    try:
        cache = json.loads(cache_path.read_text())
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}
    new_cache, sessions = {}, []
    cutoff = time.time() - hours * 3600
    sources = [(Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude') / 'projects', '*/*.jsonl', 'claude'),
               (codex_home() / 'sessions', '**/rollout-*.jsonl', 'codex')]
    for root, pattern, agent in sources:
        for path in root.glob(pattern):
            try:
                st = path.stat()
                if st.st_mtime < cutoff:
                    continue
                key = str(path)
                signature = [CACHE_VERSION, st.st_mtime_ns, st.st_size]
                entry = cache.get(key)
                if not isinstance(entry, dict) or entry.get('signature') != signature:
                    entry = {'signature': signature, 'data': _parse(path, agent)}
                new_cache[key] = entry
                if entry.get('data'):
                    sessions.append({**entry['data'], 'last_ts': st.st_mtime})
            except OSError:
                continue
    try:
        atomic_write(cache_path, json.dumps(new_cache, ensure_ascii=False), mode=0o600)
    except OSError:
        pass
    names, running, journal, live_args = _names(), _running(), _journal(), _argv_sessions()
    for entry in journal:   # Codex helpers are journalled by an id prefix: use the full id when we know it
        full = next((x['id'] for x in sessions if _same(entry['session'], x['id'])), None)
        if full:
            entry['session'] = full
    by_id = {r['session']: r for r in journal}
    for row in sessions:
        sid, cwd, agent = row['id'], row['cwd'], row['agent']
        if agent == 'codex' and names.get(sid):
            row['title'] = _text(names[sid])[:80] or row['title']
        row['cwd_exists'] = bool(cwd and Path(cwd).is_dir())
        row['terminal'] = running.get(sid)
        row['running'] = bool(row['terminal']) or sid.lower() in live_args
        helper = by_id.get(sid)
        row['helper'] = {k: helper.get(k) for k in ('name', 'parent', 'task')} if helper else None
        row['resume'] = {'argv': ['claude', '--resume', sid] if agent == 'claude' else ['codex', 'resume', sid], 'folder': cwd}
        row['helpers'] = []
    sessions.sort(key=lambda r: r['last_ts'], reverse=True)
    session_map = {s['id']: s for s in sessions}
    nested = set()
    for parent in sessions:
        for entry in journal:
            child = session_map.get(entry['session'])
            if entry['session'] == parent['id']:
                continue
            matched = _same(entry.get('parent_session'), parent['id']) if entry.get('parent_session') else bool(parent['terminal'] and entry.get('parent') == parent['terminal'])
            if not matched:
                continue
            nested.add(entry['session'])
            ended = entry.get('end_ts') or entry.get('ended_at') or (entry.get('ts') if entry.get('final') else None)
            ended = _timestamp(ended) if isinstance(ended, str) else ended
            if not isinstance(ended, (int, float)) and child:   # no final line: it died silently
                ended = child.get('last_ts')
            if isinstance(ended, (int, float)) and abs(ended - parent['last_ts']) <= 120:
                if not child:
                    model = entry.get('model') or ''
                    agent = 'claude' if model.startswith('claude') else 'codex'
                    cwd = entry.get('cwd')
                    sid = entry['session']
                    child = {'id': sid, 'agent': agent, 'cwd': cwd, 'cwd_exists': bool(cwd and Path(cwd).is_dir()),
                             'resume': {'argv': ['claude', '--resume', sid] if agent == 'claude' else ['codex', 'resume', sid], 'folder': cwd}}
                parent['helpers'].append({'name': entry.get('name'), 'agent': child['agent'], 'id': child['id'],
                                          'cwd': child['cwd'], 'cwd_exists': child['cwd_exists'],
                                          'model': entry.get('model'), 'effort': entry.get('effort'),
                                          'task': _text(entry.get('task'))[:200], 'resume': child['resume']})
                nested.add(child['id'])
    return {'sessions': [s for s in sessions if s['id'] not in nested][:max(0, limit)]}
