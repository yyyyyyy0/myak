"""Antigravity transcript (transcript.jsonl / transcript_full.jsonl) の純粋なパーサ。

DB には触れない。レコードは
{"type": "USER_INPUT" | "PLANNER_RESPONSE" | ..., "content": str, "step_index": int, ...}。
内部仕様で不安定なため、未知の type / 壊れた行は無視する。
"""

from pathlib import Path

from myak.config import MAX_CONTENT_LENGTH, MIN_CONTENT_LENGTH
from myak.redact import redact
from myak.transcript import REDACT_MARGIN, clean_text, is_handoff_noise, iter_records_with_start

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
# 本文を包むタグ (外側の USER_REQUEST を剥がしてから内側の user_request を剥がす)
REQUEST_TAGS = ("USER_REQUEST", "user_request")


def resolve_transcript_path(path):
    """transcript.jsonl の隣に実体の transcript_full.jsonl があればそちらを返す。"""
    path = Path(path)
    if path.name == TRANSCRIPT_NAME:
        full = path.with_name(FULL_TRANSCRIPT_NAME)
        if not full.is_symlink() and full.is_file():
            return full
    return path


def infer_session_id(path):
    """brain/<conversation-id>/.system_generated/logs/<file> なら conversation-id を返す。

    上記以外のパスでは、汎用名 (transcript.jsonl / transcript_full.jsonl) は別会話との
    衝突を防ぐため None を返し、それ以外の固有ファイル名のみ stem を返す。
    """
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
    if path.name in (TRANSCRIPT_NAME, FULL_TRANSCRIPT_NAME):
        return None
    return path.stem


def _extract_leading_inner(text, tag):
    """先頭 (空白を除く) が <tag> で始まり </tag> で閉じるなら内側を返す。無ければ None。"""
    stripped = text.lstrip()
    open_tag = f"<{tag}>"
    close_tag = f"</{tag}>"
    if not stripped.startswith(open_tag):
        return None
    start = len(open_tag)
    end = stripped.rfind(close_tag)
    if end < start:
        return None
    return stripped[start:end]


def _find_open_tag(text, tag, pos):
    """pos 以降で <tag> または <tag ...> の (start, gt_pos) を返す。無ければ (-1, -1)。"""
    open_prefix = f"<{tag}"
    prefix_len = len(open_prefix)
    n = len(text)
    while True:
        start = text.find(open_prefix, pos)
        if start < 0:
            return -1, -1
        after = start + prefix_len
        # <t3_context_x> のような別タグは対象外 (直後は '>' か空白のみ許す)
        if after < n and text[after] != ">" and not text[after].isspace():
            pos = after
            continue
        gt = text.find(">", after)
        if gt < 0:
            return -1, -1
        return start, gt


def strip_wrapper(text, tag):
    """<tag ...>...</tag> をネスト対応・線形時間で除去する。

    閉じタグが無い開きタグは本文中の言及とみなし、後続を捨てずそのまま残す。
    """
    close_tag = f"</{tag}>"
    close_len = len(close_tag)
    parts = []
    pos = 0
    while True:
        start, gt = _find_open_tag(text, tag, pos)
        if start < 0:
            break
        depth = 1
        scan = gt + 1
        while depth > 0:
            next_open, next_gt = _find_open_tag(text, tag, scan)
            next_close = text.find(close_tag, scan)
            if next_close < 0:
                break
            if 0 <= next_open < next_close:
                depth += 1
                scan = next_gt + 1
            else:
                depth -= 1
                scan = next_close + close_len
        if depth > 0:
            # 閉じタグが無い場合は開きタグだけ残して先へ進む
            parts.append(text[pos : gt + 1])
            pos = gt + 1
            continue
        parts.append(text[pos:start])
        pos = scan
    parts.append(text[pos:])
    return "".join(parts)


def strip_antigravity_wrappers(text):
    """USER_INPUT のラッパーを外して本文だけにする。"""
    for tag in WRAPPER_TAGS:
        text = strip_wrapper(text, tag)
    for tag in REQUEST_TAGS:
        inner = _extract_leading_inner(text, tag)
        if inner is not None:
            text = inner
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
        # ツール呼び出し途中の発話・thinking はノイズになるため最終返答のみ保存する
        if rec.get("tool_calls") or not isinstance(content, str) or not content:
            return None
        text = clean_text(content, "assistant")
        role = "assistant"
    else:
        return None

    if role == "user" and is_handoff_noise(text):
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
