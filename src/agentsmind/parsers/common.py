"""Helpers shared by the parsers. Every source file is opened read-only."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

MAX_TEXT = 20_000  # characters kept per turn; tool output beyond this is cut


def read_jsonl_tail(
    path: Path,
    offset: int,
    skip_line: Callable[[bytes], bool] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Read complete JSON lines starting at ``offset``.

    A trailing line without a newline is left for the next run (the agent may
    still be writing it). Malformed lines are skipped. Returns the records and
    the offset just after the last complete line.
    """
    records: list[dict[str, Any]] = []
    with open(path, "rb") as fh:  # read-only, binary so offsets are exact
        fh.seek(offset)
        data = fh.read()
    end = data.rfind(b"\n")
    if end < 0:
        return records, offset
    chunk = data[: end + 1]
    if offset == 0 and chunk.startswith(b"\xef\xbb\xbf"):
        chunk = chunk[3:]
    for raw in chunk.split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        if skip_line is not None and skip_line(raw):
            continue
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records, offset + end + 1


def each_record(records: Iterable[Any], handle: Callable[[Any], None]) -> int:
    """Call ``handle`` for every record; return how many had an unexpected shape.

    The agents change their formats without notice. One record we do not understand
    must cost that record, not the whole file and not the search over all agents.
    """
    skipped = 0
    for rec in records:
        try:
            handle(rec)
        except Exception:  # noqa: BLE001 - any shape error means the same thing here
            skipped += 1
    return skipped


def str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def text_of(value: Any) -> str:
    """Flatten the many shapes of 'content' into plain text."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [text_of(v) for v in value]
        return "\n".join(p for p in parts if p)
    if isinstance(value, dict):
        for key in ("text", "content", "output", "input_text", "output_text"):
            if key in value and value[key] is not None:
                return text_of(value[key])
        return ""
    return str(value)


def compact_json(value: Any, limit: int = 2000) -> str:
    try:
        s = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        s = str(value)
    return s[:limit]


def cut(text: str) -> str:
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "\n…[cut]"


_FILE_KEYS = ("file_path", "filePath", "path", "Path", "TargetFile", "AbsolutePath",
              "notebook_path", "target_file", "filename")


def files_from_args(args: Any) -> list[str]:
    """Pull file paths out of tool arguments of any agent."""
    found: list[str] = []
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (json.JSONDecodeError, ValueError):
            return _files_from_patch(args)
    if isinstance(args, dict):
        for key in _FILE_KEYS:
            v = args.get(key)
            if isinstance(v, str) and v and len(v) < 500:
                found.append(v)
        for key in ("input", "patch", "content"):
            v = args.get(key)
            if isinstance(v, str) and "*** " in v:
                found.extend(_files_from_patch(v))
    return list(dict.fromkeys(found))


def _files_from_patch(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        for prefix in ("*** Update File: ", "*** Add File: ", "*** Delete File: "):
            if line.startswith(prefix):
                out.append(line[len(prefix):].strip())
    return out


def iter_files(root: Path, pattern: str) -> Iterator[Path]:
    if not root.is_dir():
        return iter(())
    return (p for p in sorted(root.glob(pattern)) if p.is_file())
