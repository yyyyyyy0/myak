"""ハイブリッド検索: FTS5 + ベクトルを RRF で融合する。

時間減衰と subagent 重みは、融合前に各候補リストの並び (bm25 / コサイン類似度) に掛ける。
RRF の融合スコアは順位由来で幅が狭い (k=60 なら 1 位と 15 位で約 1.2 倍) ため、融合後に
減衰 (半年で約 1/64) を掛けると並びがほぼ新しさだけで決まってしまう。
"""

import functools
import logging
import sqlite3
import sys

from myak import config, vec
from myak import query as _query
from myak.config import MAX_SNIPPET_CHARS, SUBAGENT_WEIGHT, get_connection
from myak.db import CURRENT_VERSION, schema_version
from myak.source import SOURCE_CLAUDE_CODE, derive_legacy_source

logger = logging.getLogger("myak.search")

RRF_K = 60


# 絞り込んだベクトル検索で、絞る前に取る近傍の数 (k の倍率・下限・上限)。
# 上限は sqlite-vec が KNN の k に許す最大値で、超えると検索自体がエラーになる。
VEC_SCOPE_OVERFETCH = 5
VEC_SCOPE_MIN = 200
VEC_SCOPE_MAX = 4096

# 書き込み元が claude-code の行。source が空の旧データは uuid から推定する
# (myak.source.derive_legacy_source と同じ規則: `save:` で始まる uuid 以外は claude-code)。
_CLAUDE_CODE_SQL = (
    "(s.source = ? OR (COALESCE(s.source, '') = ''"
    " AND (s.uuid IS NULL OR substr(s.uuid, 1, 5) <> 'save:')))"
)


def _py_lower(value):
    return value.lower() if isinstance(value, str) else ""


def _names(values):
    """絞り込みの値を重複のないリストにする。文字列 1 つで渡されても 1 件として扱う。"""
    if values is None:
        return []
    return list(dict.fromkeys([values] if isinstance(values, str) else values))


def _scope(conn, sources, projects):
    """sources / projects の絞り込みを (SQL 条件, パラメータ) で返す。絞らないなら None。

    条件は `segments s JOIN sessions se` に対して書く。sources は書き込み元の完全一致、
    projects は project_path の大文字小文字を無視した部分一致で、それぞれ OR で束ねる。
    """
    clauses, params = [], []
    wanted = [name.strip().lower() for name in _names(sources)]
    if wanted:
        parts = []
        for name in filter(None, dict.fromkeys(wanted)):
            parts.append(_CLAUDE_CODE_SQL if name == SOURCE_CLAUDE_CODE else "s.source = ?")
            params.append(name)
        # 空の名前はどの行にも一致しない (source が空の行は旧データとして推定に回るため)
        clauses.append("(" + " OR ".join(parts or ["0"]) + ")")
    needles = [needle.lower() for needle in _names(projects)]
    if needles and "" not in needles:  # 空文字はすべての project に一致する
        # SQLite の LOWER は ASCII しか畳まないので Python の lower に合わせる
        conn.create_function("myak_lower", 1, _py_lower, deterministic=True)
        parts = ["instr(myak_lower(se.project_path), ?) > 0"] * len(needles)
        clauses.append("(" + " OR ".join(parts) + ")")
        params.extend(needles)
    if not clauses:
        return None
    return " AND ".join(clauses), params


def fts_candidates(conn, query, k, *, sources=None, projects=None):
    """FTS5 候補を [(segment_id, rank)] (rank 昇順=良い順) で返す。構文エラーは空。

    sources / projects を渡すと、LIMIT の前にその書き込み元 / project に絞る
    (全体の上位 k 件を取ってから絞ると、件数の少ない書き込み元が枠から漏れるため)。
    """
    match = _query.tokenize_query(query)
    try:
        scope = _scope(conn, sources, projects)
        if scope is None:
            sql = (
                "SELECT rowid, rank FROM segments_fts WHERE segments_fts MATCH ? "
                "ORDER BY rank LIMIT ?"
            )
            params = (match, k)
        else:
            sql = (
                "SELECT segments_fts.rowid, segments_fts.rank FROM segments_fts "
                "JOIN segments s ON s.id = segments_fts.rowid "
                "JOIN sessions se ON se.session_id = s.session_id "
                f"WHERE segments_fts MATCH ? AND {scope[0]} "
                "ORDER BY segments_fts.rank LIMIT ?"
            )
            params = (match, *scope[1], k)
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []
    return [(r[0], r[1]) for r in rows]


def _in_scope(conn, ids, scope):
    """ids のうち scope (_scope の戻り値) に合う segment id の集合。"""
    kept = set()
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        marks = ",".join("?" * len(part))
        rows = conn.execute(
            "SELECT s.id FROM segments s JOIN sessions se ON se.session_id = s.session_id "
            f"WHERE s.id IN ({marks}) AND {scope[0]}",
            [*part, *scope[1]],
        ).fetchall()
        kept.update(r[0] for r in rows)
    return kept


def rrf_fuse(fts_ids, vec_ids, k=RRF_K):
    """Reciprocal Rank Fusion。{segment_id: score} (id で重複排除)。"""
    scores = {}
    for ids in (fts_ids, vec_ids):
        seen = set()
        for rank, sid in enumerate(ids, start=1):
            if sid in seen:
                continue
            seen.add(sid)
            scores[sid] = scores.get(sid, 0.0) + 1.0 / (k + rank)
    return scores


def _fetch_rows(conn, ids):
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT s.id, s.role, s.content, s.timestamp, s.session_id, se.project_path, "
        "s.agent_type, s.source, s.uuid FROM segments s "
        "JOIN sessions se ON se.session_id = s.session_id "
        f"WHERE s.id IN ({marks})",
        list(ids),
    ).fetchall()
    return {r[0]: r[1:] for r in rows}


def _prior(row):
    """並び順用の事前重み (時間減衰 x subagent 重み)。関連度の閾値判定には使わない。"""
    timestamp, agent_type = row[2], row[5]
    weight = _query.time_decay_score(timestamp, 1.0)
    if agent_type is not None:
        weight *= SUBAGENT_WEIGHT
    return weight


def _ranked(scores):
    """スコア降順の id リスト (同点は元の候補順)。"""
    return sorted(scores, key=scores.get, reverse=True)


def _result(row, score, source="fts", bm25=None, segment_id=None, query=""):
    """検索結果 dict。

    `score` は並び順用 (事前重み込み)。`bm25` は減衰前の FTS 関連度で閾値判定用
    (ベクトルのみのヒットは None)。`segment_id` は前後文脈を引くための参照 ID
    (`myak context` / MCP `myak_context`、評価ハーネス)。`content` は抜粋で、長い本文は
    `query` の一致箇所が入るように切り出す (query.excerpt)。
    """
    role, content, timestamp, session_id, project, agent_type, written_by, uuid = row
    return {
        "role": role,
        "content": _query.excerpt(content, query, MAX_SNIPPET_CHARS),
        "timestamp": timestamp[:10] if timestamp else "",
        "session_id": session_id[:8],
        # 機械可読出力 (--json) 用の切り詰めない値
        "full_session_id": session_id,
        "full_timestamp": timestamp or "",
        "project": project or "",
        "score": score,
        "agent_type": agent_type,
        # 書き込んだエージェント (保存値、無ければ uuid から推定。不明は None)。
        # "source" は検索経路 (fts/vec/both) の既存キーなので別名にしている。
        "agent_source": derive_legacy_source(written_by, uuid),
        "source": source,
        "bm25": bm25,
        "segment_id": segment_id,
    }


@functools.lru_cache(maxsize=2)
def _cached_fastembed(model_id):
    """プロセス内で 1 つだけ保持 (MCP サーバーが毎回モデルをロードしないように)。"""
    return vec.FastEmbedEmbedder(
        model_id=model_id, cache_dir=config.MODELS_DIR, local_files_only=True
    )


def _default_embedder():
    probe = vec.default_embedder()  # 無効化/モデル未取得の判定 (軽量・ロードしない)
    if isinstance(probe, vec.FastEmbedEmbedder):
        return _cached_fastembed(probe.model_id)
    return probe


def _vector_hits(conn, query, k, embedder, sources=None, projects=None):
    """ベクトル候補 [(id, 距離)] (VEC_MAX_DISTANCE 以内)。使えない/失敗時は None (FTS に縮退)。

    sources / projects を渡すと、近傍を多めに取ってから絞り、上位 k 件を返す
    (ベクトル索引は書き込み元や project を持たないため)。
    """
    try:
        embedder = embedder or _default_embedder()
        scope = _scope(conn, sources, projects)
        fetch = k
        if scope is not None:
            wider = min(max(k * VEC_SCOPE_OVERFETCH, VEC_SCOPE_MIN), VEC_SCOPE_MAX)
            fetch = max(k, wider)
        hits = vec.vector_candidates(conn, embedder, query, fetch)
        hits = [(sid, dist) for sid, dist in hits if dist <= config.VEC_MAX_DISTANCE]
        if scope is not None:
            kept = _in_scope(conn, [sid for sid, _ in hits], scope)
            hits = [(sid, dist) for sid, dist in hits if sid in kept][:k]
        return hits
    except vec.VecUnavailable as e:
        logger.info("vector search skipped: %s", e)
    except Exception as e:  # noqa: BLE001 - ベクトル側の不具合で検索全体を落とさない
        logger.warning("vector search failed: %s", e)
    return None


def hybrid_search(query, max_results, *, use_vec=True, embedder=None, sources=None,
                  projects=None):
    """FTS (+ ベクトル) で検索し、時間減衰と subagent 重みを加味して並べる。

    sources (書き込み元の名前) / projects (project パスの一部) を渡すと、候補を取る段階で
    絞り込む。どちらも繰り返し可で、同じ種類の中は OR、sources と projects の間は AND。
    """
    if not config.DB_PATH.exists():
        return []
    conn = get_connection()
    try:
        if schema_version(conn) < CURRENT_VERSION:
            print("myak: schema outdated, run `myak migrate`", file=sys.stderr)
            return []
        k = max_results * 3
        fts = fts_candidates(conn, query, k, sources=sources, projects=projects)
        vec_hits = (
            _vector_hits(conn, query, k, embedder, sources, projects) if use_vec else None
        )
        ids = {sid for sid, _ in fts} | {sid for sid, _ in vec_hits or ()}
        rows = _fetch_rows(conn, list(ids))
    except sqlite3.OperationalError:  # スキーマ不整合など
        return []
    finally:
        conn.close()
    bm25 = {sid: abs(rank) for sid, rank in fts if sid in rows}
    fts_scores = {sid: rel * _prior(rows[sid]) for sid, rel in bm25.items()}
    if vec_hits is None:
        scores = fts_scores
        found_by = dict.fromkeys(scores, "fts")
    else:
        # コサイン類似度 (VEC_MAX_DISTANCE < 1 なら正) に事前重みを掛けて並べ、順位で融合する
        vec_scores = {
            sid: max(0.0, 1.0 - dist) * _prior(rows[sid]) for sid, dist in vec_hits if sid in rows
        }
        fused = rrf_fuse(_ranked(fts_scores), _ranked(vec_scores))
        scores = {sid: s * (RRF_K + 1) for sid, s in fused.items()}
        found_by = {
            sid: "both" if sid in fts_scores and sid in vec_scores
            else "fts" if sid in fts_scores else "vec"
            for sid in scores
        }
    results = [
        _result(rows[sid], score, found_by[sid], bm25.get(sid), segment_id=sid, query=query)
        for sid, score in scores.items()
    ]
    results.sort(key=lambda r: r["score"], reverse=True)
    return results[:max_results]
