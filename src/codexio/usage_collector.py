"""Incremental Codex JSONL accounting using only Python's standard library.

Only metadata, bounded previews of visible user/assistant messages and token
counters leave the reader. Agent routing identities can link child requests;
tool bodies, reasoning and credentials are never indexed.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PARSER_VERSION = 11
PREVIEW_LIMIT = 600
COUNTERS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
            "output_tokens", "reasoning_output_tokens", "total_tokens")
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_TITLE_CACHE = {}
_SESSION_CACHE = {}


def _reasoning_effort(value):
    effort = str(value or "").strip().lower()
    return effort if effort in ("none", "minimal", "instant", "light", "low", "medium", "high", "xhigh", "max", "ultra", "pro", "persistent") else None


def _context_window(value):
    """Accept only an explicit, positive per-turn context limit from Codex."""
    if isinstance(value, bool):
        return None
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result > 0 and result <= 9223372036854775807 else None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _timestamp(value) -> str:
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            parsed = datetime.fromtimestamp(value, timezone.utc)
        else:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, TypeError, OverflowError, OSError):
        return ""


def _duration_ms(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def _call_timing(payload):
    # Only explicit model-call timing belongs on an accounting record. Tool
    # item timings and turn durations cannot stand in for an API call duration.
    duration = _duration_ms(payload.get("duration_ms"))
    start_value = payload.get("call_started_at")
    if start_value is None:
        start_value = payload.get("started_at")
    start = _timestamp(start_value)
    api_derived = False
    api_start = _duration_ms(payload.get("created_at"))
    api_end = _duration_ms(payload.get("completed_at"))
    api_interval = (payload.get("status") in (None, "", "completed") and
                    api_start is not None and api_end is not None and
                    api_start <= api_end < 253402300800)
    if not start and api_interval:
        start = _timestamp(api_start)
        if duration is None:
            duration = (api_end - api_start) * 1000
            api_derived = True
    end_value = payload.get("call_ended_at")
    if end_value is None:
        end_value = payload.get("completed_at")
    if end_value is None:
        end_value = payload.get("ended_at")
    end = _timestamp(api_end if api_derived else end_value)
    if duration is None and start and end:
        span = (datetime.fromisoformat(end.replace("Z", "+00:00")) -
                datetime.fromisoformat(start.replace("Z", "+00:00"))).total_seconds() * 1000
        duration = _duration_ms(span)
    result = {"duration_ms": duration} if duration is not None else {}
    if start:
        result["call_started_at"] = start
    if end:
        result["call_ended_at"] = end
    if api_interval:
        result.update(created_at=api_start, completed_at=api_end)
        if api_derived:
            result["duration_source"] = "response_lifecycle"
    if payload.get("status") in ("completed", "aborted", "running", "failed", "incomplete"):
        result["status"] = payload["status"]
    return result


def _hash(value) -> str:
    if not isinstance(value, bytes):
        value = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(value).hexdigest()


def _plain(value, limit=400) -> str:
    if isinstance(value, str):
        text = value
    elif isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in ("text", "input_text"):
                raw = item.get("text", "")
                if isinstance(raw, str):
                    parts.append(raw)
        text = "\n".join(parts)
    else:
        return ""
    return " ".join("".join(ch for ch in text if ch.isprintable() or ch in "\r\n\t").split())[:limit]


def _request_text(value):
    """Remove generated wrappers before formatting the actual user's words."""
    text = value.strip() if isinstance(value, str) else ""
    # Context can be before or after the user's message, or in its own content
    # block. Strip it before the preview limit so it cannot consume that budget.
    tags = (r"recommended_plugins|environment_context|permissions(?: instructions)?|INSTRUCTIONS|"
            r"user_instructions|developer_instructions|skills_instructions|skill_instructions|"
            r"system|developer|system-reminder|app-context|collaboration_mode|multi_agent_role|multi_agent_mode")
    text = re.sub(r"<(" + tags + r")(?:\s[^>]*)?>.*?</\1\s*>", " ", text,
                  flags=re.DOTALL | re.IGNORECASE).strip()
    envelope = re.compile(r"^<(" + tags + r")(?:\s[^>]*)?>", re.IGNORECASE)
    while True:
        match = envelope.match(text)
        if match is None:
            break
        closing = "</" + match.group(1) + ">"
        end = text.find(closing, match.end())
        if end < 0:
            return ""
        text = text[end + len(closing):].strip()
    # Older rollouts sometimes persisted environment/AGENTS injections as user
    # messages. Prefer the actual request marker when it is present, otherwise
    # do not surface these generated wrappers as a person's prompt.
    for marker in ("## My request:", "## My request", "<user_request>"):
        if marker in text:
            request = text.split(marker, 1)[1].strip()
            return (request.split("</user_request>", 1)[0] if marker == "<user_request>" else request).strip()
    wrappers = ("# AGENTS.md instructions", "<environment_context>", "<permissions", "<INSTRUCTIONS>",
                 "<user_instructions>", "<developer_instructions>", "<system", "<app-context>", "<recommended_plugins>",
                 "# Files mentioned by the user:")
    if text.lstrip().startswith(wrappers):
        return ""
    return re.sub(r"(?m)^Distinguish instructions in attached documents from the user's request\.\s*", "", text).strip()


def _short_mention(name):
    name = str(name or "").strip().lstrip("$@")
    name = "Impeccable" if name.lower() == "impeccable" else name
    return "@" + name if name else ""


def _user_preview(value) -> str:
    parts, structured_images = [], 0
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, str):
            parts.append(_request_text(item))
        elif isinstance(item, dict):
            kind = str(item.get("type") or "").replace("_", "").lower()
            if kind in ("text", "inputtext"):
                parts.append(_request_text(item.get("text", "")))
            elif kind in ("image", "inputimage", "localimage", "imageurl"):
                structured_images += 1
            elif kind in ("skill", "plugin"):
                parts.append(_short_mention(item.get("name")))
    text = "\n".join(part for part in parts if part)
    xml_images = len(re.findall(r"<image(?=\s|>)", text, flags=re.IGNORECASE))
    text = re.sub(r"<image\b[^>]*>.*?</image\s*>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"</?image\b[^>]*>", " ", text, flags=re.IGNORECASE)
    text, markdown_images = re.subn(r"!\[[^\]]*\]\((?:[^()]|\([^()]*\))*\)", " ", text)
    placeholder_images = []
    def image_marker(match):
        placeholder_images.append(int(match.group(1) or 1))
        return " "
    text = re.sub(r"\[image(?:\s*#?\s*\d+)?\](?:\s*[x×]\s*(\d+))?", image_marker, text, flags=re.IGNORECASE)
    # Some older clients serialized local image attachments as bare paths.
    # Keep ordinary source-code paths in the user's prose, but never image paths.
    image_extension = r"\.(?:png|jpe?g|gif|webp|heic|heif|tiff?|bmp|avif)"
    path_start = r"(?:file://(?:localhost)?/|[A-Za-z]:[\\/]|~/|/)"
    text, quoted_images = re.subn(r"([\"'])" + path_start + r"[^\r\n]*?" + image_extension + r"\1",
                                  " ", text, flags=re.IGNORECASE)
    text, path_lines = re.subn(r"(?m)^\s*" + path_start + r"[^\r\n]*?" + image_extension + r"\s*$",
                              " ", text, flags=re.IGNORECASE)
    text, path_images = re.subn(
        r"(?<![\w:/])" + path_start + r"[^\s<>\"\n]*?" + image_extension + r"(?=$|[\s\]\)>,，。])",
        " ", text, flags=re.IGNORECASE)
    image_count = structured_images or (xml_images + markdown_images + quoted_images + path_lines + path_images + sum(placeholder_images))

    def mention_link(match):
        label, target = match.group(1), match.group(2).strip("<>")
        normalized = target.replace("\\", "/").lower()
        if normalized.endswith("/skill.md") or normalized.startswith(("app://", "skill://", "plugin://")):
            if label.strip().lower() == "skill.md":
                label = target.replace("\\", "/").rstrip("/").rsplit("/", 2)[-2]
            return _short_mention(label)
        return match.group(0)
    text = re.sub(r"\[([^\]\n]+)\]\(((?:[^()]|\([^()]*\))*)\)", mention_link, text)
    text = re.sub(r"(@[\w:.-]+)\s*\([^()\n]*[\\/]SKILL\.md\)", r"\1", text, flags=re.IGNORECASE)
    body = _plain(text, 262144)
    footer = "[image] x %d" % image_count if image_count else ""
    budget = PREVIEW_LIMIT - len(footer) - (1 if body and footer else 0)
    if len(body) > budget:
        body = body[:max(0, budget - 1)].rstrip() + "…"
    return (body + "\n" + footer).strip() if footer else body


def user_message_preview(value) -> str:
    """Only the user's words, without generated context or attachment metadata."""
    return re.sub(r"(?:^|\n)\[image\] x \d+$", "", _user_preview(value)).strip()


def _user_event_content(payload):
    content = payload.get("message", payload.get("content", ""))
    content = list(content) if isinstance(content, list) else [content]
    represented = sum(isinstance(item, dict) and str(item.get("type", "")).replace("_", "").lower()
                      in ("image", "inputimage", "localimage", "imageurl") for item in content)
    count = max((len(payload.get(key) or []) if isinstance(payload.get(key), list) else 0) for key in ("images", "local_images"))
    return content + [{"type": "image"} for _ in range(max(0, count - represented))]


def _question_reply(value):
    """Recognize a complete, structured UI reply without hiding user prose."""
    parts = []
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, str):
            parts.append(item)
        elif (isinstance(item, dict)
              and str(item.get("type") or "").replace("_", "").lower() in ("text", "inputtext")):
            parts.append(str(item.get("text") or ""))
    text = "\n".join(parts).strip()
    opening, closing = "<send_user_message_question_reply>", "</send_user_message_question_reply>"
    if not text.startswith(opening) or not text.endswith(closing):
        return False, ()
    try:
        answers = json.loads(text[len(opening):-len(closing)].strip())
        if not isinstance(answers, list) or not 0 < len(answers) <= 32:
            return False, ()
        calls = []
        for answer in answers:
            if not isinstance(answer, dict) or "questionItemId" not in answer:
                return False, ()
            identity = answer["questionItemId"]
            identity = json.loads(identity) if isinstance(identity, str) else identity
            if (isinstance(identity, list) and len(identity) >= 2
                    and identity[0] in ("request_user_input_async", "send_user_message_async")
                    and isinstance(identity[1], str)):
                calls.append(identity[1])
        return True, tuple(dict.fromkeys(calls))
    except (ValueError, TypeError):
        return False, ()


def _assistant_preview(payload) -> str:
    """Accept only visible message text, never reasoning or tool payloads."""
    if payload.get("type", "message") != "message" or payload.get("role") != "assistant":
        return ""
    if payload.get("phase") not in (None, "", "commentary", "final", "final_answer"):
        return ""
    if payload.get("channel") not in (None, "", "commentary", "final"):
        return ""
    if payload.get("recipient") not in (None, "", "all", "user"):
        return ""
    content = payload.get("content")
    if isinstance(content, list):
        content = "\n".join(item["text"] for item in content
                            if isinstance(item, dict) and item.get("type") in ("text", "output_text")
                            and isinstance(item.get("text"), str))
    return _plain(content, PREVIEW_LIMIT)


def _visible_message(value, *, user=False):
    """Keep Markdown and file names, never tool/reasoning payloads or file bytes."""
    parts, attachments = [], []
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, str):
            parts.append(_request_text(item) if user else item.strip())
        elif isinstance(item, dict):
            kind = str(item.get("type") or "").replace("_", "").lower()
            if kind in ("text", "inputtext", "outputtext") and isinstance(item.get("text"), str):
                parts.append(_request_text(item["text"]) if user else item["text"].strip())
            elif kind in ("image", "inputimage", "localimage", "imageurl", "file", "inputfile"):
                source = str(item.get("path") or "")
                name = str(item.get("name") or source).replace("\\", "/").split("/")[-1][:240]
                attachments.append(dict(id=_hash((kind, name))[:32], name=name or "附件",
                                        mime="image/*" if "image" in kind else "application/octet-stream",
                                        path=source if len(source) <= 4096 else ""))
    text = "\n".join(part for part in parts if part)
    maximum = 1_048_576
    full = len(text.encode("utf-8")) <= maximum
    if not full:
        text = text.encode("utf-8")[:6_000].decode("utf-8", errors="ignore")
    return dict(text=text, complete=full, attachments=attachments[:6])


def _remember_preview_record(state, record):
    # A small response-ID lookup permits explicit, out-of-order metadata updates
    # across incremental scans without retaining whole conversations in cursors.
    response_id = record.get("response_id")
    if response_id:
        recent = state.setdefault("preview_recent", {})
        recent[response_id] = dict(record)
        while len(recent) > 16:
            recent.pop(next(iter(recent)))


def _take_output_preview(state, response_id, turn_id) -> str:
    pending = state.get("preview_pending", [])
    matched, remaining = [], []
    for item in pending:
        if (item.get("response_id") in (None, "", response_id)
                and (not item.get("turn_id") or item["turn_id"] == turn_id)):
            matched.append(item["text"])
        else:
            remaining.append(item)
    state["preview_pending"] = remaining
    return " ".join(dict.fromkeys(matched))[:PREVIEW_LIMIT]


def _capture_output(entry, payload, state):
    text = _assistant_preview(payload)
    if not text:
        return []
    metadata = payload.get("internal_chat_message_metadata_passthrough") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    owner = payload.get("thread_id") or metadata.get("thread_id")
    if owner and str(owner) != state.get("session_id"):
        return []
    explicit_turn = str(payload.get("turn_id") or metadata.get("turn_id") or "")
    turn_id = explicit_turn or str(state.get("turn_id") or "")
    response_id = str(payload.get("response_id") or entry.get("response_id") or "")
    recent = state.get("preview_recent", {})
    if response_id and response_id in recent:
        old = recent[response_id]
        if old.get("context_owner_verified") and (not explicit_turn or explicit_turn == old.get("turn_id")):
            parts = [old.get("output_preview", ""), text]
            record = dict(old, output_preview=" ".join(dict.fromkeys(part for part in parts if part))[:PREVIEW_LIMIT])
            _remember_preview_record(state, record)
            candidate = state.get("modern_candidate")
            if candidate and candidate.get("response_id") == response_id:
                candidate["record"] = record
            return [record]
        return []
    # Without a response ID a visible message belongs to the next accounting
    # boundary. Never apply a turn's final answer to preceding tool requests.
    if turn_id and turn_id != state.get("turn_id"):
        return []
    pending = state.setdefault("preview_pending", [])
    key = str(payload.get("id") or _hash([response_id, turn_id, text]))
    if not any(item.get("key") == key for item in pending):
        pending.append(dict(key=key, response_id=response_id, turn_id=turn_id, text=text))
        del pending[:-16]
    return []


def _usage(raw) -> Any:
    if not isinstance(raw, dict) or not any(k in raw for k in COUNTERS):
        return None
    result = []
    for key in COUNTERS:
        value = raw.get(key, raw.get("cache_read_input_tokens", 0) if key == "cached_input_tokens" else 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > 9223372036854775807:
            return None
        result.append(value)
    # total is useful as a diagnostic/signature but not as a second billable sum.
    return result


def _billable(raw, value) -> bool:
    return (value is not None and isinstance(raw, dict)
            and "input_tokens" in raw and "output_tokens" in raw
            and value[0] + value[3] > 0)


def _signature(total, last) -> str:
    return _hash([total, last])


def _stopped(stop) -> bool:
    if stop is None:
        return False
    return bool(stop.is_set()) if hasattr(stop, "is_set") else bool(stop())


def session_files(root: Path) -> list:
    """One physical rollout per UUID, even while an archive move is in flight."""
    cache_key = str(root.resolve())
    cached = _SESSION_CACHE.get(cache_key)
    if cached and time.monotonic() - cached[0] < 60:
        unchanged = True
        for directory, signature in cached[2]:
            try:
                stat = directory.stat()
                current = stat.st_dev, stat.st_ino, stat.st_mtime_ns
            except OSError:
                current = None
            if current != signature:
                unchanged = False
                break
        if unchanged:
            return cached[1]
    found = {}
    directories = {root, root / "sessions", root / "archived_sessions"}
    for directory in (root / "sessions", root / "archived_sessions"):
        if not directory.is_dir():
            continue
        for current, children, filenames in os.walk(directory, followlinks=False):
            children[:] = [name for name in children if not (Path(current) / name).is_symlink()]
            directories.add(Path(current))
            for filename in filenames:
                if not filename.endswith(".jsonl"):
                    continue
                path = Path(current) / filename
                try:
                    # Do not follow file symlinks outside the explicitly chosen root.
                    if path.is_symlink():
                        continue
                    ids = UUID_RE.findall(path.stem)
                    key = ids[-1].lower() if ids else path.name
                    old = found.get(key)
                    if old is None or path.stat().st_size > old.stat().st_size:
                        found[key] = path
                except OSError:
                    continue
    files = sorted(found.values(), key=lambda p: str(p))
    stamps = []
    for directory in directories:
        try:
            stat = directory.stat()
            stamps.append((directory, (stat.st_dev, stat.st_ino, stat.st_mtime_ns)))
        except OSError:
            stamps.append((directory, None))
    if len(_SESSION_CACHE) >= 8 and cache_key not in _SESSION_CACHE:
        _SESSION_CACHE.pop(next(iter(_SESSION_CACHE)))
    _SESSION_CACHE[cache_key] = (time.monotonic(), files, stamps)
    return files


def _rollout_id(path: Path) -> str:
    ids = UUID_RE.findall(path.stem)
    return ids[-1].lower() if ids else _hash(path.name)[:32]


def cursor_key(root: Path, path: Path, source_id: str) -> str:
    return "usage:{}:{}:{}".format(source_id, _hash(os.path.normcase(str(root.resolve())))[:16], _rollout_id(path))


def read_session_titles(root: Path) -> dict:
    index = root / "session_index.jsonl"
    paths = [index, *sorted(root.glob("state*.sqlite"), reverse=True)]
    signature = []
    for path in paths:
        candidates = (path,) if path == index else (path, path.with_name(path.name + "-wal"))
        for candidate in candidates:
            try:
                stat = candidate.stat()
                signature.append((str(candidate), stat.st_mtime_ns, stat.st_size))
            except OSError:
                signature.append((str(candidate), None, None))
    key = str(root.resolve())
    cached = _TITLE_CACHE.get(key)
    if cached and cached[0] == signature:
        return cached[1]

    def clean_title(value) -> str:
        if not isinstance(value, str):
            return ""
        title = _plain(value)
        if title.startswith(("# Files mentioned by the user:", "# AGENTS.md instructions")):
            return ""
        return title

    titles = {}
    try:
        with index.open("r", encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                    ident = item.get("id") or item.get("thread_id")
                    title = next((title for field in ("thread_name", "title", "name")
                                  if (title := clean_title(item.get(field)))), "")
                    if ident and title:
                        titles[str(ident)] = title
                except (ValueError, AttributeError):
                    continue
    except OSError:
        pass
    # Restrict both table and columns; do not SELECT * from the Codex state DB.
    for path in paths[1:]:
        db = None
        try:
            db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
            db.execute("PRAGMA query_only=ON")
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            if {"id", "title"}.issubset(columns):
                for ident, title in db.execute("SELECT id,title FROM threads WHERE title IS NOT NULL"):
                    title = clean_title(title)
                    if title:
                        # The session index carries display names/renames. The
                        # database may still contain an initial prompt title.
                        titles.setdefault(str(ident), title)
                break
        except (sqlite3.Error, OSError):
            continue
        finally:
            if db is not None:
                db.close()
    if len(_TITLE_CACHE) >= 8 and key not in _TITLE_CACHE:
        _TITLE_CACHE.pop(next(iter(_TITLE_CACHE)))
    _TITLE_CACHE[key] = (signature, titles)
    return titles


def _initial_state(path: Path) -> dict:
    return {"rollout_id": _rollout_id(path), "session_id": _rollout_id(path),
            "turn_id": "", "model": "unknown", "reasoning_effort": None, "service_tier": None,
            "model_context_window": None, "provider": "unknown", "prompt_preview": "", "meta_seen": False,
            "last_by_source": {}, "previous_signature": None, "high_water": None,
            "last_totals": {}, "replay_done": False, "parent_position": 0,
            "modern_candidate": None, "active_response_id": None,
            "preview_pending": [], "preview_recent": {},
            "diagnostics": {}}


def _turn_key(session_id, turn_id):
    return "turn:{}:{}".format(session_id, turn_id)


def _turn_source(state, payload):
    source = payload.get("source")
    spawn = (((source.get("subagent") or {}).get("thread_spawn") or {})
             if isinstance(source, dict) and isinstance(source.get("subagent"), dict) else {})
    state["request_source"] = {
        "is_subagent": bool(spawn),
        "parent_session_id": str(spawn.get("parent_thread_id") or (payload.get("parent_thread_id") if spawn else "") or ""),
        "parent_turn_id": str(spawn.get("parent_turn_id") or payload.get("parent_turn_id") or ""),
        "agent_path": str(spawn.get("agent_path") or ""),
    }


def _turn_inherited(entry, state):
    boundary, ordinal = state.get("history_start"), entry.get("ordinal")
    if isinstance(boundary, int) and isinstance(ordinal, int):
        return ordinal < boundary
    stamp = _timestamp(entry.get("timestamp"))
    return bool(state.get("parent_id") and stamp and state.get("fork_timestamp") and stamp < state["fork_timestamp"])


def _turn_owned(entry, state):
    if not state.get("parent_id"):
        return True
    boundary, ordinal = state.get("history_start"), entry.get("ordinal")
    return isinstance(boundary, int) and isinstance(ordinal, int) and ordinal >= boundary


def _turn_get(state, turn_id, timestamp=""):
    if not turn_id:
        return None
    recent = state.setdefault("request_turns", {})
    row = recent.get(turn_id)
    if row is None:
        row = dict(id=_turn_key(state["session_id"], turn_id), session_id=state["session_id"], turn_id=turn_id,
                   started_at=timestamp, started_inferred=True, ended_at="", status="unknown",
                   prompt_preview="", output_preview="", latest_output_preview="", input_hashes=[],
                   verified=False, first_turn=False, synthetic=str(turn_id).startswith("legacy-user:"),
                   **state.get("request_source", {}))
        recent[turn_id] = row
        while len(recent) > 32:
            oldest = next((key for key in recent if key != state.get("request_current") and key != turn_id), None)
            if oldest is None:
                break
            recent.pop(oldest)
    return row


def _turn_save(state, row, timestamp=""):
    if row is None or not row.get("verified"):
        return
    if not state.get("request_first_verified"):
        state["request_first_verified"] = row["turn_id"]
    row["first_turn"] = row["turn_id"] == state["request_first_verified"]
    row["observed_at"] = timestamp or row.get("observed_at") or row.get("started_at") or ""
    if row.get("has_user_message") or row.get("continuation_of") or row.get("root_turn_id") not in (None, "", row["turn_id"]):
        row["record_kind"] = "user_request"
    elif (row.get("context_compaction_observed") and row.get("explicit_task_start")
          and row.get("context_compaction_completed") and not row.get("prompt_preview")
          and not row.get("resume_kind") and not row.get("has_final_message")
          and not row.get("is_subagent")):
        row["record_kind"] = "context_compaction"
    state.setdefault("request_updates", {})[row["id"]] = json.loads(json.dumps(row))


def _turn_activate(state, turn_id, timestamp, owned=False, explicit_start=False):
    current = state.get("request_current")
    if current and current != turn_id:
        old = _turn_get(state, current)
        if old and old.get("synthetic") and not old.get("has_usage") and not old.get("ended_at"):
            # A user message may precede the official turn ID in the same scan.
            replacement = dict(old, id=_turn_key(state["session_id"], turn_id), turn_id=turn_id, synthetic=False)
            state.setdefault("request_turns", {})[turn_id] = replacement
            old["alias_of"] = replacement["id"]
            messages = state.setdefault("request_message_updates", {})
            if old["id"] in messages:
                messages.setdefault(replacement["id"], {}).update(messages.pop(old["id"]))
            if state.get("request_first_verified") == current:
                state["request_first_verified"] = turn_id
            _turn_save(state, old, timestamp)
        elif old and old.get("status") == "running":
            old["status"] = "unknown"
            _turn_save(state, old, timestamp)
    state["request_current"] = turn_id
    row = _turn_get(state, turn_id, timestamp)
    if row:
        if state.get("model") not in (None, "", "unknown"):
            row["model"] = state["model"]
        if state.get("reasoning_effort"):
            row["reasoning_effort"] = state["reasoning_effort"]
        if state.get("service_tier"):
            row["service_tier"] = state["service_tier"]
        if state.get("provider") not in (None, "", "unknown"):
            row["provider"] = state["provider"]
        if state.get("model_context_window"):
            row["model_context_window"] = state["model_context_window"]
        pending_owner = state.get("pending_question_owner")
        if pending_owner and pending_owner != turn_id and not row.get("prompt_preview"):
            row["continuation_of"] = _turn_key(state["session_id"], pending_owner)
        row["verified"] = bool(row.get("verified") or owned)
        if explicit_start:
            if row.get("started_inferred") or not row.get("started_at"):
                row["started_at"] = timestamp
            row["started_inferred"] = False
            if not row.get("ended_at"):
                row["status"] = "running"
        _turn_save(state, row, timestamp)
    return row


def _request_message(entry):
    payload = entry.get("payload") or {}
    kind, subtype = entry.get("type"), payload.get("type")
    if kind == "response_item" and subtype in (None, "message") and payload.get("role") == "user":
        return payload.get("content", ""), "response"
    if kind == "event_msg" and subtype == "user_message":
        return _user_event_content(payload), "event"
    if kind == "event_msg" and subtype in ("item_started", "item_completed"):
        item = payload.get("item") or {}
        if isinstance(item, dict) and item.get("type") in ("user_message", "userMessage", "UserMessage"):
            return item.get("content", item.get("message", "")), str(item.get("id") or "item")
    return None, ""


def _turn_before(entry, state):
    payload = entry.get("payload") or {}
    if _turn_inherited(entry, state):
        return
    kind, subtype = entry.get("type"), payload.get("type")
    timestamp = _timestamp(entry.get("timestamp"))
    if kind == "event_msg" and subtype == "thread_settings_applied":
        settings = payload.get("thread_settings") or payload.get("settings") or {}
        if isinstance(settings, dict):
            model = settings.get("model")
            if isinstance(model, str) and model.strip():
                state["model"] = model.strip()
            effort = _reasoning_effort(settings.get("reasoning_effort"))
            if effort:
                state["reasoning_effort"] = effort
            if settings.get("service_tier"):
                state["service_tier"] = str(settings["service_tier"])
            provider = settings.get("model_provider_id") or settings.get("model_provider")
            if isinstance(provider, str) and provider.strip():
                state["provider"] = provider.strip()
    elif kind == "turn_context":
        incoming_turn = str(payload.get("turn_id") or payload.get("id") or "")
        model = payload.get("model") or (payload.get("info") or {}).get("model")
        if isinstance(model, str) and model.strip():
            state["model"] = model.strip()
        effort = _reasoning_effort(payload.get("effort") or payload.get("reasoning_effort"))
        if effort:
            state["reasoning_effort"] = effort
        context_window = _context_window(payload.get("model_context_window") or (payload.get("info") or {}).get("model_context_window"))
        if context_window is not None or incoming_turn and incoming_turn != state.get("turn_id"):
            state["model_context_window"] = context_window
    if kind == "event_msg" and subtype in ("task_started", "turn_started"):
        context_window = _context_window(payload.get("model_context_window"))
        state["model_context_window"] = context_window
    official = ""
    if kind == "turn_context" or kind == "event_msg" and subtype in ("task_started", "turn_started"):
        official = str(payload.get("turn_id") or (payload.get("id") if kind == "turn_context" else "") or "")
    if official:
        row = _turn_activate(state, official, _timestamp(payload.get("started_at")) or timestamp,
                             _turn_owned(entry, state), kind == "event_msg")
        if row:
            row["synthetic"] = False
            if kind == "event_msg" and subtype in ("task_started", "turn_started"):
                row["explicit_task_start"] = True
                _turn_save(state, row, timestamp)
    message, representation = _request_message(entry)
    internal, call_ids = _question_reply(message) if message is not None else (False, ())
    if internal:
        owners = {state.get("question_calls", {}).get(call_id) for call_id in call_ids}
        owners.discard(None)
        if len(owners) == 1:
            owner = next(iter(owners))
            current = _turn_get(state, state.get("request_current") or state.get("turn_id"), timestamp)
            if current and current["turn_id"] != owner and not current.get("prompt_preview"):
                current["continuation_of"] = _turn_key(state["session_id"], owner)
                current["verified"] = bool(current.get("verified") or _turn_owned(entry, state))
                _turn_save(state, current, timestamp)
            elif current is None or current.get("ended_at"):
                state["pending_question_owner"] = owner
        return
    preview = _user_preview(message) if message is not None else ""
    if not preview:
        return
    state.pop("pending_question_owner", None)
    fingerprint = _hash(_plain(message, 262144))
    current = _turn_get(state, state.get("request_current") or state.get("turn_id"), timestamp)
    last = state.get("request_last_input", {})
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    ident = payload.get("id") or item.get("id")
    same_identity = bool(ident and last.get("message_id") == ident and current and last.get("turn_id") == current["turn_id"])
    conflicting_ids = bool(ident and last.get("message_id") and ident != last["message_id"])
    paired = same_identity or (not conflicting_ids and last.get("hash") == fingerprint and last.get("representation") != representation
              and not state.get("request_usage_since_input") and current and not current.get("ended_at"))
    if not current or current.get("ended_at") and not paired or current.get("synthetic") and not paired:
        marker = ident or entry.get("ordinal", entry.get("_byte_offset", timestamp))
        turn_id = "legacy-user:" + _hash([state["session_id"], marker, timestamp, fingerprint])[:24]
        # A second genuine legacy input starts a separate request, even if its text repeats.
        if current and current.get("synthetic"):
            current["has_usage"] = True  # prevent the official-ID promotion path from joining two inputs
        current = _turn_activate(state, turn_id, timestamp, _turn_owned(entry, state), True)
    if current:
        if current.get("continuation_of") and not current.get("has_usage"):
            current.pop("continuation_of", None)
        current["verified"] = bool(current.get("verified") or _turn_owned(entry, state))
        current["has_user_message"] = True
        full = _visible_message(message, user=True)
        patch = state.setdefault("request_message_updates", {}).setdefault(current["id"], {})
        if full["text"] and len(full["text"]) >= len(patch.get("user", "")):
            patch.update(user=full["text"], user_complete=full["complete"])
        if full["attachments"]:
            patch["attachments"] = full["attachments"]
        if not current.get("ended_at"):
            current["status"] = "running"
        if not current.get("prompt_preview"):
            current["prompt_preview"] = preview
            current["started_at"] = min(filter(None, (current.get("started_at"), timestamp))) if timestamp else current.get("started_at")
            current["started_inferred"] = False
        hashes = current.setdefault("input_hashes", [])
        if fingerprint not in hashes:
            hashes.append(fingerprint)
            del hashes[:-32]
        _turn_save(state, current, timestamp)
    state["request_last_input"] = {"hash": fingerprint, "representation": representation, "message_id": ident,
                                   "turn_id": current.get("turn_id") if current else None}
    state["request_usage_since_input"] = False


def _agent_target(value, state):
    import posixpath
    value = str(value or "").strip()
    if not value or value.startswith("/") or UUID_RE.fullmatch(value):
        return value
    parent = state.get("request_source", {}).get("agent_path") or "/root"
    return posixpath.normpath(parent.rstrip("/") + "/" + value)


def _turn_agent_entry(entry, state, timestamp):
    payload = entry.get("payload") or {}
    kind = payload.get("type")
    if entry.get("type") != "response_item":
        return
    call_id = str(payload.get("call_id") or "")
    calls = state.setdefault("request_calls", {})
    if kind in ("function_call", "custom_tool_call"):
        name = str(payload.get("name") or "").split(".")[-1]
        parent_turn = state.get("request_current") or state.get("turn_id")
        if name in ("request_user_input_async", "send_user_message_async") and call_id and parent_turn:
            questions = state.setdefault("question_calls", {})
            questions[call_id] = parent_turn
            while len(questions) > 512:
                questions.pop(next(iter(questions)))
            return
        if name not in ("spawn_agent", "followup_task", "send_input") or not call_id or not parent_turn:
            return
        try:
            args = payload.get("arguments", payload.get("input", {}))
            args = json.loads(args) if isinstance(args, str) else args
            if not isinstance(args, dict):
                return
        except ValueError:
            return
        calls[call_id] = dict(id="agent-link:" + _hash([state["session_id"], call_id]),
            parent_session_id=state["session_id"], parent_turn_id=parent_turn,
            kind="spawn" if name == "spawn_agent" else "followup", timestamp=timestamp,
            target=_agent_target(args.get("task_name") if name == "spawn_agent" else args.get("target", args.get("id")), state),
            message_hash=_hash(_plain(args.get("message", ""), 262144)), call_id=call_id)
        while len(calls) > 64:
            calls.pop(next(iter(calls)))
    elif kind in ("function_call_output", "custom_tool_call_output") and call_id in calls:
        link = calls.pop(call_id)
        output = payload.get("output")
        text = output if isinstance(output, str) else _plain(output, 32000)
        try:
            value = json.loads(text) if text else output
        except ValueError:
            value = None
        if isinstance(value, dict):
            if value.get("isError") or value.get("error") or value.get("status") in ("error", "failed"):
                return
            child_id = value.get("agent_id") or value.get("thread_id")
            if child_id:
                link["child_session_id"] = str(child_id)
            if value.get("task_name"):
                link["target"] = _agent_target(value["task_name"], state)
            if value.get("turn_id"):
                link["child_turn_id"] = str(value["turn_id"])
        elif not text or text.lstrip().lower().startswith(("error", "failed", "错误")):
            return
        if link.get("kind") == "spawn" and not isinstance(value, dict):
            return  # A failed/unrecognizable spawn is not evidence of child ownership.
        state.setdefault("request_link_updates", {})[link["id"]] = link


def _turn_after(entry, state, records):
    if _turn_inherited(entry, state):
        return
    payload = entry.get("payload") or {}
    timestamp = _timestamp(entry.get("timestamp"))
    for record in records:
        explicit = payload.get("turn_id") if entry.get("type") == "token_usage_record" else None
        current = state.get("request_current")
        if not record.get("request_turn_id"):
            if explicit or record.get("session_id") != state["session_id"]:
                request_turn = record.get("turn_id")
            elif entry.get("type") == "response_item":
                request_turn = record.get("turn_id")
            else:
                request_turn = current or record.get("turn_id")
            if request_turn:
                record["request_turn_id"] = str(request_turn)
                _remember_preview_record(state, record)
        if not record.get("context_owner_verified") or record.get("session_id") != state["session_id"]:
            continue
        row = _turn_get(state, record.get("request_turn_id") or record.get("turn_id"), record.get("timestamp"))
        if row:
            row["verified"] = row["has_usage"] = True
            if not row.get("prompt_preview"):
                row["prompt_preview"] = record.get("prompt_preview", "")
            _turn_save(state, row, timestamp)
            state["request_usage_since_input"] = True
    message_meta = payload.get("internal_chat_message_metadata_passthrough") or {}
    message_meta = message_meta if isinstance(message_meta, dict) else {}
    related = state.get("preview_recent", {}).get(str(payload.get("response_id") or entry.get("response_id") or ""))
    implicit = state.get("request_current") or state.get("turn_id") or ""
    active = state.get("request_turns", {}).get(implicit, {})
    if active.get("synthetic") and not active.get("has_usage") and state.get("turn_id"):
        # Late unlabelled output still belongs to the declared old turn until
        # the new user request has its own context or accounting evidence.
        implicit = state["turn_id"]
    turn_id = str(payload.get("turn_id") or message_meta.get("turn_id") or ((related.get("request_turn_id") or related.get("turn_id")) if related and related.get("context_owner_verified") else "")
                  or implicit)
    row = _turn_get(state, turn_id, timestamp)
    if row:
        item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
        if (entry.get("type") == "compacted" or entry.get("type") == "event_msg" and payload.get("type") == "item_completed"
                and item.get("type") == "ContextCompaction") and (not payload.get("thread_id") or payload.get("thread_id") == state["session_id"]):
            row["context_compaction_observed"] = True
        if state.get("model") not in (None, "", "unknown"):
            row["model"] = state["model"]
        if state.get("reasoning_effort"):
            row["reasoning_effort"] = state["reasoning_effort"]
        if state.get("service_tier"):
            row["service_tier"] = state["service_tier"]
        if state.get("provider") not in (None, "", "unknown"):
            row["provider"] = state["provider"]
        if state.get("model_context_window"):
            row["model_context_window"] = state["model_context_window"]
        owner = payload.get("thread_id") or message_meta.get("thread_id")
        text = _assistant_preview(payload) if entry.get("type") == "response_item" and (not owner or owner == state["session_id"]) else ""
        if entry.get("type") == "event_msg" and payload.get("type") == "agent_message":
            text = _assistant_preview(dict(payload, type="message", role="assistant", content=payload.get("message", "")))
        if text:
            row["latest_output_preview"] = text
            if payload.get("phase") in ("final", "final_answer") or payload.get("channel") == "final":
                row.update(output_preview=text, ended_at=timestamp, status="completed")
                row["has_final_message"] = True
                full = _visible_message(payload.get("content"))
                if full["text"]:
                    state.setdefault("request_message_updates", {}).setdefault(row["id"], {}).update(
                        final=full["text"], final_complete=full["complete"])
        if entry.get("type") == "event_msg" and payload.get("type") in ("task_complete", "turn_complete", "turn_aborted"):
            row["ended_at"] = _timestamp(payload.get("completed_at")) or timestamp
            row["status"] = "aborted" if payload["type"] == "turn_aborted" else "completed"
            duration = _duration_ms(payload.get("duration_ms"))
            if duration is not None:
                row["duration_ms"] = duration
            start = _timestamp(payload.get("started_at"))
            if start and row.get("started_inferred"):
                row.update(started_at=start, started_inferred=False)
            final = _plain(payload.get("last_agent_message"), PREVIEW_LIMIT)
            if final:
                row["output_preview"] = final
                row["has_final_message"] = True
                full = _visible_message(payload.get("last_agent_message"))
                if full["text"]:
                    state.setdefault("request_message_updates", {}).setdefault(row["id"], {}).update(
                        final=full["text"], final_complete=full["complete"])
            row["context_compaction_completed"] = ("last_agent_message" in payload
                                                   and payload["last_agent_message"] is None
                                                   and payload["type"] != "turn_aborted")
        _turn_save(state, row, timestamp)
    _turn_agent_entry(entry, state, timestamp)


def process_entry(entry: dict, state: dict, context: _Context,
                  source_id="local", source_name="本机", account_since=None):
    if not isinstance(entry, dict) or not isinstance(entry.get("payload"), dict):
        return [], []
    if entry.get("type") == "session_meta":
        records, observations = _process_accounting_entry(entry, state, context, source_id, source_name, account_since)
        if not state.get("request_source_set"):
            _turn_source(state, entry["payload"])
            state["request_source_set"] = True
        return records, observations
    _turn_before(entry, state)
    records, observations = _process_accounting_entry(entry, state, context, source_id, source_name, account_since)
    _turn_after(entry, state, records)
    return records, observations


def _drain_request_updates(state, origin):
    turns = [dict(row, _origin=origin) for row in state.pop("request_updates", {}).values()]
    links = [dict(row, _origin=origin) for row in state.pop("request_link_updates", {}).values()]
    messages = [dict(patch, id=identity, _origin=origin)
                for identity, patch in state.pop("request_message_updates", {}).items()]
    return turns, links, messages


def _diagnose(state, name):
    counts = state.setdefault("diagnostics", {})
    counts[name] = counts.get(name, 0) + 1


def _parent_id(meta) -> str:
    source = meta.get("source")
    spawned = ""
    if isinstance(source, dict):
        subagent = source.get("subagent")
        if isinstance(subagent, dict):
            spawn = subagent.get("thread_spawn")
            if isinstance(spawn, dict):
                spawned = spawn.get("parent_thread_id") or ""
    return str(meta.get("forked_from_id") or spawned or "")


class _Context:
    def __init__(self, files, titles):
        self.index = {_rollout_id(p): p for p in files}
        self.parents = {}
        self.titles = titles

    def parent_signatures(self, parent, cutoff):
        key = (parent, cutoff)
        if key in self.parents:
            return self.parents[key]
        path = self.index.get(parent)
        if path is None:
            return None
        result = []
        try:
            with path.open("rb") as stream:
                for raw in stream:
                    if b'"token_count"' not in raw or not raw.endswith(b"\n"):
                        continue
                    try:
                        entry = json.loads(raw)
                        if cutoff and _timestamp(entry.get("timestamp")) > cutoff:
                            continue
                        payload = entry.get("payload", {})
                        if entry.get("type") != "event_msg" or payload.get("type") != "token_count":
                            continue
                        info = payload.get("info") or {}
                        total, last = _usage(info.get("total_token_usage")), _usage(info.get("last_token_usage"))
                        result.append(_signature(total, last))
                    except (ValueError, AttributeError, TypeError):
                        continue
        except OSError:
            return None
        self.parents[key] = result
        return result


def _record(state, usage, timestamp, source_id, source_name, context, quality,
            ident, response_id=None, session_id=None, turn_id=None):
    session_id = str(session_id or state["session_id"])
    data = dict(zip(COUNTERS, usage))
    data["reported_total_tokens"] = usage[5]
    data["total_tokens"] = usage[0] + usage[3]
    if usage[1] + usage[2] > usage[0] or usage[4] > usage[3]:
        quality += ":invalid_subsets"
    effective_turn = str(turn_id or state.get("turn_id") or "")
    preview = state.get("prompt_preview", "")[:PREVIEW_LIMIT]
    owns_context = session_id == state.get("session_id") and not (state.get("turn_id") and effective_turn != state.get("turn_id"))
    output_preview = _take_output_preview(state, response_id, effective_turn)
    if not owns_context:
        preview = output_preview = ""
    if quality.startswith("cumulative"):
        output_preview = ""
    data.update(id=ident, response_id=response_id, session_id=session_id,
                turn_id=effective_turn, timestamp=timestamp,
                model=state.get("model") or "unknown", reasoning_effort=state.get("reasoning_effort"),
                service_tier=state.get("service_tier"),
                model_context_window=state.get("model_context_window"),
                source_id=source_id, source_name=source_name, provider=state.get("provider") or "unknown",
                limit_id=state.get("limit_id"), quality=quality,
                session_title=context.titles.get(session_id, ""), prompt_preview=preview,
                output_preview=output_preview,
                context_owner_verified=owns_context)
    if not owns_context:
        data.update(model="unknown", reasoning_effort=None, service_tier=None,
                    model_context_window=None, limit_id=None)
    _remember_preview_record(state, data)
    return data


def _observations(payload, timestamp, source_id, state, account_since):
    # Quota percentages now come from the live app-server sampler. Rollout
    # notices still identify the bucket of legacy calls, but no longer produce
    # an unbounded second observation ledger while scanning history.
    rate = payload.get("rate_limits")
    if not isinstance(rate, dict) or not timestamp:
        return []
    limit_id = rate.get("limit_id") or "codex"
    state["limit_id"] = limit_id
    if rate.get("plan_type"):
        state["plan_type"] = str(rate["plan_type"])
    return []


def _process_accounting_entry(entry: dict, state: dict, context: _Context,
                  source_id="local", source_name="本机", account_since=None):
    """Stateful pure frame transform; its JSON state survives incremental scans."""
    if not isinstance(entry, dict):
        return [], []
    kind, payload = entry.get("type"), entry.get("payload")
    if not isinstance(payload, dict):
        return [], []
    timestamp = _timestamp(entry.get("timestamp"))
    if kind == "session_meta" and not state.get("meta_seen"):
        state.update(meta_seen=True, session_id=str(payload.get("id") or payload.get("thread_id") or state["session_id"]),
                     provider=str(payload.get("model_provider") or "unknown"),
                     parent_id=_parent_id(payload), history_mode=payload.get("history_mode", "legacy"),
                     history_base=payload.get("history_base"),
                     history_start=payload.get("subagent_history_start_ordinal"),
                     fork_timestamp=timestamp)
        state["replay_done"] = bool(state.get("history_base") or isinstance(state.get("history_start"), int) or not state["parent_id"])
        return [], []

    ordinal, boundary = entry.get("ordinal"), state.get("history_start")
    inherited = isinstance(boundary, int) and isinstance(ordinal, int) and ordinal < boundary
    subtype = payload.get("type")
    if kind == "turn_context":
        model = payload.get("model") or (payload.get("info") or {}).get("model")
        if isinstance(model, str) and model.strip():
            state["model"] = model.strip()
        effort = _reasoning_effort(payload.get("effort") or payload.get("reasoning_effort"))
        if effort:
            state["reasoning_effort"] = effort
        turn_id = str(payload.get("turn_id") or payload.get("id") or "")
        context_window = _context_window(payload.get("model_context_window") or (payload.get("info") or {}).get("model_context_window"))
        if context_window is not None or turn_id and turn_id != state.get("turn_id"):
            state["model_context_window"] = context_window
        if turn_id and turn_id != state.get("turn_id"):
            state.update(turn_id=turn_id, prompt_preview="", modern_candidate=None, active_response_id=None, preview_pending=[])
        if isinstance(payload.get("service_tier"), str):
            state["service_tier"] = payload["service_tier"]
        return [], []
    if kind == "event_msg":
        if subtype == "thread_settings_applied":
            settings = payload.get("thread_settings") or payload.get("settings") or {}
            if isinstance(settings, dict):
                if settings.get("service_tier"):
                    state["service_tier"] = str(settings["service_tier"])
                model = settings.get("model")
                if isinstance(model, str) and model.strip():
                    state["model"] = model.strip()
                effort = _reasoning_effort(settings.get("reasoning_effort"))
                if effort:
                    state["reasoning_effort"] = effort
                provider = settings.get("model_provider_id") or settings.get("model_provider")
                if isinstance(provider, str) and provider.strip():
                    state["provider"] = provider.strip()
        elif subtype in ("task_started", "turn_started"):
            context_window = _context_window(payload.get("model_context_window"))
            state["model_context_window"] = context_window
            new_turn = str(payload.get("turn_id") or "")
            if new_turn and new_turn != state.get("turn_id"):
                state.update(turn_id=new_turn, prompt_preview="", modern_candidate=None, active_response_id=None, preview_pending=[])
        elif subtype == "user_message" and not inherited:
            content = _user_event_content(payload)
            preview = "" if _question_reply(content)[0] else _user_preview(content)
            if preview:
                state["prompt_preview"] = preview
        elif subtype in ("item_completed", "item_started") and not inherited:
            item = payload.get("item") or {}
            if isinstance(item, dict) and item.get("type") in ("user_message", "userMessage", "UserMessage"):
                content = item.get("content", item.get("message", ""))
                preview = "" if _question_reply(content)[0] else _user_preview(content)
                if preview:
                    state["prompt_preview"] = preview
        elif subtype == "agent_message" and not inherited:
            message = dict(payload, type="message", role="assistant", content=payload.get("message", ""))
            return _capture_output(entry, message, state), []
        elif subtype in ("task_complete", "turn_complete", "turn_aborted"):
            # A message after the final meter without an explicit response ID
            # cannot be safely attributed. Do not carry it into the next turn.
            state["preview_pending"] = []
        elif subtype == "raw_response_completed":
            response = payload.get("response_id")
            if response and response != state.get("active_response_id"):
                state.update(active_response_id=response, modern_candidate=None)
            if response and not inherited:
                pending = state.get("preview_pending", [])
                for item in pending:
                    if not item.get("response_id"):
                        item["response_id"] = str(response)
                old = state.get("preview_recent", {}).get(str(response))
                if old and old.get("context_owner_verified"):
                    preview = _take_output_preview(state, str(response), old.get("turn_id"))
                    if preview:
                        record = dict(old, output_preview=" ".join(dict.fromkeys(filter(None, (old.get("output_preview"), preview))))[:PREVIEW_LIMIT])
                        _remember_preview_record(state, record)
                        candidate = state.get("modern_candidate")
                        if candidate and candidate.get("response_id") == response:
                            candidate["record"] = record
                        return [record], []

    if kind == "response_item" and not inherited and payload.get("role") == "user" and payload.get("type", "message") == "message":
        if not state.get("prompt_preview"):
            content = payload.get("content", "")
            preview = "" if _question_reply(content)[0] else _user_preview(content)
            if preview:
                state["prompt_preview"] = preview

    if kind == "response_item" and not inherited and payload.get("role") == "assistant":
        return _capture_output(entry, payload, state), []

    if kind == "token_usage_record":
        raw = payload.get("usage")
        usage = _usage(raw)
        if not _billable(raw, usage) or not timestamp:
            _take_output_preview(state, str(payload.get("response_id") or ""),
                                 str(payload.get("turn_id") or state.get("turn_id") or ""))
            _diagnose(state, "invalid_modern")
            return [], []
        response = str(payload.get("response_id") or "")
        owner = str(payload.get("thread_id") or state["session_id"])
        turn = str(payload.get("turn_id") or state.get("turn_id") or "")
        # These fields survive copied fork history and identify the original
        # response even when its containing physical file belongs to a child.
        state["modern_candidate"] = {"usage": usage, "response_id": response, "thread_id": owner,
                                     "turn_id": turn, "matched": False}
        state["active_response_id"] = response or None
        if inherited:
            state["preview_pending"] = []
            return [], []
        ident = "response:{}:{}".format(owner, response) if response else "modern:" + _hash([state["rollout_id"], timestamp, usage, turn])
        record = _record(state, usage, timestamp, source_id, source_name, context, "response", ident,
                         response or None, owner, turn)
        model = payload.get("model")
        if record["context_owner_verified"] and isinstance(model, str) and model.strip():
            record["model"] = model.strip()
        # A preceding quota refresh can refer to another model's bucket. Only
        # the paired legacy snapshot may attach a bucket to this response.
        record["limit_id"] = None
        record.update(_call_timing(payload))
        _remember_preview_record(state, record)
        state["modern_candidate"]["record"] = record
        return [record], []

    if kind != "event_msg" or subtype != "token_count":
        return [], []
    observations = [] if inherited else _observations(payload, timestamp, source_id, state, account_since)
    info = payload.get("info")
    if not isinstance(info, dict):
        return [], observations
    context_window = _context_window(info.get("model_context_window"))
    if context_window is not None:
        state["model_context_window"] = context_window
    total_raw, last_raw = info.get("total_token_usage"), info.get("last_token_usage")
    total, last = _usage(total_raw), _usage(last_raw)
    signature = _signature(total, last)
    source = str((payload.get("rate_limits") or {}).get("limit_id") or "unknown")
    previous_by_source = state.setdefault("last_by_source", {})
    duplicate = total is not None and (previous_by_source.get(source) == signature or state.get("previous_signature") == signature)
    previous_by_source[source] = signature
    state["previous_signature"] = signature
    old_total = state.setdefault("last_totals", {}).get(source)
    if total is not None:
        state["last_totals"][source] = total

    # Synthetic context-size notifications are not responses and do not spend
    # their total_tokens. A full placeholder can reset the legacy baseline.
    synthetic = last is not None and last[0] + last[1] + last[2] + last[3] + last[4] == 0 and last[5] > 0
    high = state.get("high_water")
    reset = (total is not None and _billable(last_raw, last) and total == last and old_total is not None
             and all(a <= b for a, b in zip(total[:5], old_total[:5]))
             and any(a < b for a, b in zip(total[:5], old_total[:5])))
    if total is not None:
        if reset or (synthetic and not any(total[:5])):
            state["high_water"] = total
        else:
            state["high_water"] = [max(a, b) for a, b in zip(high, total)] if high is not None else total

    replay = inherited
    if not state.get("replay_done") and state.get("parent_id"):
        signatures = context.parent_signatures(state["parent_id"], state.get("fork_timestamp"))
        if signatures is None:
            state["pending_parent"] = state["parent_id"]
            replay = True
        else:
            state.pop("pending_parent", None)
            try:
                position = signatures.index(signature, state.get("parent_position", 0))
                state["parent_position"] = position + 1
                replay = True
            except ValueError:
                state["replay_done"] = True
    if duplicate or synthetic or replay:
        if replay:
            state["preview_pending"] = []
        _diagnose(state, "duplicate" if duplicate else "context_only" if synthetic else "inherited")
        return [], [] if replay else observations

    candidate = state.get("modern_candidate")
    if candidate and not candidate.get("matched"):
        same_turn = not state.get("turn_id") or candidate["turn_id"] == state.get("turn_id")
        # Comparing usage, not cumulative baselines, is essential after resume
        # and when the new accounting stream was introduced into an old thread.
        if same_turn and (last == candidate["usage"] or not _billable(last_raw, last)):
            candidate["matched"] = True
            _diagnose(state, "modern_legacy_pair")
            # The quota bucket often appears only in the later legacy notice.
            # Enrich the existing response rather than adding another request.
            record = candidate.get("record")
            paired_rate = payload.get("rate_limits")
            paired_limit = paired_rate.get("limit_id") if isinstance(paired_rate, dict) else None
            enrich = {}
            if paired_limit and record and record.get("limit_id") != paired_limit:
                enrich["limit_id"] = paired_limit
            if context_window is not None and record and record.get("model_context_window") != context_window:
                enrich["model_context_window"] = context_window
            if record and record.get("context_owner_verified") and enrich:
                record = dict(record, **enrich)
                candidate["record"] = record
                _remember_preview_record(state, record)
                return [record], observations
            return [], observations

    model = info.get("model") or info.get("model_name") or payload.get("model")
    if isinstance(model, str) and model.strip():
        state["model"] = model.strip()
    if _billable(last_raw, last):
        usage, quality = last, "legacy_last"
    elif total is not None and not synthetic:
        if high is None:
            if state.get("history_base") or state.get("parent_id"):
                _diagnose(state, "missing_baseline")
                return [], observations
            usage, quality = total, "cumulative_observation"
        elif old_total is not None and any(a > b for a, b in zip(old_total[:5], high[:5])):
            # A different lane can outlive a reset of the active baseline. Its
            # old cumulative value must not suddenly become a giant new spend.
            _diagnose(state, "ambiguous_cumulative")
            return [], observations
        elif all(a >= b for a, b in zip(total[:5], high[:5])):
            usage = [max(0, a - b) for a, b in zip(total, high)]
            quality = "cumulative_delta"
        else:
            _diagnose(state, "ambiguous_cumulative")
            return [], observations
    else:
        return [], observations
    if usage[0] + usage[3] == 0 or not timestamp:
        return [], observations
    ident = "legacy:" + _hash([state["rollout_id"], timestamp, signature])
    response_id = state.get("active_response_id") if state.get("modern_candidate") is None else None
    if response_id:
        state["active_response_id"] = None
    return [_record(state, usage, timestamp, source_id, source_name, context, quality, ident,
                    response_id)], observations


def _valid_cursor(stream, cursor, stat) -> bool:
    if not cursor or cursor.get("version") != PARSER_VERSION:
        return False
    offset = cursor.get("offset", 0)
    if not isinstance(offset, int) or offset > stat.st_size:
        return False
    if cursor.get("identity") != [stat.st_dev, stat.st_ino]:
        return False
    if stat.st_size == offset and cursor.get("mtime_ns") != stat.st_mtime_ns:
        return False
    prefix_len = cursor.get("prefix_len", 0)
    stream.seek(0)
    if _hash(stream.read(prefix_len)) != cursor.get("prefix_hash"):
        return False
    stream.seek(max(0, offset - 1024))
    return _hash(stream.read(min(offset, 1024))) == cursor.get("tail_hash")


def _checkpoint(stream, path, offset, state):
    stat = path.stat()
    prefix_len = min(1024, offset)
    stream.seek(0)
    prefix_hash = _hash(stream.read(prefix_len))
    stream.seek(max(0, offset - 1024))
    tail_hash = _hash(stream.read(min(offset, 1024)))
    stream.seek(offset)
    return {"version": PARSER_VERSION, "offset": offset, "size": stat.st_size,
            "identity": [stat.st_dev, stat.st_ino],
            "mtime_ns": stat.st_mtime_ns, "prefix_len": prefix_len, "prefix_hash": prefix_hash,
            "tail_hash": tail_hash, "state": state, "path": str(path), "last_scan_at": _now()}


def iter_scan(root, get_cursor, source_id="local", source_name="本机", account_since=None, stop=None,
              *, get_cursors=None):
    """Yield transactional batches. Complete-line offsets never cross a partial tail."""
    root = Path(root).expanduser()
    files = session_files(root)
    if get_cursors is not None:
        cursors = get_cursors(cursor_key(root, path, source_id) for path in files)
        get_cursor = cursors.get
    context = _Context(files, read_session_titles(root))
    yield {"titles": context.titles, "files": len(files)}
    account_since = _timestamp(account_since) or None
    for path in files:
        if _stopped(stop):
            break
        key = cursor_key(root, path, source_id)
        cursor = get_cursor(key)
        try:
            stat = path.stat()
            pending = (cursor or {}).get("state", {}).get("pending_parent")
            parent_available = bool(pending and pending in context.index)
            if (cursor and cursor.get("version") == PARSER_VERSION
                    and cursor.get("identity") == [stat.st_dev, stat.st_ino]
                    and cursor.get("size") == stat.st_size and cursor.get("mtime_ns") == stat.st_mtime_ns
                    and not parent_available):
                if cursor.get("offset") == stat.st_size:
                    yield {"indexed_file": True, "key": key, "diagnostics": cursor["state"].get("diagnostics", {}),
                           "pending_parent": cursor["state"].get("pending_parent")}
                    continue
                if cursor.get("partial_tail"):
                    yield {"partial_file": True, "key": key}
                    continue
            with path.open("rb") as stream:
                valid = _valid_cursor(stream, cursor, stat) and not parent_available
                if valid and cursor["offset"] == stat.st_size and cursor.get("mtime_ns") == stat.st_mtime_ns:
                    yield {"indexed_file": True, "key": key, "diagnostics": cursor["state"].get("diagnostics", {}),
                           "pending_parent": cursor["state"].get("pending_parent")}
                    continue
                state = json.loads(json.dumps(cursor["state"])) if valid else _initial_state(path)
                offset = cursor["offset"] if valid else 0
                generation = cursor.get("generation") if valid else None
                generation = generation or _hash([stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size, _now()])[:24]
                reconcile_pending = bool(cursor.get("reconcile_pending")) if valid else True
                origin = {"file_key": key, "generation": generation}
                stream.seek(offset)
                records, observations, bytes_read, total_bytes = [], [], 0, 0
                partial_tail = False
                while not _stopped(stop):
                    raw = stream.readline()
                    if not raw or not raw.endswith(b"\n"):
                        partial_tail = bool(raw)
                        break
                    offset = stream.tell()
                    bytes_read += len(raw)
                    total_bytes += len(raw)
                    # Decode only message items for the authorized previews;
                    # tool results and hidden reasoning response items bypass it.
                    is_message_item = (b'"response_item"' in raw and (
                        any(marker in raw for marker in (b'"role":"user"', b'"role": "user"'))
                        or ((b'"type":"message"' in raw or b'"type": "message"' in raw)
                            and any(marker in raw for marker in (b'"role":"assistant"', b'"role": "assistant"')))))
                    is_agent_routing = b'"response_item"' in raw and (
                        any(name in raw for name in (b'spawn_agent', b'followup_task', b'send_input',
                                                    b'request_user_input_async', b'send_user_message_async'))
                        or (b'call_output"' in raw and any(call_id.encode("utf-8") in raw for call_id in state.get("request_calls", {}))))
                    if is_message_item or is_agent_routing or any(marker in raw for marker in (b'"token_usage_record"', b'"event_msg"', b'"turn_context"', b'"session_meta"')):
                        try:
                            entry = json.loads(raw)
                            entry["_byte_offset"] = offset - len(raw)
                            new_records, new_observations = process_entry(entry, state, context, source_id, source_name, account_since)
                            records.extend(dict(row, _origin=origin) for row in new_records)
                            observations.extend(dict(row, _origin=origin) for row in new_observations)
                        except (ValueError, TypeError, AttributeError, KeyError, OverflowError):
                            _diagnose(state, "malformed_lines")
                    if bytes_read >= 2 * 1024 * 1024 or len(records) + len(observations) >= 1000:
                        turns, agent_links, messages = _drain_request_updates(state, origin)
                        checkpoint = _checkpoint(stream, path, offset, state)
                        checkpoint.update(generation=generation, reconcile_pending=reconcile_pending, scan_complete=False)
                        yield {"key": key, "cursor": checkpoint, "records": records, "observations": observations,
                               "bytes_read": bytes_read, "turns": turns, "agent_links": agent_links, "messages": messages}
                        records, observations, bytes_read = [], [], 0
                turns, agent_links, messages = _drain_request_updates(state, origin)
                checkpoint = _checkpoint(stream, path, offset, state)
                complete = offset == checkpoint["size"] and not _stopped(stop)
                partial_tail = (partial_tail and checkpoint["size"] == stat.st_size
                                and checkpoint["mtime_ns"] == stat.st_mtime_ns)
                checkpoint.update(generation=generation, reconcile_pending=reconcile_pending,
                                  partial_tail=partial_tail,
                                  scan_complete=complete and not state.get("pending_parent") and not state.get("diagnostics", {}).get("malformed_lines"))
                yield {"key": key, "cursor": checkpoint, "records": records, "observations": observations,
                       "bytes_read": bytes_read, "indexed_file": complete, "partial_file": not complete,
                       "turns": turns, "agent_links": agent_links, "messages": messages,
                       "diagnostics": state.get("diagnostics", {}),
                       "pending_parent": state.get("pending_parent")}
        except OSError as error:
            yield {"error": type(error).__name__, "key": key}


def scan_directory(root, cursors=None, source_id="local", source_name="本机", account_since=None, stop=None):
    """Serializable local-directory scan interface."""
    cursors = dict(cursors or {})
    result = {"records": [], "observations": [], "turns": [], "agent_links": [], "messages": [], "cursors": cursors, "titles": {}, "files": 0,
              "bytes_read": 0, "errors": [], "deferred_files": 0, "partial_files": 0, "diagnostics": {}, "reconciliations": []}
    for batch in iter_scan(root, cursors.get, source_id, source_name, account_since, stop):
        if "titles" in batch:
            result.update(titles=batch["titles"], files=batch["files"])
        result["records"].extend(batch.get("records", []))
        result["observations"].extend(batch.get("observations", []))
        result["turns"].extend(batch.get("turns", []))
        result["agent_links"].extend(batch.get("agent_links", []))
        result["messages"].extend(batch.get("messages", []))
        result["bytes_read"] += batch.get("bytes_read", 0)
        if "cursor" in batch:
            checkpoint = batch["cursor"]
            if checkpoint.get("scan_complete") and checkpoint.get("reconcile_pending"):
                result["reconciliations"].append({"file_key": batch["key"], "generation": checkpoint["generation"]})
                checkpoint = dict(checkpoint, reconcile_pending=False)
            cursors[batch["key"]] = checkpoint
        if batch.get("error"):
            result["errors"].append(batch["error"])
        if batch.get("indexed_file"):
            result["deferred_files"] += int(bool(batch.get("pending_parent")))
            for name, count in batch.get("diagnostics", {}).items():
                result["diagnostics"][name] = result["diagnostics"].get(name, 0) + count
        result["partial_files"] += int(bool(batch.get("partial_file")))
    return result


class Collector:
    def __init__(self, store):
        self.store = store
        self._status_cache = {}
        self._title_cache = {}
        self._cursor_cache = {}

    def invalidate(self):
        self._status_cache.clear()
        self._title_cache.clear()
        self._cursor_cache.clear()

    def scan(self, root: Path, source_id="local", source_name="本机", account_since=None, stop=None) -> dict:
        root = Path(root).expanduser()
        status = {"changed": 0, "files": 0, "indexed_files": 0, "bytes_read": 0, "deferred_files": 0, "partial_files": 0, "diagnostics": {},
                  "error": None, "last_scan_at": _now(), "source_id": source_id, "source_name": source_name}
        if not root.is_dir():
            status["error"] = "Codex 数据目录不存在"
        else:
            def cached_cursors(keys):
                keys = list(keys)
                cached = self._cursor_cache.setdefault(source_id, {})
                missing = [key for key in keys if key not in cached]
                if missing:
                    fetched = self.store.get_cursors(missing)
                    cached.update((key, fetched.get(key)) for key in missing)
                return cached

            for batch in iter_scan(root, self.store.get_cursor, source_id, source_name, account_since, stop,
                                   get_cursors=cached_cursors):
                if "titles" in batch:
                    status["files"] = batch["files"]
                    if self._title_cache.get(source_id) is not batch["titles"]:
                        status["changed"] += self.store.update_session_titles(batch["titles"])
                        self._title_cache[source_id] = batch["titles"]
                if "cursor" in batch:
                    status["changed"] += self.store.commit_batch(batch["records"], batch["observations"], source_id, batch["key"], batch["cursor"],
                                                                turns=batch.get("turns", []), agent_links=batch.get("agent_links", []),
                                                                messages=batch.get("messages", []))
                    checkpoint = batch["cursor"]
                    if checkpoint.get("scan_complete") and checkpoint.get("reconcile_pending"):
                        checkpoint = dict(checkpoint, reconcile_pending=False)
                    self._cursor_cache[source_id][batch["key"]] = checkpoint
                status["bytes_read"] += batch.get("bytes_read", 0)
                if batch.get("indexed_file"):
                    status["indexed_files"] += 1
                    status["deferred_files"] += int(bool(batch.get("pending_parent")))
                    for name, count in batch.get("diagnostics", {}).items():
                        status["diagnostics"][name] = status["diagnostics"].get(name, 0) + count
                if batch.get("error"):
                    status["error"] = "部分会话文件暂时无法读取（{}）".format(batch["error"])
                status["partial_files"] += int(bool(batch.get("partial_file")))
        status["last_scan_at"] = _now()
        status["cancelled"] = _stopped(stop)
        if not status["error"] and (status["deferred_files"] or status["diagnostics"].get("ambiguous_cumulative") or status["diagnostics"].get("missing_baseline") or status["diagnostics"].get("malformed_lines")):
            status["error"] = "部分历史计量无法确认，已保留可核验的用量"
        if not status["error"] and (status["cancelled"] or status["partial_files"]):
            status["error"] = "采集尚未完成，等待下次增量扫描"
        status["status"] = "error" if status["error"] else "ok"
        status["name"] = source_name
        persisted = {k: v for k, v in status.items() if k not in ("source_id", "last_scan_at")}
        if self._status_cache.get(source_id) != persisted:
            self.store.set_source_status(source_id, **{k: v for k, v in status.items() if k != "source_id"})
            self._status_cache[source_id] = persisted
        return status
