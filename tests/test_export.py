"""export_obsidian.py の filename collision テスト。"""

import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from myak.export_obsidian import export
from myak.indexer import init_db


def _setup_db(db_path, sessions):
    """テスト用 DB を構築する。"""
    conn = sqlite3.connect(str(db_path))
    init_db(conn)

    for s in sessions:
        conn.execute(
            "INSERT INTO sessions "
            "(session_id, project_path, started_at, ended_at, segment_count, indexed_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                s["id"], s["project"],
                s["date"] + "T10:00:00Z", s["date"] + "T11:00:00Z",
                1, datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.execute(
            "INSERT INTO segments (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
            (s["id"], "user", s["content"], s["date"] + "T10:00:00Z"),
        )
    conn.commit()
    conn.close()


class TestFilenameCollision:
    def test_same_date_same_title_different_sessions(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "memory.db"
            vault_dir = Path(tmp_dir) / "vault"

            _setup_db(db_path, [
                {
                    "id": "aaaabbbb-1111-2222-3333-444455556666",
                    "project": "test-project",
                    "date": "2025-03-20",
                    "content": "同じタイトルの内容。テストのために十分な長さが必要です。",
                },
                {
                    "id": "ccccdddd-1111-2222-3333-444455556666",
                    "project": "test-project",
                    "date": "2025-03-20",
                    "content": "同じタイトルの内容。テストのために十分な長さが必要です。",
                },
            ])

            def fake_conn():
                return sqlite3.connect(str(db_path))

            with patch("myak.export_obsidian.DB_PATH", db_path), \
                 patch("myak.export_obsidian.get_connection", fake_conn):
                export(vault_dir)

            sessions_dir = vault_dir / "sessions"
            md_files = list(sessions_dir.rglob("*.md"))
            # _index.md + 2 session files
            session_files = [f for f in md_files if f.name != "_index.md"]
            assert len(session_files) == 2
            assert session_files[0].name != session_files[1].name


def test_export_uses_unknown_for_invalid_dates(db_env, tmp_path):
    db_env.memory_dir.mkdir()
    _setup_db(db_env.db_path, [
        {"id": f"sid-{n}", "project": "test-project", "date": date, "content": "a title"}
        for n, date in enumerate(("../../evil", "../escape", "2026-02-30"))
    ])
    vault = tmp_path / "vault"
    export(vault)
    notes = list((vault / "sessions/home").glob("unknown-*.md"))
    assert len(notes) == 3
    assert all("date: unknown\n" in note.read_text() for note in notes)
    assert not list(vault.glob("evil*.md"))


def test_export_rejects_paths_outside_sessions_before_mkdir_or_write(db_env, tmp_path):
    db_env.memory_dir.mkdir()
    vault = tmp_path / "vault"
    sessions = vault / "sessions"
    sessions.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (sessions / "linked").symlink_to(outside, target_is_directory=True)
    (sessions / "home").mkdir()
    (sessions / "home/2026-12-30-a title-file.md").symlink_to(outside / "file.md")
    (sessions / "_index.md").symlink_to(outside / "index.md")
    _setup_db(db_env.db_path, [
        {"id": sid, "project": project, "date": "2026-12-30", "content": "a title"}
        for sid, project in (
            ("dir", "a-b-linked"), ("file", "test-project"), ("escape", "a-b-../../outside/new"),
        )
    ])
    export(vault)
    assert not list(outside.iterdir())
    assert not (vault / "outside").exists()
