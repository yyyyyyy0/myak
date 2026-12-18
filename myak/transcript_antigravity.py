"""Antigravity transcript (transcript.jsonl / transcript_full.jsonl) の純粋なパーサ。

DB には触れない。レコードは
{"type": "USER_INPUT" | "PLANNER_RESPONSE" | ..., "content": str, "step_index": int, ...}。
内部仕様で不安定なため、未知の type / 壊れた行は無視する。
"""

from pathlib import Path

from myak.config import MAX_CONTENT_LENGTH, MIN_CONTENT_LENGTH
from myak.redact import redact
from myak.transcript import REDACT_MARGIN, clean_text, iter_records_with_start

TRANSCRIPT_NAME = "transcript.jsonl"
FULL_TRANSCRIPT_NAME = "transcript_full.jsonl"

# T3 Code / Antigravity が USER_INPUT に差し込む system 側のラッパー (属性付きも対象)
WRAPPER_TAGS = (
    "t3_code_instructions",
    "runtime_info",
    "ADDITIONAL_METADATA",
    "USER_SETTINGS_CHANGE",
    "t3_context",
)
# 本文を包むタグ (小文字を先に試す)
REQUEST_TAGS = ("user_request", "USER_REQUEST")


def resolve_transcript_path(path):
    """transcript.jsonl の隣に実体の transcript_full.jsonl があればそちらを返す。"""
    path = Path(path)
    if path.name == TRANSCRIPT_NAME:
        full = path.with_name(FULL_TRANSCRIPT_NAME)
        if not full.is_symlink() and full.is_file():
            return full
    return path


def infer_session_id(path):
    """brain/<conversation-id>/.system_generated/logs/<file> なら conversation-id、他は stem。"""
    path = Path(path)
    parts = path.parts
    if (
        len(parts) >= 5
        and parts[-2] == "logs"
        and parts[-3] == ".system_generated"
        and parts[-5] == "brain"
        and parts[-4]
    ):
        return parts[-4]
    return path.stem


def _extract_inner(text, tag):
    """<tag>...</tag> の内側を返す。タグが無ければ None。"""
    open_tag = f"<{tag}>"
    close_tag = f"</{tag}>"
    start = text.find(open_tag)
    if start < 0:
        return None
    start += len(open_tag)
    end = text.find(close_tag, start)
    if end < 0:
        return None
    return text[start:end]


def _strip_wrapper(text, tag):
    """<tag ...>...</tag> を線形時間で除去する。閉じタグが無ければ開きタグから末尾までを捨てる。"""
    open_prefix = f"<{tag}"
    close_tag = f"</{tag}>"
    parts = []
    pos = 0
    while True:
        start = text.find(open_prefix, pos)
        if start < 0:
            break
        after = start + len(open_prefix)
        # <t3_context_x> のような別タグは対象外 (直後は '>' か空白のみ許す)
        if after < len(text) and text[after] != ">" and not text[after].isspace():
            parts.append(text[pos:after])
            pos = after
            continue
        gt = text.find(">", after)
        end = text.find(close_tag, gt + 1) if gt >= 0 else -1
        if end < 0:
            parts.append(text[pos:start])
            return "".join(parts)
        parts.append(text[pos:start])
        pos = end + len(close_tag)
    parts.append(text[pos:])
    return "".join(parts)


def strip_antigravity_wrappers(text):
    """USER_INPUT のラッパーを外して本文だけにする。"""
    for tag in REQUEST_TAGS:
        inner = _extract_inner(text, tag)
        if inner is not None:
            text = inner
            break
    for tag in WRAPPER_TAGS:
        text = _strip_wrapper(text, tag)
    return text


def _step_uuid(session_id, step_index):
    if (
        isinstance(session_id, str)
        and session_id
        and isinstance(step_index, int)
        and not isinstance(step_index, bool)
    ):
        return f"ag:{session_id}:{step_index}"
    return None


def record_to_segment(rec, session_id=None):
    """1 レコードをセグメント dict に変換する。対象外なら None。"""
    if not isinstance(rec, dict):
        return None
    rec_type = rec.get("type")
    content = rec.get("content")
    if rec_type == "USER_INPUT":
        if not isinstance(content, str):
            return None
        text = clean_text(strip_antigravity_wrappers(content), "user")
        role = "user"
    elif rec_type == "PLANNER_RESPONSE":
        if rec.get("tool_calls") or not isinstance(content, str) or not content:
            return None
        text = clean_text(content, "assistant")
        role = "assistant"
    else:
        return None

    text = redact(text[: MAX_CONTENT_LENGTH + REDACT_MARGIN])
    if len(text) < MIN_CONTENT_LENGTH:
        return None

    created_at = rec.get("created_at")
    return {
        "uuid": _step_uuid(session_id, rec.get("step_index")),
        "role": role,
        "content": text[:MAX_CONTENT_LENGTH],
        "timestamp": created_at if isinstance(created_at, str) else "",
        "is_sidechain": False,
        "agent_id": None,
        "cwd": None,
    }


def extract_segments(path, start_offset=0, final=False, session_id=None):
    """(segments, new_offset) を返す。各 segment にレコード開始オフセット `start_offset` が付く。"""
    segments = []
    offset = start_offset
    for rec, start, end in iter_records_with_start(path, start_offset, final):
        offset = end
        seg = record_to_segment(rec, session_id)
        if seg is not None:
            seg["start_offset"] = start
            segments.append(seg)
    return segments, offset
