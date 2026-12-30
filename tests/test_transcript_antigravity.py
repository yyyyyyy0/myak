"""Antigravity transcript パーサ (純粋関数) のテスト。"""

import json
import os
import time

import pytest

from myak import transcript_antigravity as ag
from myak.config import MAX_CONTENT_LENGTH

BODY = "Please refactor the indexer module so it handles both formats cleanly. "


def user(content, **extra):
    d = {"type": "USER_INPUT", "content": content, "step_index": 0,
         "created_at": "2026-12-18T10:00:00Z"}
    d.update(extra)
    return d


def planner(content, **extra):
    d = {"type": "PLANNER_RESPONSE", "content": content, "step_index": 1,
         "created_at": "2026-12-18T10:00:05Z"}
    d.update(extra)
    return d


# --- strip_antigravity_wrappers -------------------------------------------------


def test_strip_plain_text_untouched():
    assert ag.strip_antigravity_wrappers("hello world") == "hello world"


def test_strip_user_request_lowercase():
    text = f"<user_request>\n{BODY}\n</user_request>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"
    out = ag.strip_antigravity_wrappers(text).strip()
    assert out == BODY.strip()


def test_strip_user_request_uppercase():
    text = f"<USER_REQUEST>{BODY}</USER_REQUEST><ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"
    assert ag.strip_antigravity_wrappers(text) == BODY


def test_outer_user_request_then_inner_user_request():
    text = (
        "<USER_REQUEST>"
        "<t3_code_instructions>inst</t3_code_instructions>"
        "<user_request>inner body</user_request>"
        "<runtime_info>rt</runtime_info>"
        "</USER_REQUEST>"
    )
    assert ag.strip_antigravity_wrappers(text) == "inner body"


def test_inline_user_request_tag_in_body_is_preserved():
    text = "<USER_REQUEST>do <user_request>x</user_request> thing</USER_REQUEST>"
    assert ag.strip_antigravity_wrappers(text) == "do <user_request>x</user_request> thing"


def test_unclosed_user_request_falls_back_to_wrapper_stripping():
    text = f"<user_request>{BODY}"
    assert ag.strip_antigravity_wrappers(text) == text


@pytest.mark.parametrize(
    "tag",
    ["t3_code_instructions", "runtime_info", "ADDITIONAL_METADATA", "USER_SETTINGS_CHANGE",
     "t3_context"],
)
def test_strip_system_wrappers(tag):
    text = f"before <{tag}>secret system stuff</{tag}> after"
    assert ag.strip_antigravity_wrappers(text) == "before  after"


def test_strip_wrapper_with_attributes():
    text = 'a <t3_context version="1">ctx\nmore</t3_context> b'
    assert ag.strip_antigravity_wrappers(text) == "a  b"


def test_strip_wrapper_repeated_blocks():
    text = "<runtime_info>1</runtime_info>keep<runtime_info>2</runtime_info>"
    assert ag.strip_antigravity_wrappers(text) == "keep"


def test_strip_nested_wrapper():
    text = "<t3_context><t3_context>a</t3_context>b</t3_context>real"
    assert ag.strip_antigravity_wrappers(text) == "real"


def test_strip_unclosed_wrapper_preserves_tail():
    text = "how do I use <runtime_info> in prompts? please explain"
    assert ag.strip_antigravity_wrappers(text) == text


def test_strip_open_tag_without_gt_preserves_tail():
    text = "keep <t3_context version"
    assert ag.strip_antigravity_wrappers(text) == text


def test_similar_tag_names_are_not_stripped():
    text = "<t3_context_extra>stay</t3_context_extra> and <runtime_info_x>y</runtime_info_x>"
    assert ag.strip_antigravity_wrappers(text) == text


def test_wrapper_stripping_is_linear_on_adversarial_input():
    text = "<t3_context " * 20000 + "x"
    start = time.monotonic()
    ag.strip_antigravity_wrappers(text)
    assert time.monotonic() - start < 2


# --- record_to_segment -----------------------------------------------------------


def test_user_input_segment():
    seg = ag.record_to_segment(user(f"<user_request>{BODY}</user_request>"), "conv-1")
    assert seg == {
        "uuid": "ag:conv-1:0",
        "role": "user",
        "content": BODY.strip(),
        "timestamp": "2026-12-18T10:00:00Z",
        "is_sidechain": False,
        "agent_id": None,
        "cwd": None,
    }


def test_user_input_strips_noise_tags():
    text = f"<user_request>{BODY}<system-reminder>drop me</system-reminder></user_request>"
    seg = ag.record_to_segment(user(text), "c")
    assert "drop me" not in seg["content"]


def test_user_input_non_str_content_skipped():
    assert ag.record_to_segment(user(["a", "b"]), "c") is None
    assert ag.record_to_segment(user(None), "c") is None


def test_user_input_only_wrappers_skipped():
    rec = user("<t3_context>" + BODY + "</t3_context>")
    assert ag.record_to_segment(rec, "c") is None


def test_planner_response_segment():
    seg = ag.record_to_segment(planner(BODY), "conv-1")
    assert seg["role"] == "assistant"
    assert seg["uuid"] == "ag:conv-1:1"
    assert seg["content"] == BODY.strip()


def test_planner_response_with_tool_calls_skipped():
    assert ag.record_to_segment(planner(BODY, tool_calls=[{"name": "run"}]), "c") is None


def test_planner_response_empty_tool_calls_kept():
    assert ag.record_to_segment(planner(BODY, tool_calls=[]), "c") is not None


def test_planner_response_thinking_ignored():
    seg = ag.record_to_segment(planner(BODY, thinking="SECRET THOUGHTS " * 10), "c")
    assert "SECRET" not in seg["content"]
    assert ag.record_to_segment(planner("", thinking="SECRET THOUGHTS " * 10), "c") is None


@pytest.mark.parametrize("content", ["", None, 123, ["x"]])
def test_planner_response_bad_content_skipped(content):
    assert ag.record_to_segment(planner(content), "c") is None


@pytest.mark.parametrize("rec_type", ["GENERIC", "SYSTEM_MESSAGE", "WHATEVER", None])
def test_other_types_skipped(rec_type):
    assert ag.record_to_segment({"type": rec_type, "content": BODY * 2}, "c") is None


def test_non_dict_skipped():
    assert ag.record_to_segment("nope", "c") is None
    assert ag.record_to_segment(None, "c") is None


def test_min_length_boundary():
    assert ag.record_to_segment(planner("x" * 49), "c") is None
    assert ag.record_to_segment(planner("x" * 50), "c") is not None


def test_max_length_truncated():
    seg = ag.record_to_segment(planner("y" * (MAX_CONTENT_LENGTH + 5000)), "c")
    assert len(seg["content"]) == MAX_CONTENT_LENGTH


def test_secrets_are_redacted():
    token = "sk-ant-api03-" + "A" * 40
    seg = ag.record_to_segment(planner(f"my key is {token} " + BODY), "c")
    assert token not in seg["content"]


@pytest.mark.parametrize(
    "step_index,session_id,expected",
    [
        (7, "conv", "ag:conv:7"),
        (0, "conv", "ag:conv:0"),
        (True, "conv", None),
        ("7", "conv", None),
        (None, "conv", None),
        (7, "", None),
        (7, None, None),
    ],
)
def test_uuid_rules(step_index, session_id, expected):
    rec = planner(BODY)
    rec["step_index"] = step_index
    assert ag.record_to_segment(rec, session_id)["uuid"] == expected


def test_missing_step_index_has_no_uuid():
    rec = planner(BODY)
    del rec["step_index"]
    assert ag.record_to_segment(rec, "c")["uuid"] is None


def test_timestamp_non_str_becomes_empty():
    assert ag.record_to_segment(planner(BODY, created_at=123), "c")["timestamp"] == ""
    rec = planner(BODY)
    del rec["created_at"]
    assert ag.record_to_segment(rec, "c")["timestamp"] == ""


# --- extract_segments -----------------------------------------------------------


def test_extract_segments_offsets_and_incremental(tmp_path):
    path = tmp_path / "transcript.jsonl"
    recs = [user(BODY), {"type": "GENERIC", "content": "x"}, planner(BODY + "answer")]
    lines = [json.dumps(r).encode() + b"\n" for r in recs]
    path.write_bytes(b"".join(lines))
    segs, off = ag.extract_segments(path, session_id="c")
    assert [s["role"] for s in segs] == ["user", "assistant"]
    assert segs[0]["start_offset"] == 0
    assert segs[1]["start_offset"] == len(lines[0]) + len(lines[1])
    assert off == path.stat().st_size
    again, off2 = ag.extract_segments(path, start_offset=off, session_id="c")
    assert again == [] and off2 == off


def test_extract_segments_unterminated_tail_needs_final(tmp_path):
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(json.dumps(planner(BODY)).encode())
    assert ag.extract_segments(path, session_id="c")[0] == []
    segs, off = ag.extract_segments(path, final=True, session_id="c")
    assert len(segs) == 1 and off == path.stat().st_size


# --- resolve_transcript_path / infer_session_id ---------------------------------


def test_resolve_prefers_full(tmp_path):
    t = tmp_path / "transcript.jsonl"
    full = tmp_path / "transcript_full.jsonl"
    t.write_text("{}\n")
    full.write_text("{}\n")
    assert ag.resolve_transcript_path(t) == full
    assert ag.resolve_transcript_path(str(t)) == full


def test_resolve_without_full_returns_input(tmp_path):
    t = tmp_path / "transcript.jsonl"
    t.write_text("{}\n")
    assert ag.resolve_transcript_path(t) == t


def test_resolve_rejects_symlink_full(tmp_path):
    t = tmp_path / "transcript.jsonl"
    t.write_text("{}\n")
    target = tmp_path / "elsewhere.jsonl"
    target.write_text("{}\n")
    os.symlink(target, tmp_path / "transcript_full.jsonl")
    assert ag.resolve_transcript_path(t) == t


def test_resolve_ignores_other_names(tmp_path):
    other = tmp_path / "other.jsonl"
    (tmp_path / "transcript_full.jsonl").write_text("{}\n")
    assert ag.resolve_transcript_path(other) == other
    full = tmp_path / "transcript_full.jsonl"
    assert ag.resolve_transcript_path(full) == full


def test_resolve_full_directory_is_not_a_file(tmp_path):
    t = tmp_path / "transcript.jsonl"
    t.write_text("{}\n")
    (tmp_path / "transcript_full.jsonl").mkdir()
    assert ag.resolve_transcript_path(t) == t


def test_infer_session_id_from_brain_path(tmp_path):
    p = tmp_path / "brain" / "conv-abc" / ".system_generated" / "logs" / "transcript.jsonl"
    assert ag.infer_session_id(p) == "conv-abc"
    assert ag.infer_session_id(str(p)) == "conv-abc"


def test_infer_session_id_falls_back_to_stem_or_none(tmp_path):
    assert ag.infer_session_id(tmp_path / "foo" / "bar.jsonl") == "bar"
    p = tmp_path / "notbrain" / "conv" / ".system_generated" / "logs" / "transcript.jsonl"
    assert ag.infer_session_id(p) is None
    assert ag.infer_session_id("transcript.jsonl") is None
    assert ag.infer_session_id("transcript_full.jsonl") is None


def test_handoff_after_unwrapping():
    noise = "Context handoff (full_thread_summary):" + BODY
    assert ag.record_to_segment(user(f"<user_request>  {noise}</user_request>")) is None
    assert ag.record_to_segment(planner("\n" + noise))["content"] == noise.strip()
    quoted = "ここで引用します。\n" + noise
    assert ag.record_to_segment(user(quoted))["content"] == quoted.strip()
    request = '[T3 Code: the agent in T3 thread "a" sent this message, not the user.]\n' + BODY * 4
    assert ag.record_to_segment(user(request))["content"] == request.strip()
