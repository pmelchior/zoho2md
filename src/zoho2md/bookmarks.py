"""Extract URLs from notes and write them as a Netscape bookmark file.

The Netscape bookmark HTML format is imported by Chrome, Firefox, Safari, Edge,
and services such as Raindrop or Pinboard.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup, NavigableString

from .model import Note, Notebook

_BARE_URL = re.compile(r"https?://[^\s<>\"'\]\)]+", re.I)
_TRACKING_PARAMS = re.compile(r"^(utm_\w+|fbclid|gclid|dclid|msclkid|mc_cid|mc_eid|_hsenc|_hsmi|igshid|yclid)$", re.I)


@dataclass
class Bookmark:
    url: str
    title: str
    added: datetime | None
    modified: datetime | None
    tags: list[str] = field(default_factory=list)


@dataclass
class Folder:
    name: str
    added: datetime | None = None
    bookmarks: list[Bookmark] = field(default_factory=list)


def strip_tracking(url: str) -> str:
    parts = urlsplit(url)
    if not parts.query:
        return url
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING_PARAMS.match(k)]
    return urlunsplit(parts._replace(query=urlencode(query, doseq=True)))


def dedupe_key(url: str) -> str:
    """Key under which http/https, www./no-www and trailing-slash variants coincide."""
    parts = urlsplit(url)
    host = parts.netloc.lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    return f"{host}{path}?{parts.query}#{parts.fragment}"


def _clean(url: str) -> str:
    return url.strip().rstrip(".,;:!?")


def extract_links(note: Note) -> list[tuple[str, str]]:
    """All (url, anchor text) pairs in a note body, in document order.
    Includes bare URLs in text. Only http(s) URLs."""
    if not note.html:
        return []
    soup = BeautifulSoup(note.html, "html.parser")
    links: list[tuple[str, str]] = []
    for node in soup.descendants:
        if getattr(node, "name", None) == "a":
            href = _clean(node.get("href") or "")
            if href.lower().startswith(("http://", "https://")):
                links.append((href, " ".join(node.get_text(" ").split())))
        elif isinstance(node, NavigableString) and node.find_parent("a") is None:
            for m in _BARE_URL.finditer(str(node)):
                links.append((_clean(m.group(0)), ""))
    return links


def bookmarks_for_note(note: Note, mode: str) -> list[Bookmark]:
    links = extract_links(note)
    if not links:
        return []
    title = note.title.strip()
    if mode == "primary":
        url, text = links[0]
        return [Bookmark(url, title or text or url, note.created, note.modified, list(note.tags))]
    out = []
    for url, text in links:
        label = text if text and text != url else (title if len(links) == 1 and title else text or url)
        out.append(Bookmark(url, label, note.created, note.modified, list(note.tags)))
    return out


@dataclass
class BookmarkStats:
    notes: int = 0
    notes_without_links: int = 0
    bookmarks: int = 0
    duplicates: int = 0


def collect(
    notebooks_with_notes,
    mode: str = "primary",
    remove_tracking: bool = True,
    dedupe: bool = True,
) -> tuple[list[Folder], BookmarkStats]:
    """``notebooks_with_notes``: iterable of (Notebook, iterable of Note)."""
    stats = BookmarkStats()
    seen: set[str] = set()
    folders: list[Folder] = []
    for notebook, notes in notebooks_with_notes:
        folder = Folder(notebook.name, notebook.created)
        candidates: list[Bookmark] = []
        for note in notes:
            stats.notes += 1
            bms = bookmarks_for_note(note, mode)
            if not bms:
                stats.notes_without_links += 1
            candidates.extend(bms)
        candidates.sort(key=lambda b: (b.added is None, b.added.timestamp() if b.added else 0))
        for bm in candidates:
            if remove_tracking:
                bm.url = strip_tracking(bm.url)
            if dedupe:
                key = dedupe_key(bm.url)
                if key in seen:
                    stats.duplicates += 1
                    continue
                seen.add(key)
            folder.bookmarks.append(bm)
        stats.bookmarks += len(folder.bookmarks)
        if folder.bookmarks:
            folders.append(folder)
    return folders, stats


def _ts(dt: datetime | None) -> str:
    return str(int(dt.timestamp())) if dt else ""


def _attrs(**kw) -> str:
    return "".join(f' {k.upper()}="{html.escape(v, quote=True)}"' for k, v in kw.items() if v)


def render_netscape(folders: list[Folder], root_folder: str | None = "Zoho Notebook", flat: bool = False) -> str:
    out = [
        "<!DOCTYPE NETSCAPE-Bookmark-file-1>",
        "<!-- This is an automatically generated file. -->",
        '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
        "<TITLE>Bookmarks</TITLE>",
        "<H1>Bookmarks</H1>",
        "<DL><p>",
    ]
    indent = 1

    def line(s: str) -> None:
        out.append("    " * indent + s)

    def bookmark(bm: Bookmark) -> None:
        a = _attrs(href=bm.url, add_date=_ts(bm.added), last_modified=_ts(bm.modified), tags=",".join(bm.tags))
        line(f"<DT><A{a}>{html.escape(bm.title, quote=False)}</A>")

    def open_folder(name: str, added: datetime | None) -> None:
        nonlocal indent
        line(f"<DT><H3{_attrs(add_date=_ts(added))}>{html.escape(name, quote=False)}</H3>")
        line("<DL><p>")
        indent += 1

    def close_folder() -> None:
        nonlocal indent
        indent -= 1
        line("</DL><p>")

    if root_folder:
        open_folder(root_folder, None)
    for folder in folders:
        if not flat:
            open_folder(folder.name, folder.added)
        for bm in folder.bookmarks:
            bookmark(bm)
        if not flat:
            close_folder()
    if root_folder:
        close_folder()
    out.append("</DL><p>")
    return "\n".join(out) + "\n"
