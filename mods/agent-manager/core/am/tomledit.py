"""Surgical TOML edits that keep everything we don't own byte-for-byte.

Codex rewrites parts of config.toml itself (trust, hook state), and people keep
comments there. We never re-serialize the whole file: we only replace, insert
or remove the header blocks of one table (and its subtables), or one key line.
Reading always goes through tomllib, so a block we can't find is reported
instead of guessed at.
"""

from __future__ import annotations

import json
import re
import tomllib

BARE = re.compile(r"^[A-Za-z0-9_-]+$")


class TomlLayoutError(Exception):
    pass


def quote_key(key: str) -> str:
    return key if BARE.match(key) else json.dumps(key, ensure_ascii=False)


def dotted(path) -> str:
    return ".".join(quote_key(part) for part in path)


def dump_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(dump_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{quote_key(k)} = {dump_value(v)}" for k, v in value.items()) + " }"
    raise TypeError(f"cannot write {type(value).__name__} to TOML")


def dump_table(path, table: dict) -> str:
    """`[path]` with scalar keys, then nested dicts as `[path.sub]` tables."""
    lines = [f"[{dotted(path)}]"]
    nested = []
    for key, value in table.items():
        if value is None:
            continue
        if isinstance(value, dict) and value and all(not isinstance(v, dict) for v in value.values()) and key in NESTED_AS_TABLE:
            nested.append((key, value))
        elif isinstance(value, dict) and value and any(isinstance(v, dict) for v in value.values()):
            nested.append((key, value))
        else:
            lines.append(f"{quote_key(key)} = {dump_value(value)}")
    text = "\n".join(lines) + "\n"
    for key, value in nested:
        text += "\n" + dump_table([*path, key], value)
    return text


# Subtables Codex documents as their own [a.b.env] sections.
NESTED_AS_TABLE = {"env", "http_headers", "env_http_headers", "tools"}


def _parse_header(line: str):
    """Returns (path, is_array) for a table header line, else None."""
    stripped = line.strip()
    if not stripped.startswith("["):
        return None
    is_array = stripped.startswith("[[")
    try:
        # Parse the header on its own: `[a."b c".d]` -> {"a": {"b c": {"d": {}}}}
        body = stripped[: stripped.index("]]") + 2] if is_array else stripped[: _close(stripped) + 1]
        parsed = tomllib.loads(body + ("\n" if not is_array else "\n"))
    except (tomllib.TOMLDecodeError, ValueError):
        return None
    path = []
    node = parsed
    while isinstance(node, dict) and len(node) == 1:
        key = next(iter(node))
        path.append(key)
        node = node[key]
        if isinstance(node, list):
            node = node[0] if node else {}
    return path, is_array


def _close(text: str) -> int:
    in_str = None
    for index, char in enumerate(text):
        if in_str:
            if char == in_str:
                in_str = None
        elif char in "\"'":
            in_str = char
        elif char == "]":
            return index
    raise ValueError("unterminated header")


def _blocks(text: str):
    """Yield (start_line, end_line, path) for every header block."""
    lines = text.splitlines(keepends=True)
    headers = []
    multiline = None
    for index, line in enumerate(lines):
        if multiline:
            if multiline in line:
                multiline = None
            continue
        for marker in ('"""', "'''"):
            if line.count(marker) % 2 == 1:
                multiline = marker
        if multiline:
            continue
        parsed = _parse_header(line) if line.lstrip().startswith("[") else None
        if parsed:
            headers.append((index, parsed[0]))
    for position, (start, path) in enumerate(headers):
        end = headers[position + 1][0] if position + 1 < len(headers) else len(lines)
        yield start, end, path
    return lines


def _owned(path, prefix) -> bool:
    return list(path[: len(prefix)]) == list(prefix)


def table_ranges(text: str, prefix) -> list[tuple[int, int]]:
    return [(start, end) for start, end, path in _blocks(text) if _owned(path, prefix)]


def _trim_trailing_comments(lines, start, end):
    """Comments directly above the next header belong to it, not to us."""
    while end - 1 > start and (lines[end - 1].strip().startswith("#")):
        end -= 1
    return end


def get(text: str, path):
    node = tomllib.loads(text or "")
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def replace_table(text: str, path, table: dict | None) -> str:
    """Replace `[path]` and its subtables with `table` (None removes them)."""
    text = text or ""
    lines = text.splitlines(keepends=True)
    ranges = table_ranges(text, path)
    exists = get(text, path) is not None
    if exists and not ranges:
        raise TomlLayoutError(f"{dotted(path)} is written inline or with dotted keys; edit it by hand")
    insert_at = None
    for start, end in sorted(ranges, reverse=True):
        end = _trim_trailing_comments(lines, start, end)
        insert_at = start
        del lines[start:end]
    block = dump_table(path, table) if table is not None else ""
    if insert_at is None:
        if table is None:
            return text
        body = "".join(lines)
        if body and not body.endswith("\n"):
            body += "\n"
        if body and not body.endswith("\n\n"):
            body += "\n"
        result = body + block
    else:
        if block and insert_at < len(lines) and lines[insert_at].strip():
            block += "\n"
        lines.insert(insert_at, block)
        result = "".join(lines)
    result = re.sub(r"\n{3,}", "\n\n", result)
    tomllib.loads(result)  # never write a file Codex can't read
    return result


def set_key(text: str, table_path, key: str, value) -> str:
    """Set one key inside an existing `[table_path]` header block, keeping the rest.
    `value=None` removes the key. Creates the table when it is missing."""
    text = text or ""
    lines = text.splitlines(keepends=True)
    main = [(s, e) for s, e, p in _blocks(text) if list(p) == list(table_path)]
    if not main:
        if get(text, table_path) is not None:
            raise TomlLayoutError(f"{dotted(table_path)} is written inline; edit it by hand")
        if value is None:
            return text
        return replace_table(text, table_path, {key: value})
    start, end = main[0]
    pattern = re.compile(rf"^\s*{re.escape(quote_key(key))}\s*=")
    for index in range(start + 1, end):
        if pattern.match(lines[index]):
            if value is None:
                del lines[index]
            else:
                lines[index] = f"{quote_key(key)} = {dump_value(value)}\n"
            break
    else:
        if value is not None:
            lines.insert(start + 1, f"{quote_key(key)} = {dump_value(value)}\n")
    result = "".join(lines)
    tomllib.loads(result)
    return result


def set_root_key(text: str, key: str, value) -> str:
    """Set a top-level key (before the first header). None removes it."""
    text = text or ""
    lines = text.splitlines(keepends=True)
    first_header = next((s for s, _e, _p in _blocks(text)), len(lines))
    pattern = re.compile(rf"^\s*{re.escape(quote_key(key))}\s*=")
    for index in range(first_header):
        if pattern.match(lines[index]):
            if value is None:
                del lines[index]
            else:
                lines[index] = f"{quote_key(key)} = {dump_value(value)}\n"
            break
    else:
        if value is not None:
            lines.insert(first_header if first_header == 0 else first_header, f"{quote_key(key)} = {dump_value(value)}\n")
    result = "".join(lines)
    tomllib.loads(result)
    return result
