"""Private per-article notes/bookmarks and saved-article exports."""

from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import urlsplit

import storage

MAX_NOTE_LENGTH = 4000


def _md_label(value) -> str:
    text = " ".join(str(value or "").splitlines())
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _md_url(value) -> str:
    url = str(value or "").strip()
    if not url or any(ch.isspace() for ch in url):
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return url.replace("(", "%28").replace(")", "%29")


def notes_path(user_id: str) -> Path:
    return storage.user_dir(user_id) / "notes.json"


def _clean_items(data) -> dict:
    if not isinstance(data, dict):
        return {}
    items = data.get("items")
    if not isinstance(items, dict):
        return {}
    out = {}
    for sid, rec in items.items():
        if not isinstance(sid, str) or not isinstance(rec, dict):
            continue
        entry = {
            "sidecar_id": sid,
            "url": str(rec.get("url") or ""),
            "note": str(rec.get("note") or ""),
            "bookmark": bool(rec.get("bookmark")),
            "updated_at": str(rec.get("updated_at") or ""),
        }
        if entry["note"] or entry["bookmark"]:
            out[sid] = entry
    return out


def load_notes(user_id: str) -> dict:
    data = storage.read_json(notes_path(user_id), {})
    return _clean_items(data)


def get_note(user_id: str, sidecar_id: str) -> dict | None:
    return load_notes(user_id).get(str(sidecar_id or "").lower())


def normalize_note(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Note must be a string.")
    text = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > MAX_NOTE_LENGTH:
        raise ValueError(f"Note must be {MAX_NOTE_LENGTH} characters or fewer.")
    return text


def set_note(user_id: str, sidecar_id: str, url: str, note: str, bookmark: bool) -> dict | None:
    sid = str(sidecar_id or "").lower()
    path = notes_path(user_id)
    with storage.locked_json(path, {"schema_version": 1, "items": {}}) as (data, save):
        items = data.get("items")
        if not isinstance(items, dict):
            items = {}
            data["items"] = items
        data["schema_version"] = 1
        if not note and not bookmark:
            removed = sid in items
            items.pop(sid, None)
            if removed:
                save()
            return None
        entry = {
            "sidecar_id": sid,
            "url": str(url),
            "note": str(note or ""),
            "bookmark": bool(bookmark),
            "updated_at": storage.now_iso(),
        }
        items[sid] = entry
        save()
    return entry


def list_notes(user_id: str, limit: int = 100) -> list[dict]:
    notes = list(load_notes(user_id).values())
    notes.sort(key=lambda n: (str(n.get("updated_at") or ""), n.get("sidecar_id") or ""), reverse=True)
    return notes[: max(1, min(int(limit or 100), 500))]


def _saved_records(user_id: str) -> list[dict]:
    saved = storage.load_user_saved(user_id)
    notes = load_notes(user_id)
    rows = []
    for sid, entry in saved.items():
        if not isinstance(sid, str) or not isinstance(entry, dict):
            continue
        sidecar = {}
        try:
            loaded = storage.read_article_sidecar(sid)
            if isinstance(loaded, dict):
                sidecar = loaded
        except Exception:
            sidecar = {}
        prov = sidecar.get("provenance") if isinstance(sidecar.get("provenance"), dict) else {}
        note = notes.get(sid, {})
        rows.append({
            "sidecar_id": sid,
            "url": str(entry.get("url") or sidecar.get("canonical_url") or sidecar.get("final_url") or ""),
            "title": str(entry.get("title") or sidecar.get("title") or "Untitled story"),
            "source": str(entry.get("source") or ""),
            "published_at": str(entry.get("published_at") or ""),
            "saved_at": str(entry.get("saved_at") or ""),
            "tags": [str(t) for t in (entry.get("tags") or []) if isinstance(t, str) and t],
            "status": str(prov.get("status") or sidecar.get("status") or ("missing" if not sidecar else "")),
            "note": str(note.get("note") or ""),
            "bookmark": bool(note.get("bookmark")),
            "body_text": str(sidecar.get("body_text") or ""),
            "body_html": str(sidecar.get("body_html") or ""),
        })
    rows.sort(key=lambda r: (r.get("saved_at") or "", r.get("title") or ""), reverse=True)
    return rows


def export_saved(user_id: str, fmt: str) -> dict:
    fmt = str(fmt or "markdown").strip().lower()
    if fmt in ("md", "markdown"):
        fmt = "markdown"
    if fmt not in ("json", "markdown"):
        raise ValueError("format must be json or markdown.")
    items = _saved_records(user_id)
    exported_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    date_stamp = time.strftime("%Y-%m-%d", time.gmtime())
    if fmt == "json":
        payload = {
            "schema_version": 1,
            "exported_at": exported_at,
            "user_id": user_id,
            "count": len(items),
            "items": items,
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        return {
            "content": content,
            "content_type": "application/json; charset=utf-8",
            "filename": f"daily-marrow-saved-{date_stamp}.json",
            "count": len(items),
        }
    lines = ["# Daily Marrow+ saved articles", "",
             f"Exported {exported_at} · {len(items)} saved article{'s' if len(items) != 1 else ''}", ""]
    for item in items:
        title = _md_label(item.get("title") or "Untitled story")
        url = _md_url(item.get("url"))
        lines.append(f"## [{title}]({url})" if url else f"## {title}")
        meta_bits = []
        if item.get("source"):
            meta_bits.append(_md_label(item["source"]))
        if item.get("saved_at"):
            meta_bits.append(f"Saved {item['saved_at']}")
        if item.get("status"):
            meta_bits.append(item["status"])
        if meta_bits:
            lines.append(f"*{' · '.join(meta_bits)}*")
        if item.get("tags"):
            lines.append("**Tags:** " + ", ".join(_md_label(t) for t in item["tags"]))
        if item.get("bookmark"):
            lines.append("**Bookmarked:** yes")
        lines.append("")
        if item.get("note"):
            lines.append("### Note")
            for line in item["note"].split("\n"):
                lines.append("> " + line)
            lines.append("")
        body = (item.get("body_text") or "").strip()
        if body:
            lines.append(body)
            lines.append("")
        if url:
            lines.append(f"[Open original]({url})")
            lines.append("")
        lines.append("---")
        lines.append("")
    return {
        "content": "\n".join(lines).rstrip() + "\n",
        "content_type": "text/markdown; charset=utf-8",
        "filename": f"daily-marrow-saved-{date_stamp}.md",
        "count": len(items),
    }
