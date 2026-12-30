"""backfill over a fixture tree."""

import shutil

import pytest

from myak import backfill, config
from tests.idx_helpers import FIXTURES, count, setup_env


@pytest.fixture
def env(db_env, tmp_path, monkeypatch):
    e = setup_env(db_env, tmp_path, monkeypatch)
    projects = tmp_path / "projects"
    monkeypatch.setattr(config, "PROJECTS_DIR", projects)
    for slug in ("-Users-x-alpha", "-Users-x-beta"):
        d = projects / slug
        d.mkdir(parents=True)
        shutil.copy(FIXTURES / "session_basic.jsonl", d / f"sess-{slug.rsplit('-', 1)[1]}.jsonl")
    sub = projects / "-Users-x-alpha" / "sess-alpha" / "subagents"
    sub.mkdir(parents=True)
    shutil.copy(FIXTURES / "subagents" / "agent-a1.jsonl", sub / "agent-a1.jsonl")
    shutil.copy(FIXTURES / "subagents" / "agent-a1.meta.json", sub / "agent-a1.meta.json")
    e.conn.close()
    return e


def snapshot(env):
    import sqlite3

    c = sqlite3.connect(str(env.db_path))
    try:
        return (
            c.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
            c.execute("SELECT COUNT(*) FROM segments").fetchone()[0],
        )
    finally:
        c.close()


def test_backfill_twice_is_identical(env, capsys):
    assert backfill.backfill() == 0
    first = snapshot(env)
    assert first[0] == 2 and first[1] > 4
    assert backfill.backfill() == 0
    assert snapshot(env) == first
    # even after losing the local cursors the DB does not grow
    env.state.reset_all()
    assert backfill.backfill() == 0
    assert snapshot(env) == first
    assert "Backfill complete" in capsys.readouterr().out


def test_subagent_rows_have_agent_type(env):
    import sqlite3

    backfill.backfill()
    c = sqlite3.connect(str(env.db_path))
    rows = c.execute(
        "SELECT session_id, agent_id, agent_type FROM segments WHERE agent_id != ''"
    ).fetchall()
    c.close()
    assert rows == [("sess-alpha", "a1", "general-purpose")] * 3


def test_project_filter(env):
    import sqlite3

    assert backfill.backfill(project_filter="beta") == 0
    c = sqlite3.connect(str(env.db_path))
    assert count(c, "sessions") == 1
    assert count(c, where="agent_id != ''") == 0
    c.close()


def test_rebuild_fts(env, capsys):
    import sqlite3

    backfill.backfill(rebuild_fts=True)
    assert "FTS index rebuilt" in capsys.readouterr().out
    c = sqlite3.connect(str(env.db_path))
    assert c.execute(
        "SELECT COUNT(*) FROM segments_fts WHERE segments_fts MATCH '\"deprecated\"'"
    ).fetchone()[0] >= 1
    c.close()


def test_refuses_on_v0(db_env, tmp_path, monkeypatch, capsys):
    from tests.test_db_migration import make_v0

    monkeypatch.setattr(config, "STATE_DB_PATH", tmp_path / "st" / "s.db")
    db_env.memory_dir.mkdir(parents=True)
    make_v0(db_env.db_path).close()
    assert backfill.backfill() == 1
    assert "migrate" in capsys.readouterr().err


def test_main_cli(env, monkeypatch):
    monkeypatch.setattr("sys.argv", ["myak-backfill", "--project", "alpha", "--rebuild-fts"])
    with pytest.raises(SystemExit) as e:
        backfill.main()
    assert e.value.code == 0
    assert snapshot(env)[0] == 1
    monkeypatch.setattr("sys.argv", ["myak-backfill", "beta"])
    with pytest.raises(SystemExit):
        backfill.main()
    assert snapshot(env)[0] == 2


def test_missing_projects_dir(db_env, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DB_PATH", tmp_path / "st" / "s.db")
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path / "none")
    assert backfill.backfill() == 0


def test_backfill_counts_locked_files_and_exits_nonzero(env, monkeypatch, capsys):
    from myak.db import DatabaseLocked

    real = backfill.index_transcript_tree

    def flaky(conn, path, *a, **k):
        if "alpha" in str(path):
            raise DatabaseLocked("database is locked")
        return real(conn, path, *a, **k)

    monkeypatch.setattr(backfill, "index_transcript_tree", flaky)
    assert backfill.backfill() == 3
    cap = capsys.readouterr()
    assert "Locked (not indexed" in cap.err and "sess-alpha.jsonl" in cap.err
    assert "Sessions indexed: 1" in cap.out
    monkeypatch.setattr(backfill, "index_transcript_tree", real)
    assert backfill.backfill() == 0


@pytest.fixture
def multisource(env):
    from tests.idx_helpers import write
    from tests.test_antigravity_integration import ag_user, body
    from tests.test_transcript_codex import message, meta

    for root, sid in [(config.ANTIGRAVITY_DIR, "conversation-one"),
                      (config.T3_ANTIGRAVITY_DIR / "profile", "conversation-two")]:
        logs = root / "brain" / sid / ".system_generated" / "logs"
        write(logs / "transcript.jsonl", [ag_user(1, body(1))])
        if sid == "conversation-one":
            write(logs / "transcript_full.jsonl", [ag_user(2, body(2))])
        write(logs / "other.jsonl", [ag_user(3, body(3))])
    write(config.ANTIGRAVITY_DIR / "unrelated" / "transcript.jsonl", [ag_user(4, body(4))])
    dated = config.CODEX_SESSIONS_DIR / "2026" / "12" / "30"
    write(dated / "rollout.jsonl", [meta(id="thread", cwd="/src/new-app"), message(id="m1")])
    write(dated / "other.jsonl", [meta(id="standalone"), message(id="m2")])
    return env


def indexed_rows():
    from contextlib import closing

    with closing(config.get_connection()) as conn:
        return conn.execute(
            "SELECT source, session_id, project_path, uuid FROM segments "
            "JOIN sessions USING (session_id) ORDER BY session_id, uuid"
        ).fetchall()


def test_all_sources_and_full_deduplication(multisource, capsys, monkeypatch):
    calls = []
    original = backfill.index_transcript_tree

    def track(conn, path, *args, **kwargs):
        calls.append(path)
        return original(conn, path, *args, **kwargs)

    monkeypatch.setattr(backfill, "index_transcript_tree", track)
    assert backfill.backfill() == 0
    out = capsys.readouterr().out
    for source in ("claude-code", "antigravity", "codex"):
        assert f"[{source}] 2 indexed" in out
    assert [p.name for p in calls if "conversation-one" in p.parts] == ["transcript_full.jsonl"]
    rows = indexed_rows()
    assert [r for r in rows if r[0] != "claude-code"] == [
        ("antigravity", "conversation-one", "antigravity", "ag:conversation-one:2"),
        ("antigravity", "conversation-two", "antigravity", "ag:conversation-two:1"),
        ("codex", "standalone", "codex", "codex:standalone:m2"),
        ("codex", "thread", "src-new-app", "codex:thread:m1"),
    ]
    assert backfill.backfill() == 0
    assert indexed_rows() == rows
    multisource.state.reset_all()
    assert backfill.backfill() == 0
    assert indexed_rows() == rows


@pytest.mark.parametrize("source", ["claude-code", "antigravity", "codex"])
def test_cli_source_selection(multisource, source, capsys):
    from myak import cli

    assert cli.main(["backfill", "--source", source]) == 0
    assert {row[0] for row in indexed_rows()} == {source}
    out = capsys.readouterr().out
    assert f"[{source}] 2 indexed" in out
    assert cli.main(["backfill", "--source", "invalid"]) == 2


@pytest.mark.parametrize(("pattern", "expected"), [
    ("conversation-two", "conversation-two"), ("src/new", "thread"),
    ("src-new", "thread"), ("codex", "standalone"),
])
def test_multi_source_project_filter(multisource, pattern, expected):
    assert backfill.backfill(project_filter=pattern) == 0
    assert [r[1] for r in indexed_rows()] == [expected]


def test_antigravity_project_filter_uses_known_session(multisource):
    conn = config.get_connection()
    conn.execute(
        "INSERT INTO sessions(session_id, project_path) VALUES ('conversation-one','work-xyz')"
    )
    conn.close()
    assert backfill.backfill(source="antigravity", project_filter="xyz") == 0
    assert [r[1:3] for r in indexed_rows()] == [("conversation-one", "work-xyz")]


def test_source_directories_and_files_do_not_follow_symlinks(env, tmp_path):
    from tests.idx_helpers import write
    from tests.test_antigravity_integration import ag_user, body
    from tests.test_transcript_codex import message, meta

    outside = tmp_path / "outside"
    codex = write(outside / "codex.jsonl", [meta(id="outside"), message()])
    ag = write(outside / "brain/c/.system_generated/logs/transcript.jsonl", [ag_user(1, body(1))])
    config.CODEX_SESSIONS_DIR.mkdir()
    (config.CODEX_SESSIONS_DIR / "file.jsonl").symlink_to(codex)
    (config.CODEX_SESSIONS_DIR / "year").symlink_to(outside, target_is_directory=True)
    config.T3_ANTIGRAVITY_DIR.symlink_to(outside, target_is_directory=True)
    brain = config.ANTIGRAVITY_DIR / "brain"
    logs = brain / "safe" / ".system_generated" / "logs"
    write(logs / "transcript.jsonl", [ag_user(9, body(9))])
    (logs / "transcript_full.jsonl").symlink_to(ag)
    (brain / "linked").symlink_to(outside / "brain" / "c", target_is_directory=True)
    assert backfill.backfill(source="antigravity") == 0
    assert backfill.backfill(source="codex") == 0
    assert indexed_rows() == [("antigravity", "safe", "antigravity", "ag:safe:9")]


def test_codex_backfill_indexes_parent_first_and_skips_imports_and_guardian(env):
    from tests.idx_helpers import write
    from tests.test_transcript_codex import message, meta

    root = config.CODEX_SESSIONS_DIR
    write(root / "a-child.jsonl", [
        meta(id="child", forked_from_id="parent"), message(id="shared"), message(id="new"),
    ])
    write(root / "b-import.jsonl", [
        meta(id="import"), message(), message("assistant", "[external_agent_tool_result: foo]"),
    ])
    write(root / "c-guardian.jsonl", [
        meta(id="guardian", source={"subagent": {"other": "guardian"}}), message(),
    ])
    write(root / "z-parent.jsonl", [meta(id="parent"), message(id="shared")])
    assert backfill.backfill(source="codex") == 0
    assert [r[3] for r in indexed_rows()] == ["codex:child:new", "codex:parent:shared"]
