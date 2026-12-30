"""segments.source (v3): マイグレーション・保存・導出・読み出し・CLI。"""

import asyncio
import io
import json
import sqlite3

import pytest
from mcp.client import Client
from mcp.types import Implementation

from myak import cli, db, mcp_server, query, source
from myak.save import save_memory
from tests.corpus_helpers import build_corpus
from tests.test_db_migration import counts, make_v0


@pytest.fixture
def mem(db_env, tmp_path, monkeypatch):
    from myak import config

    db_env.memory_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    monkeypatch.delenv("MYAK_SOURCE", raising=False)
    return db_env


def make_v2(path):
    conn = make_v0(path)
    for sql in db._V1_STEPS + db._V2_STEPS:
        conn.execute(sql)
    conn.execute("PRAGMA user_version=2")
    return conn


def seg_cols(conn):
    return {r[1] for r in conn.execute("PRAGMA table_info(segments)")}


# --- schema / migration -------------------------------------------------------------


def test_fresh_schema_is_v3_with_source(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "n.db"), isolation_level=None)
    db.create_schema(conn)
    assert db.CURRENT_VERSION == 3 and db.schema_version(conn) == 3
    assert "source" in seg_cols(conn)


def test_migrate_v2_to_v3_only_adds_column(tmp_path, monkeypatch):
    conn = make_v2(tmp_path / "memory.db")
    conn.isolation_level = None
    before = counts(conn)
    ran = []
    real = db._exec
    monkeypatch.setattr(db, "_exec", lambda c, sql: ran.append(sql) or real(c, sql))
    result = db.migrate(conn, backup_dir=tmp_path / "bk")
    assert ran == list(db._V3_STEPS)  # V2 の手順は再実行しない / UPDATE も無い
    assert result["status"] == "migrated" and result["from"] == 2 and result["version"] == 3
    assert db.schema_version(conn) == 3
    assert "source" in seg_cols(conn)
    assert counts(conn) == before
    assert conn.execute("SELECT COUNT(*) FROM segments WHERE source IS NOT NULL").fetchone()[0] == 0
    assert conn.execute(
        "SELECT rowid FROM segments_fts WHERE segments_fts MATCH '\"unique-token-zebra\"'"
    ).fetchall()
    assert list((tmp_path / "bk").glob("memory.db.bak-v2-*"))
    conn.close()


@pytest.mark.parametrize("maker", [make_v0, None])
def test_migrate_v0_and_v1_reach_v3(tmp_path, maker):
    if maker is None:
        conn = make_v0(tmp_path / "memory.db")
        for sql in db._V1_STEPS:
            conn.execute(sql)
        conn.execute("PRAGMA user_version=1")
    else:
        conn = maker(tmp_path / "memory.db")
    conn.isolation_level = None
    db.migrate(conn, backup_dir=tmp_path / "bk")
    assert db.schema_version(conn) == 3 and "source" in seg_cols(conn)
    conn.close()


# --- source rules ---------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "A b", "-x", "x" * 33, "claude-code", "Claude-Code", 5])
def test_validate_source_rejects(bad):
    with pytest.raises(source.InvalidSource):
        source.validate_source(bad)


def test_validate_source_lowercases():
    assert source.validate_source(" Muse ") == "muse"


@pytest.mark.parametrize(
    "name,expected",
    [
        ("claude-ai", "claude-desktop"),
        ("codex-mcp-client", "codex"),
        ("Codex-MCP-Client", "codex"),
        ("codex", "codex"),
        ("Claude Code", "claude-code-mcp"),
        ("claude-code", "claude-code-mcp"),
        ("My Client!", "my-client-"),
        ("", "mcp"),
        (None, "mcp"),
        ("-", "mcp"),
        ("x" * 80, "x" * 32),
    ],
)
def test_source_from_client_name(name, expected):
    assert source.source_from_client_name(name) == expected


def test_derive_legacy_source():
    assert source.derive_legacy_source("muse", "save:1") == "muse"
    assert source.derive_legacy_source(None, None) == "claude-code"
    assert source.derive_legacy_source(None, "abc") == "claude-code"
    assert source.derive_legacy_source(None, "save:abc") is None


# --- shared save ----------------------------------------------------------------------


def db_rows(mem):
    c = sqlite3.connect(str(mem.db_path))
    try:
        return c.execute(
            "SELECT s.session_id, g.source, s.project_path FROM sessions s "
            "JOIN segments g ON g.session_id = s.session_id"
        ).fetchall()
    finally:
        c.close()


def test_save_stores_source_and_project_path(mem):
    r = save_memory("remember the muse integration plan", source="Muse", session_id="desktop-a")
    assert r["saved"]
    assert db_rows(mem) == [("desktop-a", "muse", "muse")]


def test_save_existing_session_keeps_project_path(mem):
    save_memory("first note from the muse agent", source="muse", session_id="desktop-a")
    save_memory("second note from another agent", source="codex", session_id="desktop-a")
    rows = db_rows(mem)
    assert sorted(r[1] for r in rows) == ["codex", "muse"]
    assert {r[2] for r in rows} == {"muse"}


@pytest.mark.parametrize(
    "kwargs,needle",
    [
        ({"source": "claude-code"}, "reserved"),
        ({"source": "Bad Name"}, "Invalid source"),
        ({"content": "x" * 4001}, "too long"),
        ({"session_id": "has space"}, "Invalid session_id"),
        ({"role": "system"}, "Invalid role"),
        ({"session_id": 5}, "Invalid session_id"),
    ],
)
def test_save_rejects(mem, kwargs, needle):
    args = {"content": "a long enough memory text"} | kwargs
    r = save_memory(**args)
    assert not r["saved"] and needle in r["reason"]


def test_save_without_mcp_import():
    import subprocess
    import sys

    code = "import sys, myak.save; sys.exit(1 if 'mcp' in sys.modules else 0)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


# --- MCP -------------------------------------------------------------------------------


def _mcp_save(client_name, args):
    async def scenario():
        info = Implementation(name=client_name, version="1")
        async with Client(mcp_server.mcp, client_info=info) as client:
            return await client.call_tool("myak_save", args)

    return asyncio.run(scenario())


@pytest.mark.parametrize(
    "client,expected",
    [
        ("claude-ai", "claude-desktop"),
        ("codex-mcp-client", "codex"),
        ("claude-code", "claude-code-mcp"),
        ("Zed Editor", "zed-editor"),
    ],
)
def test_mcp_save_derives_source_from_client_info(mem, client, expected):
    args = {"content": "remember the platypus checklist", "session_id": "desktop-m"}
    res = _mcp_save(client, args)
    assert not res.is_error
    assert db_rows(mem)[0][1] == expected


def test_mcp_save_explicit_source_wins_and_reserved_rejected(mem):
    ok = _mcp_save("claude-ai", {"content": "remember the platypus checklist", "source": "Muse"})
    assert not ok.is_error and db_rows(mem)[0][1] == "muse"
    bad = _mcp_save(
        "claude-ai", {"content": "remember the other platypus note", "source": "claude-code"}
    )
    assert bad.is_error and "reserved" in bad.content[0].text


def test_codex_save_without_source_is_searchable_as_codex(mem):
    """Issue #16: Codex は clientInfo.name を "codex-mcp-client" と名乗る (CLI 0.177.4 で実測)。"""
    res = _mcp_save("codex-mcp-client", {"content": "the heliotrope lantern hangs over quay 47"})
    assert not res.is_error
    assert [r[1] for r in db_rows(mem)] == ["codex"]
    hit = mcp_server.myak_search("heliotrope lantern quay", source="codex")
    assert "hangs over quay 47" in hit  # 見出しには検索語が出るので、本文だけにある語で確かめる
    for other in ("codex-mcp-client", "claude-desktop", "claude-code", "mcp"):
        miss = mcp_server.myak_search("heliotrope lantern quay", source=other)
        assert "hangs over" not in miss


@pytest.mark.parametrize("ctx", [None, object()])
def test_client_source_never_raises(ctx):
    assert mcp_server._client_source(ctx) == "mcp"


def test_mcp_save_direct_call_falls_back_to_mcp(mem):
    mcp_server.myak_save("remember the platypus checklist", session_id="desktop-d")
    assert db_rows(mem)[0][1] == "mcp"


def test_mcp_search_source_filter(mem):
    save_memory("platypus checklist from muse agent", source="muse", session_id="desktop-a")
    save_memory("platypus checklist from codex agent", source="codex", session_id="desktop-b")
    out = mcp_server.myak_search("platypus checklist", source="muse")
    assert "muse agent" in out and "codex agent" not in out
    assert "| muse]" in out


# --- CLI save -----------------------------------------------------------------------------


def test_cli_save_args(mem, capsys):
    assert cli.main(["save", "--source", "muse", "remember", "the", "cli", "path"]) == 0
    assert "Saved to memory" in capsys.readouterr().out
    assert db_rows(mem)[0][1] == "muse"


def test_cli_save_stdin_dash_and_default_source(mem, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("note read from stdin text\n"))
    assert cli.main(["save", "-"]) == 0
    assert db_rows(mem)[0][1] == "cli"
    monkeypatch.setattr("sys.stdin", io.StringIO("another note from stdin without dash"))
    assert cli.main(["save", "--role", "user"]) == 0


def test_cli_save_env_source(mem, monkeypatch):
    monkeypatch.setenv("MYAK_SOURCE", "Codex")
    assert cli.main(["save", "text from the codex agent"]) == 0
    assert db_rows(mem)[0][1] == "codex"


@pytest.mark.parametrize("env", ["claude-code", "bad name"])
def test_cli_save_env_source_validated(mem, monkeypatch, capsys, env):
    monkeypatch.setenv("MYAK_SOURCE", env)
    assert cli.main(["save", "text from some agent here"]) == 1
    assert "Error" in capsys.readouterr().err


def test_cli_save_failures_exit_nonzero(mem, capsys):
    assert cli.main(["save", "short"]) == 1
    assert "too short" in capsys.readouterr().err
    assert cli.main(["save", "--source", "claude-code", "long enough text here"]) == 1
    assert cli.main(["save", "x" * 4001]) == 1


def test_cli_save_empty_source_is_rejected(mem, capsys):
    assert cli.main(["save", "--source", "", "long enough text here"]) == 1
    assert "Invalid source" in capsys.readouterr().err


def test_cli_save_stdin_is_bounded(mem, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("y" * 100_000))
    assert cli.main(["save", "-"]) == 1
    assert "too long (4001 chars" in capsys.readouterr().err


def test_cli_save_stdin_decode_error_exits_cleanly(mem, monkeypatch, capsys):
    raw = io.TextIOWrapper(io.BytesIO(b"\xff\xfe not utf-8 at all"), encoding="utf-8")
    monkeypatch.setattr("sys.stdin", raw)
    assert cli.main(["save", "-"]) == 1
    assert "could not read stdin" in capsys.readouterr().err


def test_mcp_search_empty_source_means_no_filter(mem):
    save_memory("wombat checklist from muse agent", source="muse", session_id="desktop-a")
    out = mcp_server.myak_search("wombat checklist", source="  ")
    assert "muse agent" in out


def test_cli_save_duplicate(mem, capsys):
    cli.main(["save", "--session-id", "desktop-z", "same text twice over"])
    cli.main(["save", "--session-id", "desktop-z", "same text twice over"])
    assert "Already saved" in capsys.readouterr().out


# --- query flags / formats -------------------------------------------------------------------


@pytest.fixture
def mixed(mem):
    conn = build_corpus(mem)
    conn.close()
    save_memory("garage notes written by the muse agent", source="muse", session_id="desktop-a")
    return mem


def test_legacy_rows_derive_claude_code(mixed):
    hits = query.search("garage", 10)
    by = {h["content"][:12]: h["agent_source"] for h in hits}
    assert by["automobile r"] == "claude-code"
    assert by["garage notes"] == "muse"


def test_query_json_and_source_filter(mixed, capsys):
    query.main(["garage", "--no-hybrid", "--json", "--source", "muse"])
    data = json.loads(capsys.readouterr().out)
    assert len(data) == 1
    assert set(data[0]) == {
        "id", "timestamp", "project", "role", "source", "session_id", "content"
    }
    assert isinstance(data[0]["id"], int)  # `myak context <id>` に渡す参照 ID
    assert data[0]["source"] == "muse" and data[0]["project"] == "muse"
    # --json は session_id と timestamp を切り詰めない
    assert data[0]["session_id"] == "desktop-a"
    assert "T" in data[0]["timestamp"]


def test_query_project_filter_case_insensitive(mixed, capsys):
    query.main(["garage", "--no-hybrid", "--json", "--project", "ALPHA"])
    data = json.loads(capsys.readouterr().out)
    assert data and all("alpha" in d["project"] for d in data)
    query.main(["garage", "--no-hybrid", "--json", "--project", "nomatch"])
    assert json.loads(capsys.readouterr().out) == []


def test_query_source_repeatable_and_plain_format(mixed, capsys):
    query.main(["garage", "--no-hybrid", "--source", "muse", "--source", "claude-code"])
    out = capsys.readouterr().out
    assert "| muse]" in out and "| claude-code]" in out


def test_unknown_source_shown_as_question_mark():
    r = {"project": "p", "timestamp": "2026-01-01", "role": "user", "content": "x",
         "agent_source": None}
    assert "[2026-01-01 | p | user | ?]" in query.format_plain([r], "q")


def test_hook_source_attribute_is_flattened_and_escaped():
    r = {"project": "p", "timestamp": "2026-01-01", "role": "user", "content": "x",
         "agent_source": 'a"b\n<c>'}
    out = json.loads(query.format_hook([r], "q"))["hookSpecificOutput"]["additionalContext"]
    line = next(ln for ln in out.splitlines() if ln.startswith("<past-memory"))
    attr = line.split('source="', 1)[1].split('">', 1)[0]
    assert '"' not in attr and "<" not in attr and "\n" not in attr


def test_indexer_writes_claude_code_source(tmp_path, db_env, monkeypatch):
    from tests.idx_helpers import count, rec, setup_env, text, write

    env = setup_env(db_env, tmp_path, monkeypatch)
    p = write(tmp_path / "s1.jsonl", [rec("u1", "user", text(1)), rec("a1", "assistant", text(2))])
    from myak import indexer

    assert indexer.index_session(env.conn, p, "proj") == 2
    assert count(env.conn) == 2
    assert env.conn.execute("SELECT DISTINCT source FROM segments").fetchall() == [
        ("claude-code",)
    ]
    env.conn.close()


# --- 絞り込みは候補を取る段階で掛かる (issue #20) ----------------------------------------------


def _insert(conn, session_id, content, *, source=None, uuid=None, project="-Users-x-proj",
            days_ago=0):
    """現行スキーマの DB に 1 件足して segment id を返す。"""
    from datetime import datetime, timedelta, timezone

    stamp = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    conn.execute(
        "INSERT OR IGNORE INTO sessions(session_id, project_path) VALUES (?, ?)",
        (session_id, project),
    )
    return conn.execute(
        "INSERT INTO segments(session_id, role, content, timestamp, uuid, agent_id, source)"
        " VALUES (?, 'user', ?, ?, ?, '', ?)",
        (session_id, content, stamp, uuid, source),
    ).lastrowid


@pytest.fixture
def crowded(mem):
    """新しい claude-code 30 件と、古い codex / antigravity が 1 件ずつ。どれも同じ語に一致する。"""
    from myak.config import get_connection
    from myak.indexer import init_db

    conn = get_connection()
    init_db(conn)
    for n in range(30):
        _insert(conn, f"cc-{n:02d}", f"quokka deployment runbook revision {n}",
                source="claude-code", uuid=f"cc{n}")
    codex = _insert(conn, "codex-1", "quokka deployment runbook kept by codex",
                    source="codex", uuid="cx1", days_ago=120, project="-Users-x-Tools-Codex")
    anti = _insert(conn, "anti-1", "quokka deployment runbook kept by antigravity",
                   source="antigravity", uuid="ag1", days_ago=120)
    conn.close()
    return {"codex": codex, "antigravity": anti}


@pytest.mark.parametrize("name", ["codex", "antigravity"])
def test_minority_source_is_not_crowded_out_by_claude_code(crowded, capsys, name):
    """全体の上位を取ってから絞ると、30 件の claude-code に枠を取られて 0 件になっていた。"""
    assert all(
        h["agent_source"] == "claude-code" for h in query.search("quokka deployment runbook", 25)
    )
    query.main(["quokka deployment runbook", "--no-hybrid", "--json", "--source", name])
    data = json.loads(capsys.readouterr().out)
    assert [d["id"] for d in data] == [crowded[name]]
    assert data[0]["source"] == name
    out = mcp_server.myak_search("quokka deployment runbook", source=name)
    assert f"kept by {name}" in out and "revision" not in out


def test_minority_project_is_not_crowded_out(crowded, capsys):
    query.main(["quokka deployment runbook", "--no-hybrid", "--json", "--project", "codex"])
    assert [d["id"] for d in json.loads(capsys.readouterr().out)] == [crowded["codex"]]
    out = mcp_server.myak_search("quokka deployment runbook", project=" tools-CODEX ")
    assert "kept by codex" in out and "revision" not in out


def test_source_filter_still_honours_limit(crowded, capsys):
    query.main(["quokka deployment runbook", "--no-hybrid", "--json", "--limit", "4",
                "--source", "claude-code", "--source", "codex"])
    data = json.loads(capsys.readouterr().out)
    assert len(data) == 4 and {d["source"] for d in data} <= {"claude-code", "codex"}


def test_source_and_project_filters_combine_with_and(crowded, capsys):
    args = ["quokka deployment runbook", "--no-hybrid", "--json", "--limit", "20"]
    query.main([*args, "--source", "codex", "--project", "tools"])
    assert [d["id"] for d in json.loads(capsys.readouterr().out)] == [crowded["codex"]]
    query.main([*args, "--source", "antigravity", "--project", "tools"])
    assert json.loads(capsys.readouterr().out) == []
    out = mcp_server.myak_search("quokka deployment runbook", source="codex", project="x-proj")
    assert out.startswith("No memories found")


LEGACY_ROWS = [  # (source, uuid) の組み合わせ。content はどれも同じ語に一致する
    (None, None), (None, "abc"), (None, "save:1"), (None, "SAVE:1"), (None, "sav"),
    (None, "xsave:1"), ("", None), ("", "save:2"), ("claude-code", "u1"),
    ("claude-code", "save:3"), ("codex", "u2"), ("codex", "save:4"), ("muse", None),
]


@pytest.fixture
def legacy(mem):
    from myak.config import get_connection
    from myak.indexer import init_db

    conn = get_connection()
    init_db(conn)
    rows = {}
    for n, (src, uuid) in enumerate(LEGACY_ROWS):
        rows[_insert(conn, f"s{n}", f"numbat ledger entry {n}", source=src, uuid=uuid)] = (
            src, uuid
        )
    yield conn, rows
    conn.close()


@pytest.mark.parametrize("wanted", ["claude-code", "codex", "muse", "nobody", ""])
def test_source_filter_matches_derive_legacy_source_exactly(legacy, wanted):
    """SQL 側の絞り込みが、読み出し側の推定 (derive_legacy_source) と同じ行を選ぶ。"""
    from myak import search

    conn, rows = legacy
    expected = {i for i, (src, uuid) in rows.items()
                if source.derive_legacy_source(src, uuid) == wanted}
    got = {i for i, _ in search.fts_candidates(conn, "numbat ledger", 100, sources=[wanted])}
    assert got == expected
    hits = query.search("numbat ledger", 100, sources=[wanted])
    assert {h["segment_id"] for h in hits} == expected
    # 検索後に絞る旧ヘルパーと同じ行になる
    old = query.filter_by_source(query.search("numbat ledger", 100), [wanted])
    assert {h["segment_id"] for h in old} == expected


def test_legacy_null_source_rows_are_found_as_claude_code(legacy, capsys):
    conn, rows = legacy
    query.main(["numbat ledger", "--no-hybrid", "--json", "--limit", "50",
                "--source", "Claude-Code"])
    data = json.loads(capsys.readouterr().out)
    assert {d["source"] for d in data} == {"claude-code"}
    legacy_ids = {i for i, (src, uuid) in rows.items() if src is None and uuid in (None, "abc")}
    assert legacy_ids and legacy_ids <= {d["id"] for d in data}
    saved = next(i for i, pair in rows.items() if pair == (None, "save:1"))
    assert saved not in {d["id"] for d in data}  # 書き込み元が分からない旧 save は誰にも属さない


def test_several_sources_are_ored_and_normalised(legacy):
    from myak import search

    conn, rows = legacy
    got = {i for i, _ in search.fts_candidates(
        conn, "numbat ledger", 100, sources=[" CODEX ", "muse", "codex"])}
    assert got == {i for i, (src, _) in rows.items() if src in ("codex", "muse")}


@pytest.fixture
def projects(mem):
    from myak.config import get_connection
    from myak.indexer import init_db

    conn = get_connection()
    init_db(conn)
    paths = ["-Users-x-Alpha", "-Users-x-beta_app", "-Users-x-betaXapp", "-Users-x-100%done",
             "-Users-x-ÉCOLE", None]
    rows = {
        _insert(conn, f"p{n}", f"bilby ticket number {n}", project=path, uuid=f"u{n}",
                source="claude-code"): path
        for n, path in enumerate(paths)
    }
    yield conn, rows
    conn.close()


@pytest.mark.parametrize(
    "needles,expected",
    [
        (["ALPHA"], {"-Users-x-Alpha"}),
        (["users-x"], {"-Users-x-Alpha", "-Users-x-beta_app", "-Users-x-betaXapp",
                       "-Users-x-100%done", "-Users-x-ÉCOLE"}),
        (["beta_app"], {"-Users-x-beta_app"}),      # _ は 1 文字ワイルドカードにならない
        (["100%"], {"-Users-x-100%done"}),          # % もそのままの文字
        (["%"], {"-Users-x-100%done"}),
        (["école"], {"-Users-x-ÉCOLE"}),            # ASCII 以外も大文字小文字を無視する
        (["alpha", "BETAx"], {"-Users-x-Alpha", "-Users-x-betaXapp"}),
        (["nomatch"], set()),
    ],
)
def test_project_filter_is_a_case_insensitive_literal_substring(projects, needles, expected):
    from myak import search

    conn, rows = projects
    got = {rows[i] for i, _ in search.fts_candidates(conn, "bilby ticket", 100, projects=needles)}
    assert got == expected
    hits = query.search("bilby ticket", 100, projects=needles)
    assert {h["project"] for h in hits} == expected
    # 検索後に絞る旧ヘルパーと同じ行になる
    old = query.filter_by_project(query.search("bilby ticket", 100), needles)
    assert {h["segment_id"] for h in old} == {h["segment_id"] for h in hits}


def test_empty_project_needle_matches_everything(projects):
    from myak import search

    conn, rows = projects
    assert len(search.fts_candidates(conn, "bilby ticket", 100, projects=[""])) == len(rows)
    assert len(search.fts_candidates(conn, "bilby ticket", 100, projects=[])) == len(rows)
    assert len(search.fts_candidates(conn, "bilby ticket", 100, sources=[])) == len(rows)


def test_filters_accept_a_single_string(legacy):
    from myak import search

    conn, rows = legacy
    one = search.fts_candidates(conn, "numbat ledger", 100, sources="codex")
    assert one and one == search.fts_candidates(conn, "numbat ledger", 100, sources=["codex"])
    assert search.fts_candidates(conn, "numbat ledger", 100, projects="X-PROJ") == (
        search.fts_candidates(conn, "numbat ledger", 100)
    )


def test_post_filter_helpers_are_kept_for_callers(crowded):
    """検索後に絞る旧ヘルパーは残してある (検索本体はもう使わない)。"""
    assert query.fetch_limit(5, False) == 5
    assert query.fetch_limit(5, True) == 25 and query.fetch_limit(100, True) == 200
    assert query.fetch_limit(300, True) == 300
    hits = query.search("quokka deployment runbook", 100)
    assert [h["segment_id"] for h in query.filter_by_source(hits, [" Codex "])] == [
        crowded["codex"]
    ]
    assert [h["segment_id"] for h in query.filter_by_project(hits, ["TOOLS"])] == [
        crowded["codex"]
    ]


def test_scoped_candidates_keep_rank_order_and_limit(crowded):
    from myak import search
    from myak.config import get_connection

    conn = get_connection()
    try:
        scoped = search.fts_candidates(
            conn, "quokka deployment runbook", 7, sources=["claude-code"]
        )
        assert len(scoped) == 7
        assert [r for _, r in scoped] == sorted(r for _, r in scoped)
        assert search.fts_candidates(conn, '"', 5, sources=["codex"]) == []  # 構文エラーは空
    finally:
        conn.close()


def test_mcp_search_project_filter_and_blank_project(mixed):
    out = mcp_server.myak_search("garage", project="ALPHA")
    assert "automobile repair" in out and "door opener" not in out and "muse agent" not in out
    everything = mcp_server.myak_search("garage", project="   ")
    assert "automobile repair" in everything and "door opener" in everything


def test_mcp_search_passes_filters_to_search(mem, monkeypatch):
    seen = []
    monkeypatch.setattr(mcp_server, "search", lambda q, **kw: seen.append(kw) or [])
    mcp_server.myak_search("garage")
    mcp_server.myak_search("garage", limit=3, source=" Codex ", project=" myak ")
    assert seen == [
        {"max_results": 5, "use_vec": True},
        {"max_results": 3, "use_vec": True, "sources": ["codex"], "projects": ["myak"]},
    ]


def test_query_main_passes_filters_to_search(mem, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(query, "search", lambda q, n, **kw: seen.append((n, kw)) or [])
    query.main(["garage", "--no-hybrid"])
    query.main(["garage", "--no-hybrid", "--limit", "3", "--source", "codex", "--source", "muse",
                "--project", "myak"])
    assert seen == [
        (5, {"use_vec": False}),
        (3, {"use_vec": False, "sources": ["codex", "muse"], "projects": ["myak"]}),
    ]


def test_plain_output_carries_segment_and_session_reference(mixed, capsys):
    query.main(["garage notes muse", "--no-hybrid", "--source", "muse"])
    out = capsys.readouterr().out
    hit = query.search("garage notes muse", 5, sources=["muse"])[0]
    assert f"| muse] #{hit['segment_id']} (session: desktop-)" in out
