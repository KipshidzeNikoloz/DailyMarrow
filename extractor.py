#!/usr/bin/env python3
"""Multi-tier, pure-stdlib article extraction pipeline.

The public entry point is :func:`extract_article`, which always returns a
complete article-sidecar dictionary (never raises for a single article) with
full provenance.  Fetching is guarded by :mod:`security` (SSRF, robots.txt,
size caps) and extraction falls back through JSON-LD, a readability-style
stdlib DOM scorer, DailyMarrow's legacy heuristic, and finally the RSS
summary.
"""

from __future__ import annotations

import html as html_lib
import html.parser
import ipaddress
import json
import logging
import re
import time
import urllib.parse

import config
import security
import storage

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# General helpers
# --------------------------------------------------------------------------

VOID_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}

TEXT_BLOCK_TAGS = {
    "p",
    "pre",
    "blockquote",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "li",
}

_TAG_RE = re.compile(r"<\s*/?\s*[a-zA-Z][^>]*>")


def _clean_inline_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _normalize_body_text(text: str | None) -> str:
    """Normalise text into paragraphs separated by exactly ``\\n\\n``."""
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs: list[str] = []
    for block in re.split(r"\n\s*\n", text):
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        para = _clean_inline_text(" ".join(lines))
        if para:
            paragraphs.append(para)
    return "\n\n".join(paragraphs)


def _looks_like_html(text: str | None) -> bool:
    return bool(text and _TAG_RE.search(text))


def _text_to_html(text: str) -> str:
    paragraphs = [p for p in (text or "").split("\n\n") if p.strip()]
    if not paragraphs:
        return ""
    raw = "".join(f"<p>{html_lib.escape(p)}</p>" for p in paragraphs)
    return security.sanitize_article_html(raw)


class _TextExtractor(html.parser.HTMLParser):
    """Very small HTML-to-text helper used for RSS summary HTML."""

    _SKIP = {"script", "style", "noscript", "template"}
    _BLOCKS = {
        "p",
        "div",
        "br",
        "li",
        "ul",
        "ol",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "blockquote",
        "figure",
        "figcaption",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs) -> None:
        tag = tag.lower()
        if tag in self._SKIP:
            self.skip_depth += 1
            return
        if tag in self._BLOCKS and self.skip_depth == 0:
            self.parts.append("\n\n")

    def handle_startendtag(self, tag, attrs) -> None:
        if tag.lower() in self._BLOCKS and self.skip_depth == 0:
            self.parts.append("\n\n")

    def handle_endtag(self, tag) -> None:
        tag = tag.lower()
        if tag in self._SKIP:
            if self.skip_depth:
                self.skip_depth -= 1
            return
        if tag in self._BLOCKS and self.skip_depth == 0:
            self.parts.append("\n\n")

    def handle_data(self, data) -> None:
        if self.skip_depth == 0 and data:
            self.parts.append(data)


def _strip_html_to_text(raw: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(raw or "")
        parser.close()
    except Exception as exc:  # pragma: no cover - html.parser is lenient
        log.debug("HTML text extraction failed: %s", exc)
    return _normalize_body_text("".join(parser.parts))


def _summary_result(feed_summary: str) -> dict:
    raw = feed_summary if isinstance(feed_summary, str) else ""
    if not raw.strip():
        return {"title": "", "byline": "", "body_text": "", "body_html": "", "word_count": 0}
    if _looks_like_html(raw):
        text = _strip_html_to_text(raw)
        body_html = security.sanitize_article_html(raw)
        if text and not body_html.strip():
            body_html = _text_to_html(text)
    else:
        text = _normalize_body_text(raw)
        body_html = _text_to_html(text)
    return {
        "title": "",
        "byline": "",
        "body_text": text,
        "body_html": body_html,
        "word_count": len(text.split()),
    }


def _next_retry_iso(seconds: float = 300.0) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds))


# --------------------------------------------------------------------------
# JSON-LD parsing
# --------------------------------------------------------------------------

ARTICLE_TYPE_NAMES = {
    "article",
    "newsarticle",
    "blogposting",
    "reportagenewsarticle",
    "analysisnewsarticle",
    "opinionnewsarticle",
    "reviewnewsarticle",
    "backgroundnewsarticle",
    "liveblogposting",
    "techarticle",
    "scholarlyarticle",
    "socialmediaposting",
    "advertisercontentarticle",
    "satiricalarticle",
}


class _ScriptCollector(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.blocks: list[str] = []
        self._in_ld = False
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs) -> None:
        if tag.lower() != "script":
            return
        ad = {str(k).lower(): (v or "") for k, v in attrs}
        ctype = (ad.get("type") or "").strip().lower()
        if "ld+json" in ctype:
            self._in_ld = True
            self._buf = []

    def handle_endtag(self, tag) -> None:
        if tag.lower() == "script" and self._in_ld:
            self.blocks.append("".join(self._buf))
            self._in_ld = False
            self._buf = []

    def handle_data(self, data) -> None:
        if self._in_ld:
            self._buf.append(data)


def _raw_jsonld_blocks(html_text: str) -> list[str]:
    parser = _ScriptCollector()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception as exc:  # pragma: no cover
        log.debug("JSON-LD script scan failed: %s", exc)
    return parser.blocks


def _loads_jsonld(raw: str):
    value = (raw or "").strip()
    if not value:
        return None
    if value.startswith("<!--"):
        value = value[4:]
    if value.endswith("-->"):
        value = value[:-3]
    value = value.strip()
    if value.startswith("<![CDATA["):
        value = value[9:]
    if value.endswith("]]>"):
        value = value[:-3]
    value = value.strip().rstrip(";").strip()
    for candidate in (value,):
        try:
            return json.loads(candidate)
        except (ValueError, TypeError):
            continue
    start = min(
        (idx for idx in (value.find("{"), value.find("[")) if idx >= 0),
        default=-1,
    )
    if start >= 0:
        end_brace = value.rfind("}")
        end_bracket = value.rfind("]")
        end = max(end_brace, end_bracket)
        if end > start:
            try:
                return json.loads(value[start : end + 1])
            except (ValueError, TypeError):
                return None
    return None


def _iter_jsonld_objects(html_text: str):
    for block in _raw_jsonld_blocks(html_text):
        parsed = _loads_jsonld(block)
        if parsed is None:
            continue
        stack = [parsed]
        while stack:
            current = stack.pop()
            if isinstance(current, dict):
                yield current
                for value in current.values():
                    if isinstance(value, (dict, list)):
                        stack.append(value)
            elif isinstance(current, list):
                for item in reversed(current):
                    if isinstance(item, (dict, list)):
                        stack.append(item)


def _is_article_object(obj: dict) -> bool:
    raw = obj.get("@type")
    if raw is None:
        raw = obj.get("type")
    types = raw if isinstance(raw, list) else [raw]
    for value in types:
        if not isinstance(value, str):
            continue
        name = value.strip().lower().rstrip("/").rsplit("/", 1)[-1]
        if name in ARTICLE_TYPE_NAMES or name.endswith("article"):
            return True
    return False


def _jsonld_author(value) -> str:
    if not value:
        return ""
    if isinstance(value, str):
        return _clean_inline_text(html_lib.unescape(value))
    if isinstance(value, dict):
        name = value.get("name")
        if isinstance(name, str) and name.strip():
            return _clean_inline_text(html_lib.unescape(name))
        parts = []
        for key in ("givenName", "additionalName", "familyName"):
            part = value.get(key)
            if isinstance(part, str) and part.strip():
                parts.append(part.strip())
        if parts:
            return _clean_inline_text(" ".join(parts))
        alt = value.get("alternateName")
        if isinstance(alt, str):
            return _clean_inline_text(html_lib.unescape(alt))
        return ""
    if isinstance(value, list):
        names = [_jsonld_author(item) for item in value]
        return ", ".join(name for name in names if name)
    return ""


def _jsonld_not_free(html_text: str) -> bool:
    for obj in _iter_jsonld_objects(html_text):
        if "isAccessibleForFree" not in obj:
            continue
        value = obj.get("isAccessibleForFree")
        if value is False:
            return True
        if isinstance(value, str) and value.strip().lower() in ("false", "0", "no"):
            return True
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0:
            return True
    return False


def _extract_jsonld(html_text: str) -> dict | None:
    best: dict | None = None
    best_len = 0
    for obj in _iter_jsonld_objects(html_text):
        if not _is_article_object(obj):
            continue
        body = obj.get("articleBody")
        if isinstance(body, list):
            body = "\n\n".join(str(x) for x in body if x)
        if not isinstance(body, str) or not body.strip():
            continue
        if _looks_like_html(body):
            body_text = _strip_html_to_text(body)
        else:
            body_text = _normalize_body_text(body)
        if len(body_text) <= best_len or not body_text:
            continue
        best_len = len(body_text)
        title_raw = obj.get("headline") or obj.get("name") or ""
        best = {
            "title": _clean_inline_text(html_lib.unescape(str(title_raw)))[:300],
            "byline": _jsonld_author(obj.get("author")),
            "body_text": body_text,
            "body_html": _text_to_html(body_text),
            "word_count": len(body_text.split()),
        }
    return best


# --------------------------------------------------------------------------
# Document metadata (title / byline)
# --------------------------------------------------------------------------


class _MetaCollector(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: list[tuple[str, str]] = []
        self.title_parts: list[str] = []
        self.h1_parts: list[str] = []
        self._in_title = 0
        self._in_h1 = 0

    def handle_starttag(self, tag, attrs) -> None:
        tag = tag.lower()
        ad = {str(k).lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            key = (ad.get("property") or ad.get("name") or ad.get("itemprop") or "").strip().lower()
            content = (ad.get("content") or "").strip()
            if key and content:
                self.meta.append((key, content))
        elif tag == "title":
            self._in_title += 1
        elif tag == "h1":
            self._in_h1 += 1

    def handle_endtag(self, tag) -> None:
        tag = tag.lower()
        if tag == "title" and self._in_title:
            self._in_title -= 1
        elif tag == "h1" and self._in_h1:
            self._in_h1 -= 1

    def handle_data(self, data) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._in_h1:
            self.h1_parts.append(data)


def _clean_title(raw: str, *, strip_suffix: bool = False) -> str:
    value = _clean_inline_text(html_lib.unescape(raw or ""))
    if not value:
        return ""
    if strip_suffix and len(value) > 60:
        value = re.split(r"\s+[|\u2013-]\s+(?=[^|\u2013-]{1,32}$)", value)[0].strip()
    return value[:300]


def _extract_document_meta(html_text: str) -> dict:
    parser = _MetaCollector()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception as exc:  # pragma: no cover
        log.debug("HTML metadata scan failed: %s", exc)
    meta_by_key: dict[str, str] = {}
    for key, value in parser.meta:
        meta_by_key.setdefault(key, value)

    title = ""
    for key in ("og:title", "twitter:title"):
        if meta_by_key.get(key):
            title = _clean_title(meta_by_key[key])
            if title:
                break
    if not title:
        for obj in _iter_jsonld_objects(html_text):
            if not _is_article_object(obj):
                continue
            candidate = obj.get("headline") or obj.get("name")
            if isinstance(candidate, str) and candidate.strip():
                title = _clean_title(candidate)
                break
    if not title and parser.h1_parts:
        title = _clean_title("".join(parser.h1_parts))
    if not title and parser.title_parts:
        title = _clean_title("".join(parser.title_parts), strip_suffix=True)

    byline = ""
    for key in (
        "article:author",
        "author",
        "twitter:creator",
        "parsely-author",
        "dc.creator",
        "byl",
    ):
        value = meta_by_key.get(key)
        if value and not value.lower().startswith(("http://", "https://", "/")):
            byline = _clean_inline_text(html_lib.unescape(value))[:200]
            if byline:
                break
    if not byline:
        for obj in _iter_jsonld_objects(html_text):
            if not _is_article_object(obj):
                continue
            byline = _jsonld_author(obj.get("author"))[:200]
            if byline:
                break
    return {"title": title, "byline": byline}


# --------------------------------------------------------------------------
# Readability-style stdlib extractor
# --------------------------------------------------------------------------

_DROP_TAGS = {
    "script",
    "style",
    "noscript",
    "iframe",
    "svg",
    "math",
    "canvas",
    "form",
    "input",
    "button",
    "select",
    "textarea",
    "template",
    "object",
    "embed",
    "video",
    "audio",
    "nav",
    "header",
    "footer",
    "aside",
    "head",
    "meta",
    "link",
    "title",
    "base",
}

_CHROME_RE = re.compile(
    r"\b(?:"
    r"ad|ads|advert(?:isement|ising)?|adslot|banner|breadcrumbs?|"
    r"cookie(?:-?(?:banner|consent|notice|policy))?|consent|gdpr|"
    r"newsletter|newsletter-signup|signup|subscribe|subscription|"
    r"paywall|pay-wall|regwall|reg-wall|metered|promo|promotion|"
    r"related|recommended|recirc|share|sharing|social|comments?|disqus|"
    r"sidebar|navbar|navigation|menu|masthead|popup|modal|overlay|"
    r"interstitial|outbrain|taboola|toolbar|sitemap|skip-link"
    r")\b",
    re.I,
)

_POSITIVE_HINT_RE = re.compile(
    r"(?:article[-_ ]?(?:body|content|text)|"
    r"story[-_ ]?(?:body|text|content)|"
    r"entry[-_ ]?(?:content|body)|"
    r"post[-_ ]?(?:content|body)|"
    r"main[-_ ]?(?:content|article)|"
    r"articlebody|paragraphs|text__article)",
    re.I,
)

_BLOCK_LEAF_TAGS = {
    "p",
    "pre",
    "blockquote",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "ul",
    "ol",
    "figure",
    "table",
    "hr",
    "img",
}

_CONTAINER_TAGS = {
    "root",
    "html",
    "body",
    "main",
    "article",
    "section",
    "div",
    "td",
    "th",
    "tr",
    "tbody",
    "thead",
    "tfoot",
    "center",
    "blockquote",
}

_INLINE_TAGS = {
    "a",
    "span",
    "strong",
    "b",
    "em",
    "i",
    "u",
    "s",
    "small",
    "sub",
    "sup",
    "code",
    "mark",
    "abbr",
    "time",
    "cite",
    "q",
    "del",
    "ins",
    "font",
    "label",
    "br",
}

_HEADING_MAP = {
    "h1": "h2",
    "h2": "h2",
    "h3": "h3",
    "h4": "h4",
    "h5": "h4",
    "h6": "h4",
}


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent", "dropped")

    def __init__(self, tag: str, attrs: dict | None = None, parent=None, dropped: bool = False):
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list = []
        self.parent = parent
        self.dropped = dropped


def _should_drop(tag: str, attrs: dict) -> bool:
    tag = tag.lower()
    if tag in _DROP_TAGS:
        return True
    if "hidden" in attrs:
        return True
    if str(attrs.get("aria-hidden", "")).strip().lower() == "true":
        return True
    if str(attrs.get("itemprop", "")).strip().lower() == "articlebody":
        return False
    combined = " ".join(
        str(attrs.get(key, "") or "")
        for key in ("class", "id", "role", "aria-label")
    )
    if _CHROME_RE.search(combined):
        return True
    role = str(attrs.get("role", "")).strip().lower()
    return role in ("navigation", "banner", "contentinfo", "complementary", "search", "dialog")


class _ReadabilityParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.stack: list[_Node] = [self.root]

    def handle_starttag(self, tag, attrs) -> None:
        tag = tag.lower()
        ad = {str(k).lower(): (v or "") for k, v in attrs}
        parent = self.stack[-1]
        node = _Node(tag, ad, parent=parent, dropped=_should_drop(tag, ad))
        parent.children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs) -> None:
        tag = tag.lower()
        ad = {str(k).lower(): (v or "") for k, v in attrs}
        parent = self.stack[-1]
        parent.children.append(_Node(tag, ad, parent=parent, dropped=_should_drop(tag, ad)))

    def handle_endtag(self, tag) -> None:
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data) -> None:
        if not data or not data.strip():
            return
        if self.stack[-1].dropped:
            return
        self.stack[-1].children.append(data)


def _iter_kept_nodes(node: _Node):
    stack = [node]
    while stack:
        current = stack.pop()
        if current.dropped:
            continue
        yield current
        for child in reversed(current.children):
            if isinstance(child, _Node):
                stack.append(child)


def _node_text(node: _Node) -> str:
    parts: list[str] = []
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            parts.append(item)
            continue
        if item.dropped:
            continue
        if item.tag == "br":
            parts.append(" ")
            continue
        for child in reversed(item.children):
            stack.append(child)
    return _clean_inline_text("".join(parts))


def _link_text_len(node: _Node) -> int:
    total = 0
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            continue
        if item.dropped:
            continue
        if item.tag == "a":
            total += len(_node_text(item))
            continue
        for child in reversed(item.children):
            if isinstance(child, _Node):
                stack.append(child)
    return total


def _best_srcset(value: str) -> str:
    best = ""
    best_weight = -1
    for part in (value or "").split(","):
        bits = part.strip().split()
        if not bits:
            continue
        weight = 0
        if len(bits) > 1:
            tail = bits[1].rstrip("wx")
            if tail.isdigit():
                weight = int(tail)
        if weight > best_weight:
            best = bits[0]
            best_weight = weight
    return best


def _image_url(node: _Node, base: str) -> str:
    candidate = ""
    for key in (
        "data-src",
        "data-original-src",
        "data-lazy-src",
        "data-original",
        "data-srcset",
        "srcset",
        "src",
    ):
        value = (node.attrs.get(key) or "").strip()
        if not value or value.lower().startswith("data:"):
            continue
        candidate = _best_srcset(value) if "set" in key else value
        break
    if not candidate:
        return ""
    lower = candidate.lower()
    if lower.startswith(("javascript:", "data:", "vbscript:")):
        return ""
    if base:
        candidate = urllib.parse.urljoin(base, candidate)
    return candidate.strip()


def _render_inline(node, base: str, depth: int = 0) -> tuple[str, str]:
    if isinstance(node, str):
        return html_lib.escape(node), node
    if node.dropped:
        return "", ""
    if depth > 80:
        text = _node_text(node)
        return html_lib.escape(text), text
    tag = node.tag
    if tag == "br":
        return "<br>", " "
    if tag == "img":
        src = _image_url(node, base)
        if not src:
            return "", ""
        alt = str(node.attrs.get("alt", "") or "")[:300]
        return (
            f'<img loading="lazy" src="{html_lib.escape(src, quote=True)}" '
            f'alt="{html_lib.escape(alt, quote=True)}">',
            "",
        )
    h_parts: list[str] = []
    t_parts: list[str] = []
    for child in node.children:
        child_h, child_t = _render_inline(child, base, depth + 1)
        if child_h:
            h_parts.append(child_h)
        if child_t:
            t_parts.append(child_t)
    inner_h = "".join(h_parts)
    inner_t = "".join(t_parts)
    if tag in ("strong", "b"):
        return f"<strong>{inner_h}</strong>", inner_t
    if tag in ("em", "i"):
        return f"<em>{inner_h}</em>", inner_t
    if tag == "code":
        return f"<code>{inner_h}</code>", inner_t
    if tag == "a":
        href = str(node.attrs.get("href", "") or "").strip()
        if href and not href.lower().startswith(("javascript:", "data:", "vbscript:", "mailto:")):
            if base:
                href = urllib.parse.urljoin(base, href)
            return (
                f'<a href="{html_lib.escape(href, quote=True)}">{inner_h}</a>',
                inner_t,
            )
        return inner_h, inner_t
    return inner_h, inner_t


def _find_first(node: _Node, tag_name: str) -> _Node | None:
    for candidate in _iter_kept_nodes(node):
        if candidate is not node and candidate.tag == tag_name:
            return candidate
    return None


def _render_figure(node: _Node, base: str) -> tuple[str, str]:
    img_node = _find_first(node, "img")
    cap_node = _find_first(node, "figcaption")
    img_html = ""
    if img_node is not None:
        src = _image_url(img_node, base)
        if src:
            alt = str(img_node.attrs.get("alt", "") or "")[:300]
            img_html = (
                f'<img loading="lazy" src="{html_lib.escape(src, quote=True)}" '
                f'alt="{html_lib.escape(alt, quote=True)}">'
            )
    caption = _node_text(cap_node) if cap_node is not None else ""
    if img_html and caption:
        html_out = f"<figure>{img_html}<figcaption>{html_lib.escape(caption)}</figcaption></figure>"
    elif img_html:
        html_out = f"<figure>{img_html}</figure>"
    elif caption:
        html_out = f"<p>{html_lib.escape(caption)}</p>"
    else:
        html_out = ""
    return html_out, caption


def _render_list(node: _Node, base: str) -> tuple[str, str]:
    items_html: list[str] = []
    texts: list[str] = []
    for child in node.children:
        if not isinstance(child, _Node) or child.dropped:
            continue
        if child.tag != "li":
            continue
        item_h, item_t = _render_inline(child, base)
        text = _clean_inline_text(item_t)
        if not text:
            continue
        items_html.append(f"<li>{item_h}</li>")
        texts.append(text)
    if not items_html:
        return "", ""
    tag = "ol" if node.tag == "ol" else "ul"
    return f"<{tag}>{''.join(items_html)}</{tag}>", "\n\n".join(texts)


def _serialize_readability(node: _Node, base: str) -> tuple[str, str, str]:
    blocks: list[tuple[str, str]] = []

    def add(text: str, html_out: str) -> None:
        cleaned = _clean_inline_text(text)
        if cleaned or html_out:
            blocks.append((cleaned, html_out))

    def visit(container: _Node, depth: int = 0) -> None:
        if depth > 100:
            text = _node_text(container)
            if text:
                add(text, f"<p>{html_lib.escape(text)}</p>")
            return
        inline_h: list[str] = []
        inline_t: list[str] = []

        def flush_inline() -> None:
            if not inline_h and not inline_t:
                return
            html_piece = "".join(inline_h).strip()
            text_piece = _clean_inline_text("".join(inline_t))
            inline_h.clear()
            inline_t.clear()
            if not html_piece and not text_piece:
                return
            if text_piece:
                add(text_piece, f"<p>{html_piece}</p>" if html_piece else f"<p>{html_lib.escape(text_piece)}</p>")
            elif "<img" in html_piece:
                add("", html_piece)

        for child in container.children:
            if isinstance(child, str):
                if child.strip():
                    inline_t.append(child)
                    inline_h.append(html_lib.escape(child))
                elif child and inline_h:
                    inline_t.append(" ")
                    inline_h.append(" ")
                continue
            if child.dropped:
                continue
            tag = child.tag
            if tag in _BLOCK_LEAF_TAGS:
                flush_inline()
                if tag in _HEADING_MAP:
                    h_text, t_text = _render_inline(child, base)
                    out_tag = _HEADING_MAP[tag]
                    text_clean = _clean_inline_text(t_text)
                    if text_clean:
                        add(text_clean, f"<{out_tag}>{h_text.strip()}</{out_tag}>")
                elif tag == "p":
                    h_text, t_text = _render_inline(child, base)
                    text_clean = _clean_inline_text(t_text)
                    if text_clean or "<img" in h_text:
                        add(text_clean, f"<p>{h_text.strip()}</p>" if h_text.strip() else "")
                elif tag == "blockquote":
                    h_text, t_text = _render_inline(child, base)
                    text_clean = _clean_inline_text(t_text)
                    if text_clean:
                        add(text_clean, f"<blockquote>{h_text.strip()}</blockquote>")
                elif tag == "pre":
                    text_clean = _clean_inline_text(_node_text(child))
                    if text_clean:
                        add(text_clean, f"<pre>{html_lib.escape(text_clean)}</pre>")
                elif tag in ("ul", "ol"):
                    list_html, list_text = _render_list(child, base)
                    if list_html:
                        add(list_text, list_html)
                elif tag == "figure":
                    fig_html, caption = _render_figure(child, base)
                    if fig_html:
                        add(caption, fig_html)
                elif tag == "table":
                    text_clean = _node_text(child)
                    if text_clean:
                        add(text_clean, f"<p>{html_lib.escape(text_clean)}</p>")
                elif tag == "img":
                    src = _image_url(child, base)
                    if src:
                        alt = str(child.attrs.get("alt", "") or "")[:300]
                        add(
                            "",
                            f'<img loading="lazy" src="{html_lib.escape(src, quote=True)}" '
                            f'alt="{html_lib.escape(alt, quote=True)}">',
                        )
                elif tag == "hr":
                    add("", "<hr>")
            elif tag in _INLINE_TAGS:
                h_text, t_text = _render_inline(child, base)
                if h_text or t_text:
                    inline_h.append(h_text)
                    inline_t.append(t_text)
            elif tag in _CONTAINER_TAGS:
                flush_inline()
                visit(child, depth + 1)
            else:
                if _find_first(child, "p") is not None or _find_first(child, "div") is not None:
                    flush_inline()
                    visit(child, depth + 1)
                else:
                    h_text, t_text = _render_inline(child, base)
                    if h_text or t_text:
                        inline_h.append(h_text)
                        inline_t.append(t_text)
        flush_inline()

    visit(node)
    body_text_parts = [text for text, _ in blocks if text]
    body_text = _normalize_body_text("\n\n".join(body_text_parts))
    body_html_raw = "".join(html_out for _, html_out in blocks if html_out)
    return body_text, body_html_raw, "".join(html_out for _, html_out in blocks if html_out)


def _choose_content_node(root: _Node) -> _Node | None:
    scores: dict[_Node, float] = {}
    for node in _iter_kept_nodes(root):
        if node.tag not in ("p", "pre", "blockquote"):
            continue
        text = _node_text(node)
        if not text:
            continue
        punctuation = text.count(",") + text.count(";") + text.count(":")
        score = 1.0 + punctuation * 0.5 + text.count(".") * 0.25 + min(len(text) / 100.0, 3.0)
        parent = node.parent
        if parent is not None and not parent.dropped:
            scores[parent] = scores.get(parent, 0.0) + score
            grand = parent.parent
            if grand is not None and not grand.dropped:
                scores[grand] = scores.get(grand, 0.0) + score * 0.5

    best: _Node | None = None
    best_score = -1.0
    for node in _iter_kept_nodes(root):
        if node.tag not in ("article", "main", "section", "div", "td", "body", "root"):
            continue
        total_text = _node_text(node)
        total_len = len(total_text)
        if total_len < 20:
            continue
        linked_len = _link_text_len(node)
        link_ratio = linked_len / max(1, total_len)
        if link_ratio > 0.65:
            continue
        base = scores.get(node, 0.0)
        if base == 0.0:
            base = min(total_len / 100.0, 5.0) * 0.3
        hint_blob = " ".join(
            str(node.attrs.get(key, "") or "") for key in ("class", "id", "itemprop")
        )
        if _POSITIVE_HINT_RE.search(hint_blob) or str(node.attrs.get("itemprop", "")).strip().lower() == "articlebody":
            base += 20.0 + min(total_len / 500.0, 5.0)
        if node.tag == "article":
            base += 8.0
        elif node.tag == "main":
            base += 4.0
        elif node.tag in ("body", "root"):
            base += 1.0
        if link_ratio > 0.35:
            base *= 0.25
        elif link_ratio > 0.2:
            base *= 0.6
        else:
            base *= 1.0 - link_ratio * 0.5
        if base > best_score:
            best = node
            best_score = base
    return best


def _extract_readability_stdlib(html_text: str, url: str = "") -> dict | None:
    parser = _ReadabilityParser()
    try:
        parser.feed(html_text or "")
        parser.close()
    except Exception as exc:
        log.debug("readability parse failed: %s", exc)
        return None
    try:
        content_node = _choose_content_node(parser.root)
        if content_node is None:
            return None
        body_text, body_html_raw, _ = _serialize_readability(content_node, url or "")
    except RecursionError:
        return None
    except Exception as exc:
        log.debug("readability scoring/serialization failed: %s", exc)
        return None
    body_text = _normalize_body_text(body_text)
    if not body_text:
        return None
    body_html = security.sanitize_article_html(body_html_raw)
    if not body_html:
        body_html = _text_to_html(body_text)
    meta = _extract_document_meta(html_text)
    return {
        "title": meta.get("title", ""),
        "byline": meta.get("byline", ""),
        "body_text": body_text,
        "body_html": body_html,
        "word_count": len(body_text.split()),
    }


# --------------------------------------------------------------------------
# DailyMarrow legacy extractor (ported from the original /read parser)
# --------------------------------------------------------------------------

_LEGACY_DROP_TAGS = {
    "script",
    "style",
    "noscript",
    "iframe",
    "svg",
    "canvas",
    "form",
    "input",
    "button",
    "select",
    "textarea",
    "nav",
    "header",
    "footer",
    "aside",
    "video",
    "audio",
}

_LEGACY_DROP_CLASS = re.compile(
    r"(paywall|pay-wall|regwall|metering|subscri|newslett|advert|promo|"
    r"related|most-pop|comments|cookie|gdpr|consent|registration|"
    r"unlock|interstitial|overlay|modal|popup|outbrain|taboola)",
    re.I,
)

_LEGACY_CAND_CLASS = re.compile(
    r"(article-?body|articlebody|article__body|story-?body|story[-_]?text|"
    r"entry-?content|post-?content|article[-_]?content|text__article|"
    r"paragraphs|article-wrapper)",
    re.I,
)

_LEGACY_JUNK_LINE = re.compile(
    r"(subscribe|sign (up|in)|log ?in|register|newslett|follow us|"
    r"share this|read more:|this article (is|has been)|your browser)",
    re.I,
)


class _LegacyNode:
    __slots__ = ("tag", "attrs", "children", "dropped")

    def __init__(self, tag: str, attrs: dict | None = None, dropped: bool = False):
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list = []
        self.dropped = dropped


class _LegacyTreeBuilder(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _LegacyNode("root")
        self.stack: list[_LegacyNode] = [self.root]
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs) -> None:
        tag = tag.lower()
        ad = {str(k).lower(): (v or "") for k, v in attrs}
        cls = f"{ad.get('class', '')} {ad.get('id', '')}"
        if tag in _LEGACY_DROP_TAGS or _LEGACY_DROP_CLASS.search(cls):
            if tag in VOID_TAGS:
                return
            node = _LegacyNode(tag, ad, dropped=True)
            self.stack[-1].children.append(node)
            self.stack.append(node)
            self.skip_depth += 1
            return
        node = _LegacyNode(tag, ad)
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs) -> None:
        tag = tag.lower()
        if self.skip_depth > 0 or tag in _LEGACY_DROP_TAGS:
            return
        self.stack[-1].children.append(
            _LegacyNode(tag, {str(k).lower(): (v or "") for k, v in attrs})
        )

    def handle_endtag(self, tag) -> None:
        tag = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                for item in self.stack[index:]:
                    if item.dropped:
                        self.skip_depth = max(0, self.skip_depth - 1)
                del self.stack[index:]
                return

    def handle_data(self, data) -> None:
        if self.skip_depth == 0 and data and data.strip(" \t\r\n"):
            self.stack[-1].children.append(data)


def _legacy_text_len(node: _LegacyNode, depth: int = 0) -> int:
    if isinstance(node, str):
        return len(node)
    if depth > 200:
        return 0
    return sum(_legacy_text_len(child, depth + 1) for child in node.children)


def _legacy_link_ratio(node: _LegacyNode) -> float:
    total = [0]
    linked = [0]

    def walk(current, depth: int = 0) -> None:
        if depth > 200:
            return
        if isinstance(current, str):
            total[0] += len(current)
            return
        if current.tag == "a":
            linked[0] += _legacy_text_len(current)
        for child in current.children:
            walk(child, depth + 1)

    walk(node)
    return linked[0] / max(1, total[0])


def _legacy_find_content(root: _LegacyNode):
    all_nodes: list[_LegacyNode] = []

    def scan(node: _LegacyNode, depth: int = 0) -> None:
        if depth > 200:
            return
        for child in node.children:
            if isinstance(child, str):
                continue
            all_nodes.append(child)
            scan(child, depth + 1)

    scan(root)
    candidates = [
        node
        for node in all_nodes
        if node.tag in ("article", "section", "div", "main")
        and (
            _LEGACY_CAND_CLASS.search(f"{node.attrs.get('class', '')} {node.attrs.get('id', '')}")
            or node.attrs.get("itemprop") == "articleBody"
        )
    ]
    scored: list[tuple[int, _LegacyNode]] = []
    for node in candidates:
        text_len = _legacy_text_len(node)
        if text_len > 150:
            scored.append((text_len, node))
    if not scored:
        parents: dict[tuple[int, ...], list] = {}

        def collect_paragraph_parents(node: _LegacyNode, ancestors: list, depth: int = 0) -> None:
            if depth > 200:
                return
            if node.tag == "p":
                key = tuple(id(p) for p in ancestors[-2:])
                host = ancestors[-1] if ancestors else node
                entry = parents.setdefault(key, [host, 0])
                entry[1] += _legacy_text_len(node)
            for child in node.children:
                if isinstance(child, str):
                    continue
                collect_paragraph_parents(child, [*ancestors, node], depth + 1)

        collect_paragraph_parents(root, [])
        for host, chars in parents.values():
            if chars > 400 and host is not None:
                scored.append((int(chars * (1 - _legacy_link_ratio(host))), host))
    if not scored:
        return None
    _, best = max(scored, key=lambda item: item[0])
    return best


def _legacy_gather(node: _LegacyNode, base: str) -> tuple[list[tuple], int]:
    blocks: list[tuple] = []
    word_chars = [0]

    def inline(node_value) -> tuple[str, list[str]]:
        out: list[str] = []
        images: list[str] = []

        def walk(current) -> None:
            if isinstance(current, str):
                out.append(current)
                return
            if current.dropped:
                return
            if current.tag == "img":
                url_value = _legacy_image_url(current, base)
                if url_value:
                    images.append(url_value)
                return
            if current.tag == "br":
                out.append(" ")
                return
            for child in current.children:
                walk(child)

        for child in node_value.children:
            walk(child)
        return re.sub(r"\s+", " ", "".join(out)).strip(), images

    def find_img(current, depth: int = 0) -> str:
        if isinstance(current, str) or depth > 200:
            return ""
        if current.dropped:
            return ""
        if current.tag == "img":
            return _legacy_image_url(current, base)
        if current.tag == "source":
            return _best_srcset(current.attrs.get("srcset", ""))
        for child in current.children:
            found = find_img(child, depth + 1)
            if found:
                return found
        return ""

    def find_cap(current, depth: int = 0) -> str:
        if isinstance(current, str) or depth > 200:
            return ""
        if current.dropped:
            return ""
        if current.tag == "figcaption":
            return inline(current)[0]
        for child in current.children:
            found = find_cap(child, depth + 1)
            if found:
                return found
        return ""

    def emit(current, depth: int = 0) -> None:
        if isinstance(current, str) or depth > 80 or len(blocks) > 260 or word_chars[0] > 90000:
            return
        if current.dropped:
            return
        if current.tag == "img":
            url_value = _legacy_image_url(current, base)
            if url_value:
                blocks.append(("i", url_value, ""))
            return
        if current.tag in ("picture", "figure"):
            image_url = find_img(current)
            caption = find_cap(current) if current.tag == "figure" else ""
            if image_url:
                blocks.append(("i", image_url, caption))
            elif caption:
                blocks.append(("p", caption))
            return
        if current.tag in ("p", "h2", "h3", "h4", "h5", "blockquote", "li", "pre"):
            text, images = inline(current)
            if text and len(text) > 2 and not (len(text) < 45 and _LEGACY_JUNK_LINE.search(text)):
                kind = "h" if current.tag in ("h2", "h3", "h4", "h5") else ("q" if current.tag == "blockquote" else "p")
                blocks.append((kind, text))
                word_chars[0] += len(text)
            for image_url in images:
                blocks.append(("i", image_url, ""))
            return
        for child in current.children:
            if not isinstance(child, str):
                emit(child, depth + 1)

    emit(node)
    return blocks, word_chars[0]


def _legacy_image_url(node: _LegacyNode, base: str) -> str:
    candidate = ""
    for key in (
        "data-src",
        "data-original-src",
        "data-lazy-src",
        "data-original",
        "data-srcset",
        "srcset",
        "src",
    ):
        value = (node.attrs.get(key) or "").strip()
        if not value or value.lower().startswith("data:"):
            continue
        candidate = _best_srcset(value) if "set" in key else value
        break
    if not candidate:
        return ""
    if candidate.lower().startswith(("javascript:", "data:", "vbscript:")):
        return ""
    if base:
        candidate = urllib.parse.urljoin(base, candidate)
    return candidate.strip()


def _extract_dailymarrow_legacy(html_text: str, base_url: str = "") -> dict | None:
    builder = _LegacyTreeBuilder()
    try:
        builder.feed(html_text or "")
        builder.close()
    except Exception as exc:
        log.debug("legacy parse failed: %s", exc)
        return None
    try:
        node = _legacy_find_content(builder.root)
        if node is None:
            return None
        blocks, _char_count = _legacy_gather(node, base_url or "")
    except RecursionError:
        return None
    except Exception as exc:
        log.debug("legacy extraction failed: %s", exc)
        return None
    text_parts: list[str] = []
    html_parts: list[str] = []
    for block in blocks:
        kind = block[0]
        if kind == "i":
            image_url = str(block[1])
            caption = str(block[2]) if len(block) > 2 and block[2] else ""
            caption_html = (
                f"<figcaption>{html_lib.escape(caption)}</figcaption>" if caption else ""
            )
            html_parts.append(
                f'<figure><img loading="lazy" src="{html_lib.escape(image_url, quote=True)}" '
                f'alt="">{caption_html}</figure>'
            )
            if caption:
                text_parts.append(caption)
        elif kind == "h":
            text_parts.append(str(block[1]))
            html_parts.append(f"<h3>{html_lib.escape(str(block[1]))}</h3>")
        elif kind == "q":
            text_parts.append(str(block[1]))
            html_parts.append(f"<blockquote>{html_lib.escape(str(block[1]))}</blockquote>")
        else:
            text_parts.append(str(block[1]))
            html_parts.append(f"<p>{html_lib.escape(str(block[1]))}</p>")
    body_text = _normalize_body_text("\n\n".join(text_parts))
    if not body_text:
        return None
    body_html = security.sanitize_article_html("".join(html_parts))
    if not body_html:
        body_html = _text_to_html(body_text)
    meta = _extract_document_meta(html_text)
    return {
        "title": meta.get("title", ""),
        "byline": meta.get("byline", ""),
        "body_text": body_text,
        "body_html": body_html,
        "word_count": len(body_text.split()),
    }


# --------------------------------------------------------------------------
# Optional trafilatura extractor
# --------------------------------------------------------------------------


def _extract_trafilatura(html_text: str, url: str = "") -> dict | None:
    try:
        import trafilatura  # type: ignore
    except ImportError:
        return None
    except Exception as exc:  # pragma: no cover - defensive for odd import hooks
        log.debug("trafilatura import failed: %s", exc)
        return None
    try:
        text = trafilatura.extract(
            html_text,
            url=url,
            include_comments=False,
            include_tables=False,
        )
    except TypeError:
        try:
            text = trafilatura.extract(html_text)
        except Exception as exc:
            log.debug("trafilatura fallback call failed: %s", exc)
            return None
    except Exception as exc:
        log.debug("trafilatura extraction failed: %s", exc)
        return None
    if not isinstance(text, str) or not text.strip():
        return None
    if _looks_like_html(text):
        body_text = _strip_html_to_text(text)
        body_html = security.sanitize_article_html(text)
    else:
        body_text = _normalize_body_text(text)
        body_html = _text_to_html(body_text)
    if not body_text:
        return None
    meta = _extract_document_meta(html_text)
    title = meta.get("title", "")
    byline = meta.get("byline", "")
    extractor_meta = getattr(trafilatura, "extract_metadata", None)
    if callable(extractor_meta):
        try:
            md = extractor_meta(html_text)
            if md is not None:
                md_title = getattr(md, "title", None)
                md_author = getattr(md, "author", None)
                if isinstance(md_title, str) and md_title.strip():
                    title = _clean_title(md_title)
                if isinstance(md_author, str) and md_author.strip():
                    byline = _clean_inline_text(md_author)[:200]
        except Exception as exc:
            log.debug("trafilatura metadata failed: %s", exc)
    return {
        "title": title,
        "byline": byline,
        "body_text": body_text,
        "body_html": body_html,
        "word_count": len(body_text.split()),
    }


# --------------------------------------------------------------------------
# Paywall detection
# --------------------------------------------------------------------------

_PAYWALL_ATTR_RE = re.compile(
    r"""(?:class|id|data-paywall)\s*=\s*["'][^"']*"""
    r"""(?:paywall|pay-wall|regwall|reg-wall|metered|subscriber-only|"""
    r"""subscription-required|subscription-wall|premium-content|"""
    r"""article-gate|content-gate|piano|tp-modal)"""
    r"""[^"']*["']""",
    re.I,
)

_PAYWALL_PHRASES = (
    "subscribe to continue",
    "subscribe to read",
    "subscribe to keep reading",
    "to continue reading",
    "continue reading with a subscription",
    "already a subscriber",
    "sign in to continue",
    "this article is for subscribers",
    "subscriber exclusive",
    "unlock this article",
    "register to continue",
    "start your subscription",
)


def _has_paywall_marker(html_text: str | None) -> bool:
    if not html_text:
        return False
    if _PAYWALL_ATTR_RE.search(html_text):
        return True
    lower = html_text.lower()
    return any(phrase in lower for phrase in _PAYWALL_PHRASES)


def _detect_paywall(html_text: str | None, http_status: int | None, text: str | None) -> bool:
    if http_status in (402, 403):
        return True
    if html_text and _jsonld_not_free(html_text):
        return True
    if not _has_paywall_marker(html_text):
        return False
    min_words = int(getattr(config, "ARTICLE_MIN_WORDS", 120) or 0)
    return len((text or "").split()) < min_words


# --------------------------------------------------------------------------
# Fetch / policy helpers and response construction
# --------------------------------------------------------------------------


def _result_content_type(result) -> str:
    ctype = getattr(result, "content_type", "") or ""
    if ctype:
        return str(ctype)
    header_fn = getattr(result, "header", None)
    if callable(header_fn):
        try:
            value = header_fn("Content-Type")
            if value:
                return str(value)
        except Exception as exc:
            log.debug("result.header failed: %s", exc)
    headers = getattr(result, "headers", None)
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == "content-type":
                return str(value)
    return ""


def _result_text(result, content_type: str) -> str:
    text_method = getattr(result, "text", None)
    if callable(text_method):
        try:
            value = text_method()
            if isinstance(value, str):
                return value
        except Exception as exc:
            log.debug("result.text() failed: %s", exc)
    elif isinstance(text_method, str):
        return text_method
    body = getattr(result, "body", b"") or b""
    if isinstance(body, str):
        return body
    charset = "utf-8"
    for part in content_type.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "charset" and value:
            charset = value.strip().strip("\"'")
            break
    try:
        return bytes(body).decode(charset, errors="replace")
    except LookupError:
        return bytes(body).decode("utf-8", errors="replace")


def _validate_url_policy(url: str, allow_loopback: bool, fetcher) -> None:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise security.UnsafeURLError(f"malformed URL: {exc}") from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise security.UnsafeURLError(f"unsupported scheme: {parts.scheme!r}")
    if parts.username is not None or parts.password is not None:
        raise security.UnsafeURLError("credentials in URL are not allowed")
    host = parts.hostname
    if not host:
        raise security.UnsafeURLError("URL has no host")
    try:
        port = parts.port
    except ValueError as exc:
        raise security.UnsafeURLError(f"invalid port: {exc}") from exc
    if port is not None and not (0 < port < 65536):
        raise security.UnsafeURLError("invalid port")
    if fetcher is None:
        security.validate_public_url(url, allow_loopback=allow_loopback)
        return
    # Injected fetchers are trusted test doubles, but literal IPs and
    # obvious loopback names still go through the same SSRF policy.
    try:
        ipaddress.ip_address(host.strip("[]"))
        is_literal = True
    except ValueError:
        is_literal = False
    if is_literal:
        security.validate_public_url(url, allow_loopback=allow_loopback)
        return
    host_lower = host.lower()
    if (
        host_lower in ("localhost", "localhost.localdomain")
        or host_lower.endswith(".localhost")
    ) and not allow_loopback:
        raise security.UnsafeURLError(f"{host} is not a public address")


def _normalize_chain(chain) -> list[str]:
    if chain is None:
        raw = list(config.EXTRACTOR_CHAIN or [])
    elif isinstance(chain, str):
        raw = [part.strip().lower() for part in chain.split(",") if part.strip()]
    else:
        raw = [str(part).strip().lower() for part in chain if str(part).strip()]
    known = {"trafilatura", "jsonld", "readability_stdlib", "dailymarrow_legacy"}
    result: list[str] = []
    for name in raw:
        if name == "rss_summary":
            continue
        if name in known and name not in result:
            result.append(name)
    result.append("rss_summary")
    return result


def _new_sidecar(url: str, feed_summary: str) -> dict:
    canonical = storage.canonicalize_url(url)
    sidecar_id = storage.article_sidecar_id(url)
    feed_value = (
        feed_summary
        if isinstance(feed_summary, str)
        else ("" if feed_summary is None else str(feed_summary))
    )
    return {
        "schema_version": 1,
        "id": sidecar_id,
        "canonical_url": canonical,
        "final_url": canonical,
        "title": "",
        "byline": "",
        "feed_summary": feed_value,
        "body_text": "",
        "body_html": "",
        "provenance": {
            "status": "error",
            "extractor": "rss_summary",
            "fallback_chain_tried": [],
            "http_status": None,
            "content_type": "",
            "fetched_at": storage.now_iso(),
            "word_count": 0,
            "char_count": 0,
            "paywall_detected": False,
            "robots_allowed": True,
            "attempts": 1,
            "next_retry_at": None,
            "last_error": None,
        },
    }


def _finish(
    sidecar: dict,
    selected: dict | None,
    meta: dict | None,
    *,
    status: str,
    extractor: str,
    tried: list[str],
    paywall_detected: bool = False,
    robots_allowed: bool = True,
    next_retry_at: str | None = None,
    last_error: str | None = None,
) -> dict:
    selected = selected or {}
    meta = meta or {}
    body_text = _normalize_body_text(selected.get("body_text") or "")
    body_html = selected.get("body_html") or ""
    if body_text and not body_html:
        body_html = _text_to_html(body_text)
    body_html = security.sanitize_article_html(body_html) if body_html else ""
    title_raw = selected.get("title") or meta.get("title") or ""
    byline_raw = selected.get("byline") or meta.get("byline") or ""
    title = _clean_title(str(title_raw))
    byline = _clean_inline_text(html_lib.unescape(str(byline_raw)))[:200]
    sidecar["title"] = title
    sidecar["byline"] = byline
    sidecar["body_text"] = body_text
    sidecar["body_html"] = body_html
    prov = sidecar["provenance"]
    prov["status"] = status
    prov["extractor"] = extractor
    prov["fallback_chain_tried"] = list(tried)
    prov["word_count"] = len(body_text.split())
    prov["char_count"] = len(body_text)
    prov["paywall_detected"] = bool(paywall_detected)
    prov["robots_allowed"] = bool(robots_allowed)
    prov["next_retry_at"] = next_retry_at
    prov["last_error"] = last_error
    return sidecar


def _run_extract(
    sidecar: dict,
    url: str,
    feed_summary: str,
    *,
    chain,
    timeout: float,
    max_bytes: int,
    allow_loopback: bool,
    fetcher,
    robots,
) -> dict:
    try:
        _validate_url_policy(url, allow_loopback, fetcher)
    except security.UnsafeURLError as exc:
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="blocked",
            extractor="rss_summary",
            tried=["rss_summary"],
            paywall_detected=False,
            robots_allowed=True,
            last_error=str(exc),
        )
    except security.FetchError as exc:
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="error",
            extractor="rss_summary",
            tried=["rss_summary"],
            next_retry_at=_next_retry_iso(),
            last_error=f"{type(exc).__name__}: {exc}",
        )

    if robots is not None:
        robots_cache = robots
    elif fetcher is not None:
        robots_cache = security.RobotsCache(
            fetcher=lambda _u: (404, b""),
            respect=config.RESPECT_ROBOTS_TXT,
            allow_loopback=allow_loopback,
        )
    else:
        robots_cache = security.RobotsCache(allow_loopback=allow_loopback)
    try:
        robots_allowed = bool(robots_cache.can_fetch(url))
    except Exception as exc:
        log.debug("robots check failed: %s", exc)
        robots_allowed = True
    if not robots_allowed:
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="blocked",
            extractor="rss_summary",
            tried=["rss_summary"],
            paywall_detected=False,
            robots_allowed=False,
            last_error="disallowed by robots.txt",
        )

    try:
        if fetcher is not None:
            try:
                result = fetcher(url, timeout=timeout, max_bytes=max_bytes)
            except TypeError as exc:
                if "unexpected keyword" not in str(exc):
                    raise
                result = fetcher(url)
        else:
            result = security.safe_fetch_url(
                url,
                timeout=timeout,
                max_bytes=max_bytes,
                allow_loopback=allow_loopback,
            )
    except security.UnsafeURLError as exc:
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="blocked",
            extractor="rss_summary",
            tried=["rss_summary"],
            last_error=str(exc),
        )
    except security.ContentTooLarge as exc:
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="degraded",
            extractor="rss_summary",
            tried=["rss_summary"],
            last_error=f"{type(exc).__name__}: {exc}",
        )
    except (security.FetchError, TimeoutError, OSError) as exc:
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="error",
            extractor="rss_summary",
            tried=["rss_summary"],
            next_retry_at=_next_retry_iso(),
            last_error=f"{type(exc).__name__}: {exc}",
        )
    except Exception as exc:
        log.debug("fetch failed unexpectedly: %s", exc)
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="error",
            extractor="rss_summary",
            tried=["rss_summary"],
            next_retry_at=_next_retry_iso(),
            last_error=f"{type(exc).__name__}: {exc}",
        )

    raw_status = getattr(result, "status", None)
    try:
        status_code = int(raw_status) if raw_status is not None else 0
    except (TypeError, ValueError):
        status_code = 0
    prov = sidecar["provenance"]
    prov["http_status"] = status_code if status_code else None
    final_url = getattr(result, "url", "") or url
    sidecar["final_url"] = str(final_url)
    content_type = _result_content_type(result)
    prov["content_type"] = content_type

    if status_code in (401, 451):
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="blocked",
            extractor="rss_summary",
            tried=["rss_summary"],
            last_error=f"HTTP {status_code}",
        )
    if status_code in (402, 403):
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="paywalled",
            extractor="rss_summary",
            tried=["rss_summary"],
            paywall_detected=True,
            last_error=f"HTTP {status_code}",
        )
    if status_code == 429 or status_code >= 500:
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="error",
            extractor="rss_summary",
            tried=["rss_summary"],
            next_retry_at=_next_retry_iso(),
            last_error=f"HTTP {status_code}",
        )
    if status_code and not (200 <= status_code < 300):
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="degraded",
            extractor="rss_summary",
            tried=["rss_summary"],
            last_error=f"HTTP {status_code}",
        )

    try:
        html_text = _result_text(result, content_type)
    except Exception as exc:
        log.debug("body decode failed: %s", exc)
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="degraded",
            extractor="rss_summary",
            tried=["rss_summary"],
            last_error=f"decode error: {exc}",
        )
    if not html_text or not html_text.strip():
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="degraded",
            extractor="rss_summary",
            tried=["rss_summary"],
        )
    ctype_lower = content_type.lower()
    if ctype_lower and not any(
        token in ctype_lower for token in ("html", "xhtml", "text/plain", "xml")
    ):
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            {},
            status="degraded",
            extractor="rss_summary",
            tried=["rss_summary"],
            last_error=f"unsupported content type: {content_type}",
        )

    meta = _extract_document_meta(html_text)
    base_url = str(final_url or url)

    if _jsonld_not_free(html_text):
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            meta,
            status="paywalled",
            extractor="rss_summary",
            tried=["rss_summary"],
            paywall_detected=True,
        )

    chain_names = _normalize_chain(chain)
    min_words = int(getattr(config, "ARTICLE_MIN_WORDS", 120) or 0)
    tried: list[str] = []
    candidates: list[tuple[str, dict]] = []
    accepted: tuple[str, dict] | None = None

    for name in chain_names:
        if name == "rss_summary":
            continue
        tried.append(name)
        try:
            if name == "jsonld":
                extracted = _extract_jsonld(html_text)
            elif name == "readability_stdlib":
                extracted = _extract_readability_stdlib(html_text, base_url)
            elif name == "dailymarrow_legacy":
                extracted = _extract_dailymarrow_legacy(html_text, base_url)
            elif name == "trafilatura":
                extracted = _extract_trafilatura(html_text, base_url)
            else:
                extracted = None
        except Exception as exc:
            log.debug("extractor %s failed: %s", name, exc)
            extracted = None
        if not extracted:
            continue
        body_text = _normalize_body_text(extracted.get("body_text") or "")
        if not body_text:
            continue
        extracted["body_text"] = body_text
        extracted["word_count"] = len(body_text.split())
        candidates.append((name, extracted))
        if len(body_text.split()) >= min_words:
            accepted = (name, extracted)
            break

    best_name = ""
    best_res: dict | None = None
    best_words = 0
    for name, candidate in candidates:
        words = len((candidate.get("body_text") or "").split())
        if words > best_words:
            best_name = name
            best_res = candidate
            best_words = words

    if _has_paywall_marker(html_text) and best_words < min_words:
        tried_paywall = [*tried, "rss_summary"] if "rss_summary" not in tried else tried
        return _finish(
            sidecar,
            _summary_result(feed_summary),
            meta,
            status="paywalled",
            extractor="rss_summary",
            tried=tried_paywall,
            paywall_detected=True,
        )

    if accepted is not None:
        accepted_name, accepted_res = accepted
        return _finish(
            sidecar,
            accepted_res,
            meta,
            status="ok",
            extractor=accepted_name,
            tried=tried,
        )

    if best_res is not None and not feed_summary.strip():
        return _finish(
            sidecar,
            best_res,
            meta,
            status="degraded",
            extractor=best_name,
            tried=tried,
        )

    tried_fallback = [*tried, "rss_summary"]
    return _finish(
        sidecar,
        _summary_result(feed_summary),
        meta,
        status="degraded",
        extractor="rss_summary",
        tried=tried_fallback,
    )


def extract_article(
    url,
    feed_summary: str = "",
    *,
    chain=None,
    timeout=None,
    max_bytes=None,
    allow_loopback: bool = False,
    fetcher=None,
    robots=None,
) -> dict:
    """Extract an article sidecar for ``url``.

    Never raises for a single article: all failure modes are mapped into
    provenance statuses and the RSS ``feed_summary`` is preserved verbatim.
    """
    url_text = url if isinstance(url, str) else ("" if url is None else str(url))
    feed_text = (
        feed_summary
        if isinstance(feed_summary, str)
        else ("" if feed_summary is None else str(feed_summary))
    )
    try:
        sidecar = _new_sidecar(url_text, feed_text)
    except Exception as exc:
        sidecar = {
            "schema_version": 1,
            "id": "",
            "canonical_url": url_text,
            "final_url": url_text,
            "title": "",
            "byline": "",
            "feed_summary": feed_text,
            "body_text": feed_text,
            "body_html": _text_to_html(_normalize_body_text(feed_text)),
            "provenance": {
                "status": "error",
                "extractor": "rss_summary",
                "fallback_chain_tried": ["rss_summary"],
                "http_status": None,
                "content_type": "",
                "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "word_count": len(feed_text.split()),
                "char_count": len(feed_text),
                "paywall_detected": False,
                "robots_allowed": True,
                "attempts": 1,
                "next_retry_at": _next_retry_iso(),
                "last_error": f"{type(exc).__name__}: {exc}",
            },
        }
        return sidecar
    try:
        timeout_value = float(
            config.EXTRACT_TIMEOUT_SECONDS if timeout is None else timeout
        )
        max_bytes_value = int(
            config.EXTRACT_MAX_BYTES if max_bytes is None else max_bytes
        )
        return _run_extract(
            sidecar,
            url_text,
            feed_text,
            chain=chain,
            timeout=timeout_value,
            max_bytes=max_bytes_value,
            allow_loopback=bool(allow_loopback),
            fetcher=fetcher,
            robots=robots,
        )
    except Exception as exc:
        log.debug("extract_article unexpected error for %s: %s", url_text, exc)
        return _finish(
            sidecar,
            _summary_result(feed_text),
            {},
            status="error",
            extractor="rss_summary",
            tried=["rss_summary"],
            next_retry_at=_next_retry_iso(),
            last_error=f"{type(exc).__name__}: {exc}",
        )
