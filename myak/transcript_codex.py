"""Codex rollout (JSONL) の純粋なパーサ。DB には触れない。"""

import re
from itertools import islice
from pathlib import Path

from myak.config import MAX_CONTENT_LENGTH, MIN_CONTENT_LENGTH
from myak.redact import redact
from myak.transcript import REDACT_MARGIN, clean_text, is_handoff_noise, iter_records_with_start
from myak.transcript_antigravity import REQUEST_TAGS, WRAPPER_TAGS, strip_wrapper

_AGENTS_HEADER = re.compile(r"^\s*# AGENTS\.md instructions[^\n]*\n(?=\s*<INSTRUCTIONS>)")


def _string(value):
    return value if isinstance(value, str) and value else None


def _dict(value):
    return value if isinstance(value, dict) else {}


def read_session_meta(path):
    """先頭の session_meta だけを使う。fork では直後に親のメタ情報も現れる。"""
    for rec, _, _ in islice(iter_records_with_start(path, final=True), 10):
        if rec.get("type") != "session_meta":
            continue
        payload = _dict(rec.get("payload"))
        source = payload.get("source")
        subagent = _dict(source).get("subagent")
        spawn = _dict(_dict(subagent).get("thread_spawn"))
        boundary = payload.get("subagent_history_start_ordinal")
        if type(boundary) is not int or boundary < 0:
            boundary = None
        parent = _string(payload.get("parent_thread_id")) or _string(spawn.get("parent_thread_id"))
        return {
            "session_id": _string(payload.get("id")) or _string(payload.get("session_id")),
            "cwd": _string(payload.get("cwd")),
            "forked_from_id": _string(payload.get("forked_from_id")),
            "parent_thread_id": parent,
            "is_subagent": bool(parent or subagent or source == "subagent" or boundary is not None),
            "source": source,
            "agent_role": _string(payload.get("agent_role")) or _string(spawn.get("agent_role")),
            "subagent_history_start_ordinal": boundary,
        }
    return {}


def _user_text(text):
    text = _AGENTS_HEADER.sub("", text)
    for tag in ("environment_context", "INSTRUCTIONS", "AGENTS.md", *WRAPPER_TAGS):
        text = strip_wrapper(text, tag)
    # 閉じタグの後に同じブロック内で追記された本文も残す。
    for tag in REQUEST_TAGS:
        opening, closing = f"<{tag}>", f"</{tag}>"
        text = text.lstrip()
        if text.startswith(opening) and closing in text:
            body, _, tail = text[len(opening):].rpartition(closing)
            text = body + tail
    return text


def _history_end(path, boundary):
    """ordinal が欠けたログでは、先頭から boundary 行分のバイト位置を使う。"""
    with open(path, "rb") as f:
        return sum(len(line) for _, line in zip(range(boundary), f))


def record_to_segment(rec, session_id):
    if not isinstance(rec, dict) or rec.get("type") != "response_item":
        return None
    payload = _dict(rec.get("payload"))
    role = payload.get("role")
    if payload.get("type") != "message" or role not in ("user", "assistant"):
        return None
    # 旧ログには phase が無い。現行ログではツール実行中の途中経過を除く。
    if role == "assistant" and payload.get("phase") not in (None, "final_answer"):
        return None
    content = payload.get("content")
    if not isinstance(content, list):
        return None
    parts = []
    for block in content:
        if _dict(block).get("type") not in ("input_text", "output_text", "text"):
            continue
        raw = _string(block.get("text"))
        if raw:
            text = _user_text(raw) if role == "user" else raw
            if text.strip():
                parts.append(text.strip())
    text = clean_text("\n".join(parts), role)
    if is_handoff_noise(text):
        return None
    text = redact(text[: MAX_CONTENT_LENGTH + REDACT_MARGIN])
    if len(text) < MIN_CONTENT_LENGTH:
        return None
    msg_id = _string(payload.get("id"))
    return {
        "uuid": f"codex:{session_id}:{msg_id}" if msg_id else None,
        "role": role,
        "content": text[:MAX_CONTENT_LENGTH],
        "timestamp": _string(rec.get("timestamp")) or "",
    }


def extract_segments(path, start_offset=0, final=False, session_id=None, *, meta=None):
    """増分読み込みでも先頭のメタ情報から、親から継承した履歴の範囲を判定する。"""
    if meta is None:
        meta = read_session_meta(path)
    session_id = session_id or meta.get("session_id") or Path(path).stem
    boundary = meta.get("subagent_history_start_ordinal")
    history_end = None
    segments = []
    offset = start_offset
    for rec, start, end in iter_records_with_start(path, start_offset, final):
        offset = end
        ordinal = rec.get("ordinal")
        if boundary:
            if type(ordinal) is int:
                if ordinal < boundary:
                    continue
            else:
                if history_end is None:
                    history_end = _history_end(path, boundary)
                if start < history_end:
                    continue
        if _dict(rec.get("metadata")).get("inherited_user_message") is True:
            continue
        seg = record_to_segment(rec, session_id)
        if seg is not None:
            seg["start_offset"] = start
            seg["cwd"] = meta.get("cwd")
            segments.append(seg)
    return segments, offset
