#!/usr/bin/env python3
"""Settings validation and OPML XML import/export for DailyMarrow+."""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET

try:
    import zoneinfo
except ImportError:  # pragma: no cover
    zoneinfo = None  # type: ignore[assignment]

import diversions
import news_fetch
import storage
import weather

DM_NS = "urn:daily-marrow:settings:1"
SETTINGS_BODY_MAX = 4 * 1024 * 1024
IMPORT_DEFAULT_CAP = 10
IMPORT_DEFAULT_AGE = 48
SECTION_KINDS = ("news", "podcast", "podcasts", "curated")
MAX_SECTIONS = 100
MAX_FEEDS = 1000
ET.register_namespace("dm", DM_NS)

_num_in = weather.num_in
_int_in = weather.int_in
_validate_weather = weather.validate_weather


def _dm(name):
    return f"{{{DM_NS}}}{name}"


def _bool_setting(value, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in ("true", "1", "yes", "on"):
            return True
        if raw in ("false", "0", "no", "off"):
            return False
        return default
    return bool(value)


def _load_default_sections():
    try:
        return news_fetch.sections_to_json(news_fetch.DEFAULT_SECTIONS)
    except Exception as exc:
        sys.stderr.write(f"default sections unavailable: {exc}\n")
        return []


def _default_sections():
    return _load_default_sections()


def _catalog():
    try:
        return news_fetch.catalog_json()
    except Exception as exc:
        sys.stderr.write(f"catalog unavailable: {exc}\n")
        return {"countries": [], "sports": [], "sport_desk": None}


def _prepare_sections_input(raw):
    """Fill harmless defaults before strict validation."""
    if not isinstance(raw, list):
        return raw
    out = []
    for sec in raw:
        if not isinstance(sec, dict):
            out.append(sec)
            continue
        item = dict(sec)
        if "cap" not in item or item.get("cap") is None:
            item["cap"] = IMPORT_DEFAULT_CAP
        feeds = item.get("feeds")
        if isinstance(feeds, list):
            new_feeds = []
            for feed in feeds:
                if not isinstance(feed, dict):
                    new_feeds.append(feed)
                    continue
                f = dict(feed)
                if "max_age_hours" not in f or f.get("max_age_hours") is None:
                    f["max_age_hours"] = IMPORT_DEFAULT_AGE
                if "archive" not in f or f.get("archive") is None:
                    f["archive"] = True
                if not f.get("name"):
                    host = urllib.parse.urlparse(str(f.get("url") or "")).hostname
                    if host:
                        f["name"] = host[:80]
                new_feeds.append(f)
            item["feeds"] = new_feeds
        out.append(item)
    return out


def _validate_sections(raw):
    """Clean the feed list sent by the settings page. Returns (sections, errors)."""
    errors = []
    if not isinstance(raw, list) or not raw:
        return None, ["Add at least one category."]
    if len(raw) > MAX_SECTIONS:
        return None, [f"At most {MAX_SECTIONS} categories."]
    out, ids, n_feeds, live = [], set(), 0, False
    for i, sec in enumerate(raw, 1):
        if not isinstance(sec, dict):
            errors.append(f"Section {i} is malformed.")
            continue
        title = str(sec.get("title", "")).strip()[:60]
        label = title or f"Section {i}"
        sid = str(sec.get("id", "")).strip().lower()
        if not sid:
            sid = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        if not title:
            errors.append(f"{label} needs a title.")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", sid or ""):
            errors.append(f"{label}: the id may only use a-z, 0-9 and hyphens.")
        elif sid in ids:
            errors.append(f"{label}: the id \u201c{sid}\u201d is used twice.")
        ids.add(sid)
        kind = sec.get("kind", "news")
        if kind == "podcast":
            kind = "podcasts"
        if kind not in SECTION_KINDS:
            errors.append(f"{label}: unknown kind.")
        cap = _int_in(sec.get("cap"), 1, 60)
        if cap is None:
            errors.append(f"{label}: show between 1 and 60 stories.")
        enabled = sec.get("enabled", True)
        if not isinstance(enabled, bool):
            errors.append(f"{label}: on/off must be true or false.")
        feeds, names = [], set()
        raw_feeds = sec.get("feeds", [])
        if not isinstance(raw_feeds, list):
            errors.append(f"{label}: the feed list is malformed.")
            raw_feeds = []
        for j, f in enumerate(raw_feeds, 1):
            if not isinstance(f, dict):
                errors.append(f"{label}, feed {j} is malformed.")
                continue
            name = str(f.get("name", "")).strip()[:80]
            url = str(f.get("url", "")).strip()
            age = _num_in(f.get("max_age_hours"), 1, 24 * 365)
            flabel = f"{label}, {name or f'feed {j}'}"
            if not name:
                errors.append(f"{flabel} needs a name.")
            elif name.lower() in names:
                errors.append(f"{flabel}: two feeds in this section share that name.")
            names.add(name.lower())
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc or len(url) > 2000:
                errors.append(f"{flabel}: the URL must start with http:// or https://.")
            if age is None:
                errors.append(f"{flabel}: max age must be 1 to 8760 hours.")
            f_on = f.get("enabled", True)
            if not isinstance(f_on, bool):
                errors.append(f"{flabel}: on/off must be true or false.")
            archive_on = f.get("archive", True)
            if not isinstance(archive_on, bool):
                errors.append(f"{flabel}: archive must be true or false.")
            feeds.append(
                {
                    "name": name,
                    "url": url,
                    "max_age_hours": age,
                    "enabled": f_on is not False,
                    "archive": archive_on is not False,
                }
            )
            live = live or (enabled is not False and f_on is not False)
        if kind in ("podcast", "podcasts") and enabled is not False:
            live = True
        n_feeds += len(feeds)
        out.append(
            {
                "id": sid,
                "title": title,
                "kind": kind,
                "cap": cap,
                "enabled": enabled is not False,
                "feeds": feeds,
            }
        )
    if n_feeds > MAX_FEEDS:
        errors.append(f"At most {MAX_FEEDS} feeds in total.")
    if not errors and not live:
        errors.append("Turn on at least one category that has a feed turned on.")
    return (None if errors else out), errors


def _feeds_to_sections(raw):
    if not isinstance(raw, list):
        return None, ["The feed list must be a list."]
    if len(raw) > MAX_FEEDS:
        return None, [f"At most {MAX_FEEDS} feeds in total."]
    feeds = []
    for i, item in enumerate(raw, 1):
        if isinstance(item, str):
            url = item.strip()
            host = urllib.parse.urlparse(url).hostname or f"Feed {i}"
            feeds.append(
                {"name": host[:80], "url": url, "max_age_hours": 48, "enabled": True}
            )
        elif isinstance(item, dict):
            f = dict(item)
            url = str(f.get("url") or f.get("xmlUrl") or "").strip()
            if not f.get("name"):
                host = urllib.parse.urlparse(url).hostname
                if host:
                    f["name"] = host[:80]
            f.setdefault("max_age_hours", IMPORT_DEFAULT_AGE)
            f.setdefault("enabled", True)
            feeds.append(f)
        else:
            feeds.append(item)
    if not feeds:
        return None, ["Add at least one feed."]
    sections = [
        {
            "id": "feeds",
            "title": "Feeds",
            "kind": "news",
            "cap": min(60, max(10, len(feeds))),
            "enabled": True,
            "feeds": feeds,
        }
    ]
    return _validate_sections(_prepare_sections_input(sections))


def _normalize_library_ids(value):
    errors = []
    if value is None:
        return [], errors
    if isinstance(value, str):
        items = [x.strip() for x in re.split(r"[,\s]+", value) if x.strip()]
    elif isinstance(value, list):
        items = []
        for v in value:
            if not isinstance(v, str):
                errors.append("Library ids must be strings.")
                return [], errors
            if v.strip():
                items.append(v.strip())
    else:
        return [], errors + ["Library ids must be a list or comma-separated string."]
    if len(items) > 200:
        return [], errors + ["Too many library ids."]
    out, seen = [], set()
    for item in items:
        if len(item) > 128 or any(ord(ch) < 32 for ch in item):
            errors.append("Invalid library id.")
            return [], errors
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out, errors


def _validate_timezone(value):
    """Validate an optional IANA timezone name."""
    tz = str(value or "").strip()
    if not tz:
        return "", []
    if len(tz) > 64:
        return "", ["Timezone name is too long."]
    if zoneinfo is not None:
        try:
            available = zoneinfo.available_timezones()
        except Exception:
            available = set()
        if tz not in available:
            return "", [f"Unknown timezone: {tz}."]
        try:
            zoneinfo.ZoneInfo(tz)
        except Exception:
            return "", [f"Unknown timezone: {tz}."]
    return tz, []


def _validate_http_url_or_empty(value, label):
    if value is None:
        return "", []
    s = str(value).strip()
    if not s:
        return "", []
    if len(s) > 2000 or any(ch.isspace() for ch in s):
        return "", [f"{label} is not a valid URL."]
    parts = urllib.parse.urlsplit(s)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return "", [f"{label} must start with http:// or https://."]
    return s, []


def _flatten_feeds(sections):
    out = []
    for sec in sections if isinstance(sections, list) else []:
        if not isinstance(sec, dict):
            continue
        for feed in sec.get("feeds") or []:
            if isinstance(feed, dict):
                f = dict(feed)
                f["section_id"] = sec.get("id", "")
                out.append(f)
    return out


def _feed_error_key_map(uid: str, data: dict | None = None) -> dict[str, list[str]]:
    if data is None:
        data = storage.load_user_settings(uid)
    if not isinstance(data, dict):
        data = {}
    raw_sections = data.get("sections")
    sections: list = []
    if isinstance(raw_sections, list):
        sections = raw_sections
    elif isinstance(data.get("feeds"), list):
        converted, _ = _feeds_to_sections(data.get("feeds"))
        sections = converted if isinstance(converted, list) else []
    else:
        defaulted = _default_sections()
        sections = defaulted if isinstance(defaulted, list) else []
    mapping: dict[str, list[str]] = {}
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        sec_id = str(sec.get("id") or "")
        for feed in sec.get("feeds") or []:
            if not isinstance(feed, dict):
                continue
            url = str(feed.get("url") or "")
            if not url:
                continue
            mapping.setdefault(url, []).append(
                f"{sec_id}/{feed.get('name') or ''}"
            )
    return mapping


def _edition_feed_errors(uid: str, data: dict | None = None) -> dict:
    errors = {}
    ed = storage.load_user_edition(uid)
    if not isinstance(ed, dict):
        return errors
    url_map = _feed_error_key_map(uid, data)
    structured = ed.get("feed_errors")
    if isinstance(structured, list):
        for e in structured:
            if isinstance(e, dict):
                err = str(e.get("error", ""))
                feed_url = str(e.get("feed_url") or "")
                if feed_url:
                    keys = url_map.get(feed_url) or [feed_url]
                    for key in keys:
                        errors[key] = err
                else:
                    errors[f"{e.get('section', '')}/{e.get('source', '')}"] = err
    else:
        for line in ed.get("errors") or []:
            key, _, msg = str(line).partition(": ")
            errors[key] = msg
    return errors


def _effective_settings(data: dict) -> dict:
    sections = data.get("sections")
    if not isinstance(sections, list):
        sections = _default_sections()
    cd = data.get("refresh_cooldown_seconds")
    if not isinstance(cd, int) or isinstance(cd, bool):
        import config

        cd = int(config.REFRESH_COOLDOWN_SECONDS)
    return {
        "refresh_cooldown_seconds": cd,
        "sections": sections,
        "hide_unreadable_articles": _bool_setting(data.get("hide_unreadable_articles"), True),
        "require_full_text": _bool_setting(data.get("require_full_text"), True),
        "block_remote_images": _bool_setting(data.get("block_remote_images"), False),
        "weather": weather.weather_location(data),
        "diversions": diversions.settings_from(data),
    }


def _settings_xml(data: dict) -> bytes:
    eff = _effective_settings(data)
    root = ET.Element("opml", {"version": "2.0"})
    head = ET.SubElement(root, "head")
    ET.SubElement(head, "title").text = "Daily Marrow settings"
    ET.SubElement(head, "dateCreated").text = time.strftime(
        "%a, %d %b %Y %H:%M:%S GMT", time.gmtime()
    )
    settings_attrs = {
        "refreshCooldownSeconds": str(eff["refresh_cooldown_seconds"]),
        "hideUnreadableArticles": "true" if eff["hide_unreadable_articles"] else "false",
        "requireFullText": "true" if eff["require_full_text"] else "false",
        "blockRemoteImages": "true" if eff["block_remote_images"] else "false",
    }
    if data.get("timezone"):
        settings_attrs["timezone"] = str(data.get("timezone"))
    ET.SubElement(head, _dm("settings"), settings_attrs)
    pf = data.get("podcast_filters")
    if isinstance(pf, dict) and pf:
        ET.SubElement(
            head,
            _dm("podcastFilters"),
            {"json": json.dumps(pf, ensure_ascii=False, sort_keys=True)},
        )
    w = eff["weather"]
    if w:
        ET.SubElement(
            head,
            _dm("weather"),
            {
                "name": w["name"],
                "latitude": str(w["latitude"]),
                "longitude": str(w["longitude"]),
                "unit": w.get("unit", "celsius"),
            },
        )
    dv = eff["diversions"]
    ET.SubElement(
        head,
        _dm("diversions"),
        {"comic": dv["comic"], "show": " ".join(p for p in diversions.PIECES if dv["show"][p])},
    )
    abs_el_attrs = {}
    if data.get("abs_url"):
        abs_el_attrs["url"] = str(data["abs_url"])
    if data.get("abs_public_url"):
        abs_el_attrs["publicUrl"] = str(data["abs_public_url"])
    ids, _ = _normalize_library_ids(data.get("abs_library_ids"))
    if ids:
        abs_el_attrs["libraryIds"] = ",".join(ids)
    if data.get("abs_token_env"):
        abs_el_attrs["tokenEnv"] = str(data["abs_token_env"])
    if abs_el_attrs:
        ET.SubElement(head, _dm("abs"), abs_el_attrs)
    body = ET.SubElement(root, "body")
    for sec in eff["sections"]:
        cat = ET.SubElement(
            body,
            "outline",
            {
                "text": sec["title"],
                "title": sec["title"],
                _dm("id"): sec["id"],
                _dm("kind"): sec.get("kind", "news"),
                _dm("cap"): str(sec.get("cap", IMPORT_DEFAULT_CAP)),
                _dm("enabled"): "true" if sec.get("enabled", True) else "false",
            },
        )
        for f in sec.get("feeds") or []:
            age = f.get("max_age_hours", IMPORT_DEFAULT_AGE)
            ET.SubElement(
                cat,
                "outline",
                {
                    "type": "rss",
                    "text": f["name"],
                    "title": f["name"],
                    "xmlUrl": f["url"],
                    _dm("maxAgeHours"): str(int(age) if float(age).is_integer() else age),
                    _dm("enabled"): "true" if f.get("enabled", True) else "false",
                    _dm("archive"): "false" if f.get("archive") is False else "true",
                },
            )
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


class _ImportError(ValueError):
    pass


def _xml_number(val, cast=float):
    try:
        return cast(val) if val not in (None, "") else None
    except ValueError:
        return None


def _parse_settings_xml(raw: bytes):
    if len(raw) > SETTINGS_BODY_MAX:
        raise _ImportError("The file is larger than 4 MB.")
    if re.search(rb"<!(DOCTYPE|ENTITY)", raw, re.IGNORECASE):
        raise _ImportError(
            "The file declares a DOCTYPE or entities, which a settings file never needs."
        )
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise _ImportError(f"The file is not valid XML ({exc}).") from exc
    if root.tag != "opml" or root.find("body") is None:
        raise _ImportError("The file is not an OPML or Daily Marrow backup.")

    draft, notes = {}, []
    head = root.find("head")
    if head is not None:
        st = head.find(_dm("settings"))
        if st is not None:
            cd = _xml_number(st.get("refreshCooldownSeconds"), int)
            if cd is not None:
                draft["refresh_cooldown_seconds"] = cd
            if st.get("timezone") is not None:
                draft["timezone"] = st.get("timezone")
            if st.get("hideUnreadableArticles") is not None:
                raw_flag = st.get("hideUnreadableArticles")
                if str(raw_flag).strip().lower() in ("true", "false"):
                    draft["hide_unreadable_articles"] = (
                        str(raw_flag).strip().lower() == "true"
                    )
                else:
                    draft["hide_unreadable_articles"] = raw_flag
            if st.get("requireFullText") is not None:
                raw_flag = st.get("requireFullText")
                if str(raw_flag).strip().lower() in ("true", "false"):
                    draft["require_full_text"] = (
                        str(raw_flag).strip().lower() == "true"
                    )
                else:
                    draft["require_full_text"] = raw_flag
            if st.get("blockRemoteImages") is not None:
                raw_flag = st.get("blockRemoteImages")
                if str(raw_flag).strip().lower() in ("true", "false"):
                    draft["block_remote_images"] = (
                        str(raw_flag).strip().lower() == "true"
                    )
                else:
                    draft["block_remote_images"] = raw_flag
        pf_el = head.find(_dm("podcastFilters"))
        if pf_el is not None and pf_el.get("json"):
            try:
                parsed_pf = json.loads(pf_el.get("json") or "")
            except (ValueError, TypeError):
                parsed_pf = None
            if isinstance(parsed_pf, dict):
                draft["podcast_filters"] = parsed_pf
        w = head.find(_dm("weather"))
        if w is None and st is not None:
            draft["weather"] = None
        elif w is not None:
            draft["weather"] = {
                "name": w.get("name", ""),
                "unit": w.get("unit", "celsius"),
                "latitude": _xml_number(w.get("latitude")),
                "longitude": _xml_number(w.get("longitude")),
            }
        dv = head.find(_dm("diversions"))
        if dv is not None:
            on = (dv.get("show") or "").split()
            draft["diversions"] = {
                "comic": dv.get("comic", "xkcd"),
                "show": {p: p in on for p in diversions.PIECES},
            }

    sections, by_key, ids = [], {}, set()
    skipped = 0

    def category(el):
        title = (el.get("title") or el.get("text") or "").strip()[:60] if el is not None else ""
        title = title or "Imported"
        key = (el.get(_dm("id")) or title.lower()) if el is not None else "imported"
        if key in by_key:
            return by_key[key]
        sid = (el.get(_dm("id")) or "") if el is not None else ""
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", sid):
            sid = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:28] or "desk"
        base, n = sid, 2
        while sid in ids:
            sid = f"{base[:28]}-{n}"
            n += 1
        ids.add(sid)
        cap = _xml_number(el.get(_dm("cap")), int) if el is not None else None
        sec = {
            "id": sid,
            "title": title,
            "kind": (el.get(_dm("kind")) if isinstance(el, ET.Element) else None) or "news",
            "cap": cap if cap is not None else IMPORT_DEFAULT_CAP,
            "enabled": (el.get(_dm("enabled")) if isinstance(el, ET.Element) else None) != "false",
            "feeds": [],
        }
        by_key[key] = sec
        sections.append(sec)
        return sec

    def walk(el, folder):
        nonlocal skipped
        for child in el.findall("outline"):
            url = (child.get("xmlUrl") or "").strip()
            if not url:
                if folder is None:
                    category(child)
                walk(child, child if folder is None else folder)
                continue
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                skipped += 1
                continue
            sec = category(folder)
            name = (
                (child.get("title") or child.get("text") or parsed.netloc).strip()[:80]
                or parsed.netloc
            )
            taken = {f["name"].lower() for f in sec["feeds"]}
            if any(f["url"] == url for f in sec["feeds"]):
                continue
            base, n = name, 2
            while name.lower() in taken:
                name = f"{base[:74]} ({n})"
                n += 1
            age = _xml_number(child.get(_dm("maxAgeHours")))
            if age is None:
                age = IMPORT_DEFAULT_AGE
            sec["feeds"].append(
                {
                    "name": name,
                    "url": url,
                    "max_age_hours": age,
                    "enabled": child.get(_dm("enabled")) != "false",
                    "archive": str(child.get(_dm("archive")) or "true").strip().lower() != "false",
                }
            )

    walk(root.find("body"), None)
    if not any(s["feeds"] for s in sections):
        raise _ImportError("The file has no RSS or Atom feeds in it.")
    draft["sections"] = sections
    if skipped:
        notes.append(
            f"{skipped} {'entry' if skipped == 1 else 'entries'} without an http(s) address "
            f"{'was' if skipped == 1 else 'were'} skipped."
        )
    if head is not None:
        ab = head.find(_dm("abs"))
        if ab is not None:
            if ab.get("url"):
                draft["abs_url"] = ab.get("url")
            if ab.get("publicUrl"):
                draft["abs_public_url"] = ab.get("publicUrl")
            if ab.get("libraryIds"):
                draft["abs_library_ids"] = ab.get("libraryIds")
            if ab.get("tokenEnv"):
                draft["abs_token_env"] = ab.get("tokenEnv")
    return draft, notes


def _check_import(draft):
    errors = []
    out = {}
    sections, sec_errors = _validate_sections(
        _prepare_sections_input(draft.get("sections"))
    )
    errors += sec_errors
    out["sections"] = sections
    if "refresh_cooldown_seconds" in draft:
        cd = _int_in(draft["refresh_cooldown_seconds"], 60, 86400)
        if cd is None:
            errors.append("Refresh cooldown in the file must be between 1 minute and 24 hours.")
        out["refresh_cooldown_seconds"] = cd
    if "weather" in draft:
        w, w_errors = _validate_weather(draft["weather"])
        errors += w_errors
        out["weather"] = w
    if "diversions" in draft:
        dv, dv_errors = diversions.validate(draft["diversions"])
        errors += dv_errors
        out["diversions"] = dv
    if "abs_url" in draft:
        val, errs = _validate_http_url_or_empty(draft.get("abs_url"), "ABS API URL")
        errors += errs
        out["abs_url"] = val
    if "abs_public_url" in draft:
        val, errs = _validate_http_url_or_empty(
            draft.get("abs_public_url"), "ABS public URL"
        )
        errors += errs
        out["abs_public_url"] = val
    if "abs_library_ids" in draft:
        val, errs = _normalize_library_ids(draft.get("abs_library_ids"))
        errors += errs
        out["abs_library_ids"] = val
    if "abs_token_env" in draft:
        val = str(draft.get("abs_token_env") or "").strip()
        if val and not re.fullmatch(r"ABS_TOKEN_[A-Z0-9_]+", val):
            errors.append("ABS token env name must match ABS_TOKEN_[A-Z0-9_]+.")
        out["abs_token_env"] = val
    if "podcast_filters" in draft:
        pf = draft.get("podcast_filters")
        if pf is not None and not isinstance(pf, dict):
            errors.append("Podcast filters must be an object.")
        out["podcast_filters"] = pf if isinstance(pf, dict) else {}
    if "timezone" in draft:
        tz, tz_errors = _validate_timezone(draft.get("timezone"))
        errors += tz_errors
        out["timezone"] = tz
    for key, label in (
        ("hide_unreadable_articles", "Hide unreadable articles"),
        ("require_full_text", "Require full text"),
        ("block_remote_images", "Block remote article images"),
    ):
        if key in draft:
            raw = draft.get(key)
            if isinstance(raw, bool):
                out[key] = raw
            elif isinstance(raw, str) and raw.strip().lower() in ("true", "false"):
                out[key] = raw.strip().lower() == "true"
            else:
                errors.append(f"{label} must be true or false.")
                out[key] = False if key == "block_remote_images" else True
    return (None if errors else out), errors
