"""Codex の JSONL パーサ、増分索引、CLI の結合テスト。"""

import pytest

from myak import cli, indexer
from myak import transcript_codex as codex
from myak.config import MAX_CONTENT_LENGTH, MIN_CONTENT_LENGTH
from myak.source import SOURCE_CODEX, validate_source
from tests.idx_helpers import append, setup_env, text, write

BODY = text(1).strip()


def meta(**kwargs):
    return {"type": "session_meta", "payload": kwargs, "ordinal": 0}


def message(role="user", body=BODY, **kwargs):
    block = "input_text" if role == "user" else "output_text"
    return {
        "type": "response_item",
        "timestamp": "2026-12-28T00:00:00Z",
        "payload": {
            "type": "message", "role": role, "content": [{"type": block, "text": body}],
            **kwargs,
        },
    }


@pytest.fixture
def env(db_env, tmp_path, monkeypatch):
    e = setup_env(db_env, tmp_path, monkeypatch)
    yield e
    e.conn.close()


def test_only_user_and_final_assistant_messages(tmp_path):
    path = write(tmp_path / "rollout.jsonl", [
        meta(id="thread", session_id="other", cwd="/work/app"),
        message("developer"), message("system"), message("tool"),
        message("assistant", phase="commentary"), message("assistant", phase="analysis"),
        message(type="custom_tool_call"), message(type="reasoning"),
        {**message(), "type": "event_msg"}, {"type": "response_item", "payload": 42},
        message(content=None), message(content=[None, {}, {"type": "text", "text": 1}]),
        message(id="m1", content=[
            {"type": "input_text", "text": BODY},
            {"type": "input_image", "text": "ignore"},
            {"type": "text", "text": "suffix"},
        ]),
        message("assistant", phase="final_answer", id="m2"), message("assistant"),
    ])
    segments, offset = codex.extract_segments(path)
    assert offset == path.stat().st_size
    assert [(s["role"], s["uuid"], s["content"]) for s in segments] == [
        ("user", "codex:thread:m1", BODY + "\nsuffix"),
        ("assistant", "codex:thread:m2", BODY), ("assistant", None, BODY),
    ]
    assert all(s["timestamp"] == "2026-12-28T00:00:00Z" for s in segments)
    assert all(s["cwd"] == "/work/app" for s in segments)


def test_user_wrappers_and_separate_blocks():
    instructions = f"# AGENTS.md instructions for /work/app\n\n<INSTRUCTIONS>{BODY}</INSTRUCTIONS>"
    env = f"<environment_context>{BODY}</environment_context>"
    assert codex.record_to_segment(message(body=instructions + env), "s") is None
    wrappers = (
        f"<AGENTS.md>{BODY}</AGENTS.md><t3_code_instructions>{BODY}</t3_code_instructions>"
        f"<t3_context version='2'>{BODY}</t3_context><runtime_info>{BODY}</runtime_info>"
        f"<USER_SETTINGS_CHANGE>{BODY}</USER_SETTINGS_CHANGE>"
        f"<ADDITIONAL_METADATA>{BODY}</ADDITIONAL_METADATA>"
    )
    rec = message(content=[{"type": "input_text", "text": t} for t in (
        instructions, env, f"<USER_REQUEST>{wrappers}<user_request>{BODY}</user_request>"
        "</USER_REQUEST>", "末尾の補足",
    )])
    assert codex.record_to_segment(rec, "s")["content"] == BODY + "\n末尾の補足"
    with_tail = f"<user_request>{BODY}</user_request> 追記"
    assert codex.record_to_segment(message(body=with_tail), "s")["content"] == BODY + " 追記"
    mention = "例として <environment_context> の仕様を確認します。" + BODY
    assert codex.record_to_segment(message(body=mention), "s")["content"] == mention


@pytest.mark.parametrize("prefix", [
    "Context handoff (full_thread_summary):", '[T3 Code: the agent in T3 thread "',
])
def test_handoff_after_wrappers_and_cleaning(prefix):
    body = prefix + BODY
    wrapped = f"<environment_context>{BODY}</environment_context><user_request>"
    assert codex.record_to_segment(message(body=wrapped + "\x01 " + body + "</user_request>"),
                                   "s") is None
    assert codex.record_to_segment(message("assistant", body), "s") is None
    quoted = BODY + "\n" + body
    assert codex.record_to_segment(message(body=quoted), "s")["content"] == quoted


def test_redaction_before_length_limits():
    assert codex.record_to_segment(message(body="x" * (MIN_CONTENT_LENGTH - 1)), "s") is None
    secret = "ghp_" + "aB92cDEkL" * 4
    body = "x" * (MAX_CONTENT_LENGTH - 21) + " " + secret + " " + BODY
    result = codex.record_to_segment(message(body=body), "s")["content"]
    assert len(result) == MAX_CONTENT_LENGTH
    assert "[REDACTED:" in result and "ghp_" not in result


def test_incremental_tail_and_metadata(tmp_path):
    path = write(tmp_path / "session.jsonl", [{"type": "event_msg"}, meta(session_id="s")])
    start = path.stat().st_size
    append(path, [message(id="tail")], eol="")
    assert codex.extract_segments(path, start) == ([], start)
    segments, offset = codex.extract_segments(path, start, final=True)
    assert offset == path.stat().st_size
    assert segments[0]["uuid"] == "codex:s:tail"
    assert segments[0]["start_offset"] == start


def test_subagent_uses_first_meta_and_skips_inherited_ordinals(env):
    source = {"subagent": {"thread_spawn": {"parent_thread_id": "parent", "agent_role": "qa"}}}
    path = write(env.tmp / "child.jsonl", [
        meta(id="child", session_id="parent", source=source, forked_from_id="parent",
             cwd="/work/app", subagent_history_start_ordinal=149),
        meta(id="parent", cwd="/wrong"),
        {**message(id="old"), "ordinal": 130},
    ])
    header = codex.read_session_meta(path)
    assert header["source"] == source and header["agent_role"] == "qa"
    assert header["session_id"] == "child" and header["parent_thread_id"] == "parent"
    assert header["forked_from_id"] == "parent"
    assert indexer.index_session(env.conn, path, fmt="codex") == 0
    append(path, [
        {**message(id="old2"), "ordinal": 148},
        {**message("assistant", phase="final_answer", id="mine"), "ordinal": 149},
    ])
    assert indexer.index_transcript_tree(env.conn, path, fmt="codex") == 1
    assert env.conn.execute(
        "SELECT session_id, agent_id, agent_type, source, uuid FROM segments"
    ).fetchall() == [("parent", "child", "qa", "codex", "codex:parent:mine")]
    assert env.conn.execute("SELECT project_path, cwd FROM sessions").fetchone() == (
        "work-app", "/work/app"
    )
    env.state.reset_all()
    assert indexer.index_session(env.conn, path, fmt="codex") == 0


def test_fork_skips_marked_history_and_parent_message_ids(env):
    parent = write(env.tmp / "a.jsonl", [meta(id="parent"), message(id="shared")])
    fork = write(env.tmp / "b.jsonl", [
        meta(id="fork", forked_from_id="parent"), message(id="shared"),
        {**message("assistant"), "metadata": {"inherited_user_message": True}},
        message(id="new"),
    ])
    assert indexer.index_session(env.conn, parent, fmt="codex") == 1
    assert indexer.index_session(env.conn, fork, fmt="codex") == 1
    rows = env.conn.execute("SELECT session_id, agent_id, uuid FROM segments ORDER BY id")
    assert rows.fetchall() == [
        ("parent", "", "codex:parent:shared"), ("fork", "", "codex:fork:new"),
    ]


def test_codex_cli_override_and_fallback_keys(env):
    assert validate_source("codex") == SOURCE_CODEX
    path = write(env.tmp / "rollout.jsonl", [meta(id="original", cwd="/a"), message()])
    assert cli.main(["index", "--format", "codex", "--file", str(path), "--session", "override",
                     "--cwd", "/b", "--project", "project"]) == 0
    assert env.conn.execute("SELECT session_id, project_path, cwd FROM sessions").fetchall() == [
        ("override", "project", "/b")
    ]
    start = codex.extract_segments(path)[0][0]["start_offset"]
    assert env.conn.execute("SELECT uuid FROM segments").fetchone() == (f"f:{path.name}:{start}",)
    assert cli.main(["index", "--format", "codex", "--session", "override"]) == 2
    bare = write(env.tmp / "bare.jsonl", [message(id="only")])
    assert indexer.index_session(env.conn, bare, fmt="codex") == 1
    assert env.conn.execute(
        "SELECT project_path, cwd FROM sessions WHERE session_id='bare'"
    ).fetchone() == ("codex", None)


def test_fork_with_only_inherited_history_creates_no_empty_session(env):
    parent = write(env.tmp / "parent.jsonl", [meta(id="origin"), message(id="shared")])
    fork = write(env.tmp / "branch.jsonl", [
        meta(id="branch", forked_from_id="origin"), message(id="shared"),
    ])
    assert indexer.index_session(env.conn, parent, fmt="codex") == 1
    assert indexer.index_session(env.conn, fork, fmt="codex") == 0
    assert env.conn.execute("SELECT session_id FROM sessions").fetchall() == [("origin",)]
    assert env.state.get_cursor(fork)["offset"] == fork.stat().st_size
    append(fork, [message(id="fresh")])
    assert indexer.index_session(env.conn, fork, fmt="codex") == 1
    assert env.conn.execute(
        "SELECT uuid FROM segments WHERE session_id='branch'"
    ).fetchall() == [("codex:branch:fresh",)]


def test_missing_record_ordinal_uses_absolute_line_number_on_incremental_read(env):
    path = write(env.tmp / "sub.jsonl", [
        meta(id="sub", parent_thread_id="parent", agent_role="worker",
             subagent_history_start_ordinal=3),
        message(id="old1"),
    ])
    assert indexer.index_session(env.conn, path, fmt="codex") == 0
    append(path, [message(id="old2"), message("assistant", id="reply")])
    assert indexer.index_session(env.conn, path, fmt="codex") == 1
    assert env.conn.execute("SELECT uuid, agent_id, agent_type FROM segments").fetchall() == [
        ("codex:parent:reply", "sub", "worker"),
    ]


def test_codex_does_not_replace_unrelated_legacy_rows(env):
    env.conn.execute("INSERT INTO sessions(session_id) VALUES ('shared')")
    env.conn.execute(
        "INSERT INTO segments(session_id, role, content) VALUES ('shared', 'user', ?)", (BODY,)
    )
    path = write(env.tmp / "rollout.jsonl", [meta(id="shared"), message(id="m")])
    assert indexer.index_session(env.conn, path, fmt="codex") == 1
    assert env.conn.execute("SELECT uuid FROM segments ORDER BY id").fetchall() == [
        (None,), ("codex:shared:m",),
    ]
