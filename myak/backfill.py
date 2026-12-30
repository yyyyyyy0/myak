"""既存セッションの一括バックフィル。"""

import argparse
import sys
import time

from myak import config, transcript_antigravity, transcript_codex
from myak.config import ensure_memory_dir, get_connection
from myak.db import DatabaseLocked, require_current
from myak.indexer import SUPPORTED_FORMATS, codex_project_slug, index_transcript_tree, init_db
from myak.source import SOURCE_ANTIGRAVITY, SOURCE_CLAUDE_CODE, SOURCE_CODEX


def _embed_after_index(conn):
    """vec が使えれば未埋め込み segment を埋め込む。失敗は警告のみ。"""
    from myak import vec

    if config.vec_disabled():
        return
    try:
        n = vec.embed_pending(conn, vec.default_embedder())
        print(f"Embedded {n} segments")
    except vec.VecUnavailable as e:
        print(f"Vector embedding skipped: {e}")  # モデル取得は `myak embed` で
    except Exception as e:  # noqa: BLE001
        print(f"warning: embedding failed: {e}", file=sys.stderr)


def _claude_transcripts(project_filter):
    root = config.PROJECTS_DIR
    if not root.is_dir():
        return
    for project in sorted(root.iterdir()):
        if not project.is_dir() or (project_filter and project_filter not in project.name):
            continue
        files = sorted(project.glob("*.jsonl"))
        if files:
            print(f"\n[{project.name}] {len(files)} files")
            for path in files:
                yield path, project.name


def _jsonl_files(root):
    """ディレクトリのリンクもファイルのリンクも辿らない。"""
    if root.is_symlink() or not root.is_dir():
        return
    for directory, dirs, files in root.walk(follow_symlinks=False):
        dirs.sort()
        for name in sorted(files):
            if name.endswith(".jsonl"):
                path = directory / name
                if not path.is_symlink() and path.is_file():
                    yield path


def _antigravity_transcripts(conn, project_filter):
    seen = set()
    for root in config.antigravity_transcript_roots():
        for path in _jsonl_files(root):
            if not path.match("brain/*/.system_generated/logs/transcript*.jsonl"):
                continue
            path = transcript_antigravity.resolve_transcript_path(path)
            if path in seen:
                continue
            seen.add(path)
            sid = transcript_antigravity.infer_session_id(path)
            # hook 経由で索引済みなら、そこで記録したプロジェクト名も検索に使う。
            row = conn.execute(
                "SELECT project_path FROM sessions WHERE session_id = ?", (sid,)
            ).fetchone()
            slug = (row and row[0]) or SOURCE_ANTIGRAVITY
            if not project_filter or project_filter in sid or project_filter in slug:
                yield path, slug


def _codex_transcripts(project_filter):
    forks = []
    for path in _jsonl_files(config.CODEX_SESSIONS_DIR):
        try:
            meta = transcript_codex.read_session_meta(path)
        except OSError:
            continue
        if project_filter:
            cwd = meta.get("cwd") or ""
            slug = codex_project_slug(cwd)
            if project_filter not in slug and project_filter not in cwd:
                continue
        # 境界情報のない旧 fork は、索引済みの親のメッセージ ID と照合する。
        if meta.get("forked_from_id"):
            forks.append(path)
        else:
            yield path, None
    for path in forks:
        yield path, None


def backfill(project_filter=None, rebuild_fts=False, source="all"):
    """全 transcript (サブエージェント含む) をインデックスする。終了コードを返す。"""
    ensure_memory_dir()
    conn = get_connection()
    try:
        init_db(conn)
        if not require_current(conn):
            print(
                "Database schema is not current; run `myak migrate` before backfill.",
                file=sys.stderr,
            )
            return 1

        total_sessions = 0
        total_segments = 0
        skipped = 0
        locked = []
        start = time.time()

        sources = {
            SOURCE_CLAUDE_CODE: _claude_transcripts(project_filter),
            SOURCE_ANTIGRAVITY: _antigravity_transcripts(conn, project_filter),
            SOURCE_CODEX: _codex_transcripts(project_filter),
        }
        for fmt in SUPPORTED_FORMATS if source == "all" else (source,):
            indexed = created = unchanged = 0
            for jsonl_path, project_slug in sources[fmt]:
                try:
                    count = index_transcript_tree(
                        conn, jsonl_path, project_slug, final=True, fmt=fmt
                    )
                except DatabaseLocked:
                    locked.append(str(jsonl_path))
                    print(f"  ! {jsonl_path.name}: database locked", file=sys.stderr)
                    continue
                if count > 0:
                    indexed += 1
                    created += count
                    print(f"  + {jsonl_path.name}: {count} segments")
                else:
                    unchanged += 1
            print(f"[{fmt}] {indexed} indexed, {created} segments, {unchanged} skipped")
            total_sessions += indexed
            total_segments += created
            skipped += unchanged

        if rebuild_fts:
            conn.execute("INSERT INTO segments_fts(segments_fts) VALUES('rebuild')")
            print("FTS index rebuilt")

        _embed_after_index(conn)

        elapsed = time.time() - start
        print("\n--- Backfill complete ---")
        print(f"Sessions indexed: {total_sessions}")
        print(f"Segments created: {total_segments}")
        print(f"Skipped (already indexed or empty): {skipped}")
        print(f"Time: {elapsed:.1f}s")
        if locked:
            print(f"Locked (not indexed, re-run later): {len(locked)}", file=sys.stderr)
            for path in locked:
                print(f"  {path}", file=sys.stderr)
            return 3
        return 0
    finally:
        conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Backfill all session transcripts")
    parser.add_argument(
        "project", nargs="?",
        help="Match part of a project slug, Antigravity session ID or Codex working directory",
    )
    parser.add_argument("--project", dest="project_opt", help="Same as the positional filter")
    parser.add_argument(
        "--rebuild-fts", action="store_true", help="Rebuild the FTS index after indexing"
    )
    parser.add_argument(
        "--source", choices=("all", *SUPPORTED_FORMATS), default="all",
        help="Transcript source to index (default: all)",
    )
    args = parser.parse_args(argv)

    project = args.project_opt or args.project
    sys.exit(backfill(project_filter=project, rebuild_fts=args.rebuild_fts, source=args.source))


if __name__ == "__main__":
    main()
