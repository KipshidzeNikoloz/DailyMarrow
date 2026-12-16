"""Rebuildable SQLite FTS5 index for per-user article and podcast search."""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import threading
from pathlib import Path

import storage

_LOCK = threading.RLock()
_SID_RE = re.compile(r"^[0-9a-f]{8,128}$")
_TERM_RE = re.compile(r"\w+", re.UNICODE)


def db_path() -> Path:
    return storage.news_dir() / "search.db"


def _secure_db_files(path: Path | None = None) -> None:
    target = db_path() if path is None else path
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(str(target) + suffix, 0o600)
        except OSError:
            pass


def _connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    _secure_db_files(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    table_cols = [
        str(row["name"]) for row in conn.execute("PRAGMA table_info(articles)").fetchall()
    ]
    if table_cols and "kind" not in table_cols:
        # The search index is rebuildable derived data; recreate old schemas on upgrade.
        conn.execute("DROP TABLE IF EXISTS articles_fts")
        conn.execute("DROP TABLE IF EXISTS articles")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS articles (
            sid TEXT PRIMARY KEY,
            kind TEXT NOT NULL DEFAULT 'article',
            url TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            body_text TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '',
            mtime_ns INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
            sid UNINDEXED, title, body_text, summary, tokenize='unicode61'
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_articles (
            uid TEXT NOT NULL,
            sid TEXT NOT NULL,
            origin TEXT NOT NULL,
            PRIMARY KEY (uid, sid, origin)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_articles_uid ON user_articles(uid)"
    )
    conn.commit()
    _secure_db_files(path)
    return conn


def _clean_sid(raw) -> str:
    sid = str(raw or "").strip().lower()
    return sid if _SID_RE.fullmatch(sid) else ""


def _podcast_fields(sidecar: dict, meta: dict | None = None) -> dict:
    meta = meta if isinstance(meta, dict) else {}
    abs_info = sidecar.get("abs")
    abs_info = abs_info if isinstance(abs_info, dict) else {}
    trans = sidecar.get("transcription")
    trans = trans if isinstance(trans, dict) else {}
    digest = sidecar.get("digest")
    digest = digest if isinstance(digest, dict) else {}
    title = str(
        sidecar.get("title") or abs_info.get("episode_title")
        or meta.get("title") or ""
    )
    url = str(sidecar.get("canonical_url") or meta.get("url") or "")
    source = str(
        sidecar.get("source") or abs_info.get("show_title")
        or meta.get("source") or ""
    )
    status = str(trans.get("status") or sidecar.get("status") or meta.get("status") or "")
    segments = trans.get("segments")
    segment_text = " ".join(
        str(seg.get("text") or "")
        for seg in (segments if isinstance(segments, list) else [])
        if isinstance(seg, dict)
    )
    full_text = str(trans.get("full_text") or "").strip() or segment_text
    summary_parts = []
    if digest.get("executive_summary"):
        summary_parts.append(str(digest.get("executive_summary")))
    for key in ("takeaways",):
        values = digest.get(key)
        if isinstance(values, list):
            summary_parts.extend(str(v) for v in values if v)
    highlights = digest.get("highlights")
    if isinstance(highlights, list):
        for hl in highlights:
            if not isinstance(hl, dict):
                continue
            for key in ("title", "summary", "quote"):
                if hl.get(key):
                    summary_parts.append(str(hl.get(key)))
    if abs_info.get("description"):
        summary_parts.append(str(abs_info.get("description")))
    return {
        "title": title,
        "url": url,
        "source": source,
        "status": status,
        "body_text": full_text,
        "summary": " ".join(summary_parts),
        "kind": "podcast",
    }


def _upsert_sidecar(
    conn: sqlite3.Connection, sid: str, meta: dict | None = None
) -> None:
    path = storage.article_sidecar_path(sid)
    try:
        mtime_ns = path.stat().st_mtime_ns
        exists = True
    except OSError:
        mtime_ns = 0
        exists = False
    row = conn.execute(
        "SELECT kind, mtime_ns FROM articles WHERE sid = ?", (sid,)
    ).fetchone()
    if (exists and row is not None and str(row["kind"] or "") == "article"
            and int(row["mtime_ns"] or 0) == int(mtime_ns)):
        return
    sidecar = None
    if exists:
        try:
            sidecar = storage.read_article_sidecar(sid)
        except Exception:
            sidecar = None
    if not isinstance(sidecar, dict):
        exists = False
    if exists:
        prov = sidecar.get("provenance")
        prov = prov if isinstance(prov, dict) else {}
        url = str(sidecar.get("canonical_url") or sidecar.get("final_url") or "")
        title = str(sidecar.get("title") or "")
        body = str(sidecar.get("body_text") or "")
        summary = str(sidecar.get("feed_summary") or "")
        status = str(prov.get("status") or sidecar.get("status") or "")
        mtime_ns = int(mtime_ns)
    else:
        meta = meta if isinstance(meta, dict) else {}
        url = str(meta.get("url") or "")
        if not url:
            conn.execute("DELETE FROM articles WHERE sid = ?", (sid,))
            conn.execute("DELETE FROM articles_fts WHERE sid = ?", (sid,))
            return
        title = str(meta.get("title") or "")
        body = ""
        summary = str(meta.get("source") or "")
        status = "missing"
        mtime_ns = 0
        if row is not None and int(row["mtime_ns"] or 0) == 0:
            existing = conn.execute(
                "SELECT kind, url, title, summary, status FROM articles WHERE sid = ?",
                (sid,),
            ).fetchone()
            if (
                existing is not None
                and str(existing["kind"] or "") == "article"
                and existing["url"] == url
                and existing["title"] == title
                and existing["summary"] == summary
                and existing["status"] == status
            ):
                return
    conn.execute(
        """
        INSERT INTO articles (sid, kind, url, title, body_text, summary, status, mtime_ns)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(sid) DO UPDATE SET
            kind = excluded.kind,
            url = excluded.url,
            title = excluded.title,
            body_text = excluded.body_text,
            summary = excluded.summary,
            status = excluded.status,
            mtime_ns = excluded.mtime_ns
        """,
        (sid, "article", url, title, body, summary, status, int(mtime_ns)),
    )
    conn.execute("DELETE FROM articles_fts WHERE sid = ?", (sid,))
    conn.execute(
        "INSERT INTO articles_fts (sid, title, body_text, summary) VALUES (?, ?, ?, ?)",
        (sid, title, body, summary),
    )


def _upsert_podcast(
    conn: sqlite3.Connection, sid: str, meta: dict | None = None
) -> None:
    path = storage.podcast_sidecar_path(sid)
    try:
        mtime_ns = int(path.stat().st_mtime_ns)
        exists = True
    except OSError:
        mtime_ns = 0
        exists = False
    row = conn.execute(
        "SELECT kind, mtime_ns FROM articles WHERE sid = ?", (sid,)
    ).fetchone()
    if (exists and row is not None and str(row["kind"] or "") == "podcast"
            and int(row["mtime_ns"] or 0) == mtime_ns):
        return
    sidecar = None
    if exists:
        try:
            sidecar = storage.read_podcast_sidecar(sid)
        except Exception:
            sidecar = None
    if not isinstance(sidecar, dict):
        conn.execute("DELETE FROM articles WHERE sid = ?", (sid,))
        conn.execute("DELETE FROM articles_fts WHERE sid = ?", (sid,))
        return
    fields = _podcast_fields(sidecar, meta)
    if not fields["title"] and not fields["url"] and not fields["body_text"] and not fields["summary"]:
        conn.execute("DELETE FROM articles WHERE sid = ?", (sid,))
        conn.execute("DELETE FROM articles_fts WHERE sid = ?", (sid,))
        return
    conn.execute(
        """
        INSERT INTO articles (sid, kind, url, title, body_text, summary, status, mtime_ns)
        VALUES (?, 'podcast', ?, ?, ?, ?, ?, ?)
        ON CONFLICT(sid) DO UPDATE SET
            kind = 'podcast',
            url = excluded.url,
            title = excluded.title,
            body_text = excluded.body_text,
            summary = excluded.summary,
            status = excluded.status,
            mtime_ns = excluded.mtime_ns
        """,
        (sid, fields["url"], fields["title"], fields["body_text"],
         fields["summary"], fields["status"], mtime_ns),
    )
    conn.execute("DELETE FROM articles_fts WHERE sid = ?", (sid,))
    conn.execute(
        "INSERT INTO articles_fts (sid, title, body_text, summary) VALUES (?, ?, ?, ?)",
        (sid, fields["title"], fields["body_text"], fields["summary"]),
    )


def _terms(query: str) -> list[str]:
    seen = []
    for term in _TERM_RE.findall(str(query or "")):
        low = term.lower()
        if low and low not in seen:
            seen.append(low)
        if len(seen) >= 12:
            break
    return seen


def _snippet(text: str, terms: list[str], limit: int = 180) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if not cleaned:
        return ""
    lower = cleaned.lower()
    positions = [lower.find(t) for t in terms]
    positions = [p for p in positions if p >= 0]
    if not positions:
        start = 0
    else:
        start = max(0, min(positions) - 60)
    end = min(len(cleaned), start + limit)
    piece = cleaned[start:end].strip()
    if start > 0:
        piece = "…" + piece
    if end < len(cleaned):
        piece = piece + "…"
    return piece


def _merge_meta(edition_items, archive, saved, podcasts=None) -> dict[str, dict]:
    meta: dict[str, dict] = {}
    for source in (edition_items or {}, podcasts or {}, archive or {}, saved or {}):
        for raw_sid, entry in source.items():
            sid = _clean_sid(raw_sid)
            if not sid or not isinstance(entry, dict):
                continue
            current = meta.setdefault(sid, {})
            for key in ("url", "title", "source", "feed_url", "published_at", "kind"):
                if entry.get(key):
                    current[key] = entry[key]
    return meta


def _membership_sets(edition_items, archive, saved, podcasts=None):
    edition_ids = {sid for sid in (_clean_sid(s) for s in (edition_items or {})) if sid}
    edition_ids |= {sid for sid in (_clean_sid(s) for s in (podcasts or {})) if sid}
    archive_ids = {sid for sid in (_clean_sid(s) for s in (archive or {})) if sid}
    saved_ids = {sid for sid in (_clean_sid(s) for s in (saved or {})) if sid}
    return edition_ids, archive_ids, saved_ids


def _sync_membership(
    conn: sqlite3.Connection,
    uid: str,
    edition_ids: set[str],
    archive_ids: set[str],
    saved_ids: set[str],
) -> None:
    conn.execute("DELETE FROM user_articles WHERE uid = ?", (uid,))
    rows = []
    for sid in edition_ids:
        rows.append((uid, sid, "edition"))
    for sid in archive_ids:
        rows.append((uid, sid, "archive"))
    for sid in saved_ids:
        rows.append((uid, sid, "saved"))
    if rows:
        conn.executemany(
            "INSERT OR IGNORE INTO user_articles (uid, sid, origin) VALUES (?, ?, ?)",
            rows,
        )


def _result_item(
    sid: str,
    row_meta: dict,
    meta: dict[str, dict],
    terms: list[str],
    edition_ids: set[str],
    archive_ids: set[str],
    saved_ids: set[str],
) -> dict:
    info = meta.get(sid, {})
    title = str(info.get("title") or row_meta.get("title") or "")
    url = str(info.get("url") or row_meta.get("url") or "")
    source = str(info.get("source") or "")
    published_at = str(info.get("published_at") or "")
    snippet = _snippet(
        row_meta.get("body_text")
        or row_meta.get("summary")
        or row_meta.get("title")
        or "",
        terms,
    )
    return {
        "url": url,
        "sidecar_id": sid,
        "title": title,
        "source": source,
        "published_at": published_at,
        "status": str(row_meta.get("status") or ""),
        "kind": str(row_meta.get("kind") or info.get("kind") or "article"),
        "snippet": snippet,
        "in_edition": sid in edition_ids,
        "in_archive": sid in archive_ids,
        "in_saved": sid in saved_ids,
    }


def _fallback_search(
    uid: str,
    terms: list[str],
    scope: str,
    limit: int,
    offset: int,
    edition_items,
    archive,
    saved,
    podcasts=None,
) -> dict:
    edition_ids, archive_ids, saved_ids = _membership_sets(
        edition_items, archive, saved, podcasts
    )
    allowed = set(edition_ids) | set(archive_ids) | set(saved_ids)
    if scope in ("archive", "saved", "edition"):
        allowed = {"archive": archive_ids, "saved": saved_ids, "edition": edition_ids}[scope]
    meta = _merge_meta(edition_items, archive, saved, podcasts)
    matches = []
    for sid in sorted(allowed):
        info = meta.get(sid, {})
        is_podcast = info.get("kind") == "podcast"
        if is_podcast:
            try:
                sidecar = storage.read_podcast_sidecar(sid)
            except Exception:
                sidecar = None
            if not isinstance(sidecar, dict):
                continue
            fields = _podcast_fields(sidecar, info)
            title = fields["title"]
            body = fields["body_text"]
            summary = fields["summary"]
            url = fields["url"]
            status = fields["status"]
        else:
            try:
                sidecar = storage.read_article_sidecar(sid)
            except Exception:
                sidecar = None
            if isinstance(sidecar, dict):
                prov = sidecar.get("provenance")
                prov = prov if isinstance(prov, dict) else {}
                title = str(sidecar.get("title") or "")
                body = str(sidecar.get("body_text") or "")
                summary = str(sidecar.get("feed_summary") or "")
                url = str(sidecar.get("canonical_url") or sidecar.get("final_url") or "")
                status = str(prov.get("status") or sidecar.get("status") or "")
            else:
                url = str(info.get("url") or "")
                if not url:
                    continue
                title = str(info.get("title") or "")
                body = ""
                summary = str(info.get("source") or "")
                status = "missing"
        haystack = " ".join((title, summary, body)).lower()
        if not all(term in haystack for term in terms):
            continue
        row = {
            "sid": sid,
            "url": url,
            "title": title,
            "body_text": body,
            "summary": summary,
            "status": status,
            "kind": "podcast" if is_podcast else "article",
        }
        matches.append(row)
    matches.sort(key=lambda r: (str(r.get("title") or "").lower(), r["sid"]))
    total = len(matches)
    page = matches[offset: offset + limit]
    items = [
        _result_item(r["sid"], r, meta, terms, edition_ids, archive_ids, saved_ids)
        for r in page
    ]
    return {"items": items, "total": total, "limit": limit, "offset": offset, "scope": scope}


def search_articles(
    uid: str,
    query: str,
    *,
    scope: str = "all",
    limit: int = 30,
    offset: int = 0,
    edition_items=None,
    archive=None,
    saved=None,
    podcasts=None,
) -> dict:
    """Search one user's edition/archive/saved article and podcast sidecars."""
    scope = str(scope or "all").strip().lower()
    if scope not in ("all", "archive", "saved", "edition"):
        scope = "all"
    limit = max(1, min(int(limit or 30), 100))
    offset = max(0, int(offset or 0))
    terms = _terms(query)
    if not terms:
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "scope": scope}

    edition_items = edition_items or {}
    archive = archive or {}
    saved = saved or {}
    podcasts = podcasts or {}
    edition_ids, archive_ids, saved_ids = _membership_sets(
        edition_items, archive, saved, podcasts
    )
    all_ids = edition_ids | archive_ids | saved_ids
    meta = _merge_meta(edition_items, archive, saved, podcasts)

    fts_query = " AND ".join(f'"{t.replace(chr(34), chr(34) * 2)}"*' for t in terms)
    try:
        with _LOCK:
            conn = _connect()
            try:
                _sync_membership(conn, uid, edition_ids, archive_ids, saved_ids)
                for sid in sorted(all_ids):
                    if meta.get(sid, {}).get("kind") == "podcast":
                        _upsert_podcast(conn, sid, meta.get(sid) or {})
                    else:
                        _upsert_sidecar(conn, sid, meta.get(sid) or {})
                conn.commit()
                _secure_db_files()
                origin_clause = ""
                scope_params: list = []
                if scope in ("archive", "saved", "edition"):
                    origin_clause = " AND ua.origin = ?"
                    scope_params.append(scope)
                where = (
                    "FROM articles_fts f JOIN articles a ON a.sid = f.sid "
                    "WHERE articles_fts MATCH ? AND EXISTS ("
                    "SELECT 1 FROM user_articles ua "
                    "WHERE ua.uid = ? AND ua.sid = a.sid" + origin_clause + ")"
                )
                base_params = [fts_query, uid] + scope_params
                total = int(
                    conn.execute("SELECT COUNT(*) " + where, base_params).fetchone()[0]
                )
                rows = conn.execute(
                    "SELECT a.sid, a.kind, a.url, a.title, a.body_text, a.summary, a.status, "
                    "bm25(articles_fts, 0.0, 8.0, 1.0, 3.0) AS rank "
                    + where
                    + " ORDER BY rank ASC, a.title COLLATE NOCASE ASC, a.sid ASC LIMIT ? OFFSET ?",
                    base_params + [limit, offset],
                ).fetchall()
                items = [
                    _result_item(
                        str(row["sid"]),
                        dict(row),
                        meta,
                        terms,
                        edition_ids,
                        archive_ids,
                        saved_ids,
                    )
                    for row in rows
                ]
                return {
                    "items": items,
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                    "scope": scope,
                }
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001 - fall back if sqlite/FTS5 is unavailable
        sys.stderr.write(f"search index fallback: {exc}\n")
        return _fallback_search(
            uid, terms, scope, limit, offset, edition_items, archive, saved, podcasts
        )
