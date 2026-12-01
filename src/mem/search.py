"""Pasaj duzeyinde FTS5 BM25 + [[WikiLink]] graf yakinligi + opsiyonel reranker kancasi."""

from __future__ import annotations

import json
import re
from typing import Protocol, runtime_checkable

from .turkish import expand_synonyms, fold_tr, query_fts_expression, tokenize

PROJECT_BOOST = 1.25
KIND_BOOST = 1.15
GRAPH_BONUS = 0.10
GRAPH_TOP_N = 3
CANDIDATE_LIMIT = 300
RERANK_POOL_MIN = 24
RECOVERY_POOL = 24
RECOVERY_SCORE = 0.05


@runtime_checkable
class SemanticReranker(Protocol):
    """Anlamsal yeniden sıralama kancası (isteğe bağlı yan adaptör veya özel yerel yeniden sıralayıcı); varsayılan NoOp."""

    def rerank(self, query: str, results: list[dict]) -> list[dict]: ...


class NoOpReranker:
    def rerank(self, query: str, results: list[dict]) -> list[dict]:
        return results


def _is_active(reranker) -> bool:
    return reranker is not None and not isinstance(reranker, NoOpReranker)


def _excerpt(body: str, query: str, width: int = 320,
             synonym_groups: list[list[str]] | None = None) -> str:
    flat = re.sub(r"\s+", " ", body).strip()
    if len(flat) <= width:
        return flat
    low = flat.lower()
    pos = -1
    q_toks = tokenize(query)
    for tok in q_toks:
        i = low.find(tok.lower())
        if i != -1 and (pos == -1 or i < pos):
            pos = i
    if pos == -1:
        folded = fold_tr(flat)
        extra_toks = [t for ex in expand_synonyms(query, synonym_groups) for t in tokenize(ex)]
        for tok in q_toks + extra_toks:
            i = folded.find(fold_tr(tok))
            if i != -1 and (pos == -1 or i < pos):
                pos = i
    start = max(0, (pos if pos != -1 else 0) - width // 4)
    snippet = flat[start : start + width]
    return ("…" if start > 0 else "") + snippet + ("…" if start + width < len(flat) else "")


def _doc_has_all_tags(frontmatter_json: str | None, wanted: set[str]) -> bool:
    if not wanted:
        return True
    if not frontmatter_json:
        return False
    try:
        fm = json.loads(frontmatter_json)
    except ValueError:
        return False
    raw = fm.get("tags")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return False
    doc_tags = {t.strip().lower() for t in raw if isinstance(t, str) and t.strip()}
    return wanted.issubset(doc_tags)


def searchable_doc_where(
    project: str | None = None,
    include_superseded: bool = False,
    include_archived: bool = False,
    include_untrusted: bool = False,
    kinds: list[str] | None = None,
) -> tuple[list[str], list]:
    """Belge duzeyinde (documents d) ortak gorunurluk ve kapsam kosullari."""
    where: list[str] = []
    params: list = []
    if not include_untrusted:
        where.append("d.trust = 'trusted'")
    if not include_superseded:
        where.append("d.status != 'superseded'")
        where.append("d.doc_id NOT IN (SELECT older_doc_id FROM supersedes)")
    if not include_archived:
        where.append("d.status != 'archived'")
        where.append("d.doc_id NOT LIKE 'archive/%'")
    if project:
        if include_archived:
            where.append(
                "((d.doc_id NOT LIKE 'archive/%' AND (d.project = ? OR (d.project IS NULL AND d.kind != 'receipt'))) "
                "OR (d.doc_id LIKE 'archive/%' AND EXISTS "
                "(SELECT 1 FROM passages p2 WHERE p2.doc_id = d.doc_id AND p2.project = ?)))"
            )
            params.extend([project, project])
        else:
            where.append("(d.project = ? OR (d.project IS NULL AND d.kind != 'receipt'))")
            params.append(project)
    if kinds:
        where.append("d.kind IN (%s)" % ",".join("?" for _ in kinds))
        params.extend(kinds)
    return where, params


def search_vault(
    conn,
    query: str = "",
    project: str | None = None,
    limit: int = 8,
    include_superseded: bool = False,
    include_archived: bool = False,
    include_untrusted: bool = False,
    kinds: list[str] | None = None,
    reranker: SemanticReranker | None = None,
    synonym_groups: list[list[str]] | None = None,
    tags: list[str] | None = None,
) -> list[dict]:
    wanted_tags = {t.strip().lower() for t in (tags or []) if isinstance(t, str) and t.strip()}
    scope_where: list[str] = []
    scope_params: list = []
    if not include_untrusted:
        scope_where.append("d.trust = 'trusted'")
    if not include_superseded:
        scope_where.append("d.status != 'superseded'")
        scope_where.append("d.doc_id NOT IN (SELECT older_doc_id FROM supersedes)")
    if not include_archived:
        scope_where.append("d.status != 'archived'")
        scope_where.append("d.doc_id NOT LIKE 'archive/%'")
    if project:
        if include_archived:
            # Arsiv tum projelerin kartlarini tasir: proje kapsaminda yalniz o projenin isaretli
            # bolumlerinden (pasaj duzeyinde proje) sonuc gelir; projesiz/genel arsiv bolumleri gelmez.
            scope_where.append(
                "((d.doc_id NOT LIKE 'archive/%' AND (d.project = ? OR (d.project IS NULL AND d.kind != 'receipt'))) "
                "OR (d.doc_id LIKE 'archive/%' AND p.project = ?))"
            )
            scope_params.extend([project, project])
        else:
            scope_where.append("(d.project = ? OR (d.project IS NULL AND d.kind != 'receipt'))")
            scope_params.append(project)
    if kinds:
        scope_where.append("d.kind IN (%s)" % ",".join("?" for _ in kinds))
        scope_params.extend(kinds)

    cap = max(1, int(limit))
    # Etiket suzgeci varsa once kapsam icindeki uyumlu doc_id kumesini cikar:
    # boylece (a) yalniz etiket aramasi cok projeli arsivde dogru proje pasajini acar,
    # (b) query+tags aramasinda 300+ etiketsiz eslesme etiketli belgeyi CANDIDATE_LIMIT disina itemez.
    allowed_doc_ids: list[str] | None = None
    if wanted_tags:
        doc_where, doc_params = searchable_doc_where(
            project=project,
            include_superseded=include_superseded,
            include_archived=include_archived,
            include_untrusted=include_untrusted,
            kinds=kinds,
        )
        doc_sql = (
            "SELECT d.doc_id, d.title, d.kind, d.project, d.status, d.trust, d.updated_at, "
            "d.sha256, d.frontmatter_json FROM documents d "
            "WHERE " + (" AND ".join(doc_where) or "1=1") + " "
            "ORDER BY (d.kind = 'receipt'), COALESCE(d.updated_at, d.created_at, '') DESC, d.doc_id ASC"
        )
        matched_docs = [
            r for r in conn.execute(doc_sql, doc_params).fetchall()
            if _doc_has_all_tags(r["frontmatter_json"], wanted_tags)
        ]
        if not matched_docs:
            return []
        allowed_doc_ids = [r["doc_id"] for r in matched_docs]

        if not (query and query.strip()):
            out: list[dict] = []
            for r in matched_docs[:cap]:
                doc_id = r["doc_id"]
                if project and include_archived and doc_id.startswith("archive/"):
                    p = conn.execute(
                        "SELECT heading_path, body, project FROM passages "
                        "WHERE doc_id = ? AND project = ? ORDER BY ord ASC LIMIT 1",
                        (doc_id, project),
                    ).fetchone()
                else:
                    p = conn.execute(
                        "SELECT heading_path, body, project FROM passages "
                        "WHERE doc_id = ? ORDER BY ord ASC LIMIT 1",
                        (doc_id,),
                    ).fetchone()
                out.append({
                    "doc_id": doc_id,
                    "title": r["title"],
                    "kind": r["kind"],
                    "project": (p["project"] if p and p["project"] is not None else r["project"]),
                    "status": r["status"],
                    "trust": r["trust"],
                    "heading_path": p["heading_path"] if p else r["title"],
                    "snippet": _excerpt(p["body"] if p else "", ""),
                    "score": 1.0,
                    "updated_at": r["updated_at"] or "",
                    "sha256": r["sha256"] or "",
                })
            return out
    elif not (query and query.strip()):
        return []

    expr = query_fts_expression(query, synonym_groups=synonym_groups)
    if not expr:
        return []
    where = ["passages_fts MATCH ?"] + scope_where
    params: list = [expr] + scope_params
    allowed_set = set(allowed_doc_ids) if allowed_doc_ids is not None else None
    if allowed_doc_ids is not None and len(allowed_doc_ids) <= 500:
        where.append("d.doc_id IN (%s)" % ",".join("?" for _ in allowed_doc_ids))
        params.extend(allowed_doc_ids)
        limit_clause = " ORDER BY rank LIMIT ?"
        params.append(CANDIDATE_LIMIT)
    elif allowed_doc_ids is not None:
        limit_clause = " ORDER BY rank"
    else:
        limit_clause = " ORDER BY rank LIMIT ?"
        params.append(CANDIDATE_LIMIT)
    sql = (
        "SELECT p.doc_id, p.heading_path, p.body, bm25(passages_fts, 8.0, 4.0, 2.0, 1.5) AS rank, "
        "d.title, d.kind, COALESCE(p.project, d.project) AS project, d.status, d.trust, "
        "d.updated_at, d.sha256, d.frontmatter_json "
        "FROM passages_fts JOIN passages p ON p.passage_id = passages_fts.rowid "
        "JOIN documents d ON d.doc_id = p.doc_id "
        "WHERE " + " AND ".join(where) + limit_clause
    )
    rows = conn.execute(sql, params).fetchall()

    best: dict[str, dict] = {}
    for r in rows:
        if r["doc_id"] in best:
            continue
        if allowed_set is not None and r["doc_id"] not in allowed_set:
            continue
        score = -float(r["rank"])
        if project and r["project"] == project:
            score *= PROJECT_BOOST
        if r["kind"] in ("decision", "rule"):
            score *= KIND_BOOST
        elif r["kind"] == "receipt":
            score *= 0.65
        best[r["doc_id"]] = {
            "doc_id": r["doc_id"],
            "title": r["title"],
            "kind": r["kind"],
            "project": r["project"],
            "status": r["status"],
            "trust": r["trust"],
            "heading_path": r["heading_path"],
            "snippet": _excerpt(r["body"], query, synonym_groups=synonym_groups),
            "score": score,
            "updated_at": r["updated_at"] or "",
            "sha256": r["sha256"] or "",
        }
    results = sorted(best.values(), key=lambda x: x["updated_at"], reverse=True)
    results.sort(key=lambda x: -x["score"])

    # 1-hop WikiLink graf yakinligi: en iyi sonuclara dogrudan bagli komsulara baglam bonusu
    if results:
        top = results[:GRAPH_TOP_N]
        top_score = top[0]["score"]
        near: dict[str, set[str]] = {}
        for t in top:
            for row in conn.execute(
                "SELECT dst_doc_id AS n FROM links WHERE src_doc_id=? "
                "UNION SELECT src_doc_id FROM links WHERE dst_doc_id=?",
                (t["doc_id"], t["doc_id"]),
            ):
                near.setdefault(row[0], set()).add(t["doc_id"])
        for r in results:
            anchors = near.get(r["doc_id"], set()) - {r["doc_id"]}
            if anchors:
                r["score"] += GRAPH_BONUS * top_score
                r["graph_boost"] = True
        results.sort(key=lambda x: x["updated_at"], reverse=True)
        results.sort(key=lambda x: -x["score"])

    if not _is_active(reranker):
        results = results[:cap]
        results = (reranker or NoOpReranker()).rerank(query, results)
        for r in results:
            r["score"] = round(r["score"], 8)
        return results

    # Aktif anlamsal reranker: kesim reranker'dan SONRA yapilir; sifir/az kelime ortusmesinde
    # ayni kapsamdaki en guncel belgeler "lexical_hit": False aday olarak havuza eklenir.
    if len(results) < cap:
        results.extend(_recovery_candidates(conn, scope_where, scope_params, best, query, wanted_tags))
    pool = results[: min(len(results), max(cap * 3, RERANK_POOL_MIN))]
    results = list(reranker.rerank(query, pool))[:cap]
    for r in results:
        r.pop("lexical_hit", None)
        r["score"] = round(r["score"], 8)
    return results


def _recovery_candidates(conn, scope_where: list[str], scope_params: list, best: dict[str, dict],
                         query: str, wanted_tags: set[str] | None = None) -> list[dict]:
    """FTS'te eslesmeyen ama kapsam filtrelerinden gecen en guncel belgeleri (ilk pasajla) dondurur."""
    sql = (
        "SELECT d.doc_id, d.title, d.kind, d.project, d.status, d.trust, d.updated_at, d.sha256, "
        "d.frontmatter_json, p.heading_path, p.body FROM documents d "
        "JOIN passages p ON p.doc_id = d.doc_id "
        "AND p.ord = (SELECT MIN(p2.ord) FROM passages p2 WHERE p2.doc_id = d.doc_id) "
        "WHERE " + (" AND ".join(scope_where) or "1=1") + " "
        "ORDER BY (d.kind = 'receipt'), d.updated_at DESC, d.doc_id LIMIT ?"
    )
    rows = conn.execute(sql, [*scope_params, RECOVERY_POOL + len(best)]).fetchall()
    out: list[dict] = []
    for r in rows:
        if r["doc_id"] in best:
            continue
        if wanted_tags and not _doc_has_all_tags(r["frontmatter_json"], wanted_tags):
            continue
        out.append({
            "doc_id": r["doc_id"],
            "title": r["title"],
            "kind": r["kind"],
            "project": r["project"],
            "status": r["status"],
            "trust": r["trust"],
            "heading_path": r["heading_path"],
            "snippet": _excerpt(r["body"], query),
            "score": RECOVERY_SCORE,
            "updated_at": r["updated_at"] or "",
            "sha256": r["sha256"] or "",
            "lexical_hit": False,
        })
        if len(out) >= RECOVERY_POOL:
            break
    return out
