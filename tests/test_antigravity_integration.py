"""Antigravity の索引 / hook / CLI の結合テスト。"""

import io
import json
import os
import sqlite3

import pytest

from myak import cli, config, hooks, indexer
from myak.source import SOURCE_ANTIGRAVITY, validate_source
from tests.idx_helpers import count, setup_env, write

BODY = "Please refactor the indexer module so it handles both formats cleanly. "
CWD = "/Users/x/proj"
SLUG = "Users-x-proj"
CONV = "conv-abc"


def ag_user(step, text, ts="2026-12-18T10:00:00Z"):
    return {"type": "USER_INPUT", "step_index": step, "created_at": ts,
            "content": (
                f"<user_request>{text}</user_request>"
                "<ADDITIONAL_METADATA>m</ADDITIONAL_METADATA>"
            )}


def ag_planner(step, text, ts="2026-12-18T10:00:05Z", **extra):
    d = {"type": "PLANNER_RESPONSE", "step_index": step, "created_at": ts, "content": text}
    d.update(extra)
    return d


def body(n):
    return f"{BODY}number {n} " + "padding words for length " * 3


@pytest.fixture
def env(db_env, tmp_path, monkeypatch):
    e = setup_env(db_env, tmp_path, monkeypatch)
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path / "projects")
    e.ag_root = tmp_path / "antigravity"
    e.t3_root = tmp_path / "t3-antigravity"
    monkeypatch.setattr(config, "ANTIGRAVITY_DIR", e.ag_root)
    monkeypatch.setattr(config, "T3_ANTIGRAVITY_DIR", e.t3_root)
    monkeypatch.setenv("MYAK_DIR", str(db_env.memory_dir))
    monkeypatch.setenv("MYAK_STATE_DIR", str(tmp_path / "state"))
    e.logs = e.ag_root / "brain" / CONV / ".system_generated" / "logs"
    e.transcript = e.logs / "transcript.jsonl"
    e.log = tmp_path / "state" / "hook.log"
    yield e
    e.conn.close()


def rows(env, sql, params=()):
    c = sqlite3.connect(str(env.db_path))
    try:
        return c.execute(sql, params).fetchall()
    finally:
        c.close()


def standard_records():
    return [
        ag_user(0, body(1)),
        ag_planner(1, "short"),  # too short
        ag_planner(2, body(2), tool_calls=[{"name": "x"}]),  # tool call turn
        {"type": "GENERIC", "step_index": 3, "content": body(3)},
        ag_planner(4, body(4)),
    ]


# --- indexer --------------------------------------------------------------------


def test_index_transcript_tree_antigravity(env):
    write(env.transcript, standard_records())
    n = indexer.index_transcript_tree(
        env.conn, env.transcript, SLUG, fmt="antigravity", session_id=CONV, cwd=CWD
    )
    assert n == 2
    assert rows(env, "SELECT uuid, role, source, agent_id FROM segments ORDER BY uuid") == [
        (f"ag:{CONV}:0", "user", "antigravity", ""),
        (f"ag:{CONV}:4", "assistant", "antigravity", ""),
    ]
    assert rows(env, "SELECT session_id, project_path, cwd, segment_count FROM sessions") == [
        (CONV, SLUG, CWD, 2)
    ]


def test_session_id_inferred_from_path_and_project_from_cwd(env):
    write(env.transcript, standard_records())
    indexer.index_transcript_tree(env.conn, env.transcript, fmt="antigravity", cwd=CWD)
    assert rows(env, "SELECT session_id, project_path FROM sessions") == [(CONV, SLUG)]


def test_incremental_indexing_only_reads_new_lines(env):
    write(env.transcript, [ag_user(0, body(1))])
    kw = dict(fmt="antigravity", session_id=CONV, cwd=CWD)
    assert indexer.index_transcript_tree(env.conn, env.transcript, SLUG, **kw) == 1
    assert indexer.index_transcript_tree(env.conn, env.transcript, SLUG, **kw) == 0
    with open(env.transcript, "ab") as f:
        f.write(json.dumps(ag_planner(1, body(2))).encode() + b"\n")
    assert indexer.index_transcript_tree(env.conn, env.transcript, SLUG, **kw) == 1
    assert rows(env, "SELECT COUNT(*) FROM segments") == [(2,)]


def test_prefers_transcript_full_and_dedupes_by_step_index(env):
    write(env.transcript, [ag_user(0, body(1)), ag_planner(1, body(2))])
    kw = dict(fmt="antigravity", session_id=CONV, cwd=CWD)
    assert indexer.index_transcript_tree(env.conn, env.transcript, SLUG, **kw) == 2
    # 後から transcript_full.jsonl ができ、同じ step を含む → 重複せず新しい step だけ増える
    full = env.logs / "transcript_full.jsonl"
    write(full, [ag_user(0, body(1)), ag_planner(1, body(2)), ag_planner(5, body(5))])
    assert indexer.index_transcript_tree(env.conn, env.transcript, SLUG, **kw) == 1
    assert rows(env, "SELECT uuid FROM segments ORDER BY uuid") == [
        (f"ag:{CONV}:0",), (f"ag:{CONV}:1",), (f"ag:{CONV}:5",),
    ]
    assert rows(env, "SELECT segment_count FROM sessions") == [(3,)]


def test_symlinked_full_transcript_is_ignored(env):
    write(env.transcript, [ag_user(0, body(1))])
    outside = env.tmp / "outside.jsonl"
    write(outside, [ag_user(0, body(9)), ag_planner(1, body(8))])
    os.symlink(outside, env.logs / "transcript_full.jsonl")
    n = indexer.index_transcript_tree(
        env.conn, env.transcript, SLUG, fmt="antigravity", session_id=CONV
    )
    assert n == 1


def test_antigravity_does_not_scan_subagents(env):
    write(env.transcript, [ag_user(0, body(1))])
    sub = env.logs / "transcript" / "subagents"
    write(sub / "agent-a1.jsonl", [ag_user(0, body(7))])
    indexer.index_transcript_tree(
        env.conn, env.transcript, SLUG, fmt="antigravity", session_id=CONV
    )
    assert rows(env, "SELECT COUNT(*) FROM segments") == [(1,)]


def test_unsupported_format_raises(env):
    write(env.transcript, [ag_user(0, body(1))])
    with pytest.raises(ValueError):
        indexer.index_transcript_tree(env.conn, env.transcript, fmt="gemini")
    with pytest.raises(ValueError):
        indexer.index_session(env.conn, env.transcript, fmt="gemini")


def test_claude_code_default_source_unchanged(env):
    from tests.idx_helpers import rec, text

    t = env.tmp / "projects" / "-Users-x-proj" / "s1.jsonl"
    write(t, [rec("u1", "user", text(1)), rec("a1", "assistant", text(2))])
    assert indexer.index_transcript_tree(env.conn, t) == 2
    assert rows(env, "SELECT DISTINCT source FROM segments") == [("claude-code",)]


def test_explicit_source_override(env):
    write(env.transcript, [ag_user(0, body(1))])
    indexer.index_session(
        env.conn, env.transcript, SLUG, session_id=CONV, fmt="antigravity", source="custom"
    )
    assert rows(env, "SELECT DISTINCT source FROM segments") == [("custom",)]


def test_antigravity_source_is_not_reserved():
    assert validate_source("antigravity") == SOURCE_ANTIGRAVITY == "antigravity"


def test_cwd_arg_overrides_record_cwd(env):
    from tests.idx_helpers import rec, text

    t = env.tmp / "s.jsonl"
    write(t, [rec("u1", "user", text(1))])
    indexer.index_session(env.conn, t, "p", cwd="/override")
    assert rows(env, "SELECT cwd FROM sessions") == [("/override",)]


# --- hook -----------------------------------------------------------------------


def hook_payload(path, **extra):
    d = {"transcriptPath": str(path), "conversationId": CONV, "cwd": CWD}
    d.update(extra)
    return json.dumps(d)


def test_hook_stop_antigravity_indexes_incrementally(env, capsys):
    write(env.transcript, [ag_user(0, body(1)), ag_planner(1, body(2))])
    assert hooks.dispatch("stop", hook_payload(env.transcript), fmt="antigravity") == 0
    assert rows(env, "SELECT COUNT(*) FROM segments WHERE source = 'antigravity'") == [(2,)]
    assert rows(env, "SELECT session_id, project_path, cwd FROM sessions") == [
        (CONV, SLUG, CWD)
    ]
    with open(env.transcript, "ab") as f:
        f.write(json.dumps(ag_planner(2, body(3))).encode() + b"\n")
    hooks.dispatch("stop", hook_payload(env.transcript), fmt="antigravity")
    hooks.dispatch("stop", hook_payload(env.transcript), fmt="antigravity")
    assert rows(env, "SELECT COUNT(*) FROM segments") == [(3,)]
    assert capsys.readouterr().out == ""


def test_hook_accepts_snake_case_transcript_path(env):
    write(env.transcript, [ag_user(0, body(1))])
    payload = json.dumps({"transcript_path": str(env.transcript), "conversationId": CONV})
    hooks.dispatch("stop", payload, fmt="antigravity")
    assert rows(env, "SELECT COUNT(*) FROM segments") == [(1,)]


def test_hook_session_id_inferred_without_conversation_id(env):
    write(env.transcript, [ag_user(0, body(1))])
    payload = json.dumps({"transcriptPath": str(env.transcript), "cwd": ""})
    hooks.dispatch("stop", payload, fmt="antigravity")
    assert rows(env, "SELECT session_id FROM sessions") == [(CONV,)]


def test_hook_accepts_t3_root(env):
    t3_logs = env.t3_root / "brain" / "conv-t3" / ".system_generated" / "logs"
    t = t3_logs / "transcript.jsonl"
    write(t, [ag_user(0, body(1))])
    hooks.dispatch("stop", hook_payload(t, conversationId="conv-t3"), fmt="antigravity")
    assert rows(env, "SELECT session_id FROM sessions") == [("conv-t3",)]


def test_hook_prefers_full_transcript(env):
    write(env.transcript, [ag_user(0, body(1))])
    write(env.logs / "transcript_full.jsonl", [ag_user(0, body(1)), ag_planner(1, body(2))])
    hooks.dispatch("stop", hook_payload(env.transcript), fmt="antigravity")
    assert rows(env, "SELECT COUNT(*) FROM segments") == [(2,)]


def test_hook_symlinked_full_falls_back_to_transcript(env):
    write(env.transcript, [ag_user(0, body(1))])
    outside = env.tmp / "outside.jsonl"
    write(outside, [ag_user(0, body(1)), ag_planner(1, body(2))])
    os.symlink(outside, env.logs / "transcript_full.jsonl")
    hooks.dispatch("stop", hook_payload(env.transcript), fmt="antigravity")
    assert rows(env, "SELECT COUNT(*) FROM segments") == [(1,)]


def test_prefer_full_rejects_full_resolving_outside_root(env, monkeypatch):
    write(env.transcript, [ag_user(0, body(1))])
    outside = env.tmp / "outside.jsonl"
    write(outside, [ag_user(0, body(1)), ag_planner(1, body(2))])
    full = env.logs / "transcript_full.jsonl"
    full.write_text("{}\n")
    root = env.ag_root.resolve()
    # resolve_transcript_path が (race 等で) full を返しても、root 外に解決されるなら採用しない
    monkeypatch.setattr(
        hooks.transcript_antigravity, "resolve_transcript_path", lambda p: outside
    )
    assert hooks._prefer_full_transcript(env.transcript.resolve(), root) == env.transcript.resolve()
    # 解決不能なら元のパス
    monkeypatch.setattr(
        hooks.transcript_antigravity, "resolve_transcript_path", lambda p: env.tmp / "gone.jsonl"
    )
    assert hooks._prefer_full_transcript(env.transcript.resolve(), root) == env.transcript.resolve()


def test_hook_rejects_path_outside_roots(env):
    outside = env.tmp / "elsewhere" / "transcript.jsonl"
    write(outside, [ag_user(0, body(1))])
    hooks.dispatch("stop", hook_payload(outside), fmt="antigravity")
    assert not env.db_path.exists() or rows(env, "SELECT COUNT(*) FROM segments") == [(0,)]
    assert "rejected" in env.log.read_text()


def test_hook_rejects_dotdot_traversal(env):
    outside = env.tmp / "elsewhere" / "transcript.jsonl"
    write(outside, [ag_user(0, body(1))])
    env.ag_root.mkdir(parents=True, exist_ok=True)
    sneaky = env.ag_root / ".." / "elsewhere" / "transcript.jsonl"
    hooks.dispatch("stop", hook_payload(sneaky), fmt="antigravity")
    assert rows(env, "SELECT COUNT(*) FROM segments") == [(0,)]
    assert "rejected" in env.log.read_text()


def test_hook_rejects_symlinked_transcript(env):
    real = env.tmp / "real.jsonl"
    write(real, [ag_user(0, body(1))])
    env.logs.mkdir(parents=True, exist_ok=True)
    link = env.logs / "transcript.jsonl"
    os.symlink(real, link)
    hooks.dispatch("stop", hook_payload(link), fmt="antigravity")
    assert rows(env, "SELECT COUNT(*) FROM segments") == [(0,)]
    assert "rejected" in env.log.read_text()


def test_hook_rejects_non_jsonl_and_directory(env):
    txt = env.logs / "transcript.txt"
    env.logs.mkdir(parents=True, exist_ok=True)
    txt.write_text("{}\n")
    hooks.dispatch("stop", hook_payload(txt), fmt="antigravity")
    hooks.dispatch("stop", hook_payload(env.logs), fmt="antigravity")
    assert rows(env, "SELECT COUNT(*) FROM segments") == [(0,)]
    assert env.log.read_text().count("rejected") == 2


def test_hook_rejects_claude_projects_path_in_antigravity_mode(env):
    t = env.tmp / "projects" / "-Users-x-proj" / "s.jsonl"
    write(t, [ag_user(0, body(1))])
    hooks.dispatch("stop", hook_payload(t), fmt="antigravity")
    assert rows(env, "SELECT COUNT(*) FROM segments") == [(0,)]


def test_hook_missing_path_and_missing_file_are_logged(env):
    hooks.dispatch("stop", json.dumps({"conversationId": CONV}), fmt="antigravity")
    hooks.dispatch("stop", hook_payload(env.logs / "nope.jsonl"), fmt="antigravity")
    text = env.log.read_text()
    assert "no transcriptPath" in text
    assert "not found" in text


def test_hook_unknown_format_fails_open(env):
    write(env.transcript, [ag_user(0, body(1))])
    assert hooks.dispatch("stop", hook_payload(env.transcript), fmt="gemini") == 0
    assert "unknown hook format" in env.log.read_text()
    assert rows(env, "SELECT COUNT(*) FROM segments") == [(0,)]


def test_hook_default_format_still_requires_snake_case_key(env):
    write(env.transcript, [ag_user(0, body(1))])
    hooks.dispatch("stop", hook_payload(env.transcript))  # claude-code fmt, camelCase key
    assert "no transcript_path" in env.log.read_text()


def test_hook_indexer_error_fails_open(env, monkeypatch):
    write(env.transcript, [ag_user(0, body(1))])

    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(hooks, "index_transcript_tree", boom)
    assert hooks.dispatch("stop", hook_payload(env.transcript), fmt="antigravity") == 0
    assert "kaboom" in env.log.read_text()


def test_hook_skips_non_brain_transcript_without_conversation_id(env):
    unstructured = env.ag_root / "misc" / "transcript.jsonl"
    write(unstructured, [ag_user(0, body(1))])
    payload = json.dumps({"transcriptPath": str(unstructured), "cwd": CWD})
    assert hooks.dispatch("stop", payload, fmt="antigravity") == 0
    assert count(env.conn) == 0
    assert "cannot infer session_id" in env.log.read_text()


def test_index_tree_skips_generic_transcript_without_session_id(env, tmp_path):
    unstructured = tmp_path / "misc" / "transcript.jsonl"
    write(unstructured, [ag_user(0, body(1))])
    assert indexer.index_transcript_tree(env.conn, unstructured, fmt="antigravity", cwd=CWD) == 0
    assert count(env.conn) == 0


def test_hook_non_stop_events_rejected_for_antigravity_format(env):
    write(env.transcript, [ag_user(0, body(1))])
    assert hooks.dispatch("session-end", hook_payload(env.transcript), fmt="antigravity") == 0
    assert count(env.conn) == 0
    assert "only supported for 'stop'" in env.log.read_text()


# --- CLI ------------------------------------------------------------------------


def test_cli_hook_stop_format_antigravity(env, monkeypatch):
    write(env.transcript, [ag_user(0, body(1)), ag_planner(1, body(2))])
    monkeypatch.setattr("sys.stdin", io.StringIO(hook_payload(env.transcript)))
    assert cli.main(["hook", "stop", "--format", "antigravity"]) == 0
    assert rows(env, "SELECT source, COUNT(*) FROM segments GROUP BY source") == [
        ("antigravity", 2)
    ]


def test_cli_hook_rejects_unknown_format(env):
    with pytest.raises(SystemExit) as ei:
        cli.main(["hook", "stop", "--format", "gemini"])
    assert ei.value.code == 2


def test_cli_index_format_antigravity(env, capsys):
    write(env.transcript, [ag_user(0, body(1)), ag_planner(1, body(2))])
    assert cli.main(
        ["index", "--file", str(env.transcript), "--format", "antigravity", "--cwd", CWD]
    ) == 0
    assert "Indexed 2 segments" in capsys.readouterr().out
    assert rows(env, "SELECT session_id, project_path, cwd FROM sessions") == [
        (CONV, SLUG, CWD)
    ]
    assert rows(env, "SELECT DISTINCT source FROM segments") == [("antigravity",)]


def test_cli_index_explicit_project_and_session_win(env):
    write(env.transcript, [ag_user(0, body(1))])
    assert cli.main([
        "index", "--file", str(env.transcript), "--format", "antigravity",
        "--cwd", CWD, "--project", "custom-proj", "--session", "my-session",
    ]) == 0
    assert rows(env, "SELECT session_id, project_path FROM sessions") == [
        ("my-session", "custom-proj")
    ]


def test_cli_index_rejects_unknown_format(env):
    write(env.transcript, [ag_user(0, body(1))])
    assert cli.main(["index", "--file", str(env.transcript), "--format", "gemini"]) == 2


def test_query_source_antigravity(env, capsys):
    write(env.transcript, [
        ag_user(0, "zebrafish migration plan for the quarterly dashboards " + BODY),
        ag_planner(1, "zebrafish migration answer with the quarterly dashboards " + BODY),
    ])
    cli.main(["index", "--file", str(env.transcript), "--format", "antigravity", "--cwd", CWD])
    capsys.readouterr()
    cli.main(["query", "--json", "--no-hybrid", "--source", "antigravity", "zebrafish migration"])
    out = json.loads(capsys.readouterr().out)
    assert out and {r["source"] for r in out} == {"antigravity"}
    cli.main(["query", "--json", "--no-hybrid", "--source", "claude-code", "zebrafish migration"])
    assert json.loads(capsys.readouterr().out) == []
    assert count(env.conn, where="source = 'antigravity'") == 2
