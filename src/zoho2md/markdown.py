"""Convert notes to Obsidian-flavoured Markdown."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import mimetypes
import os
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from markdownify import ATX, MarkdownConverter

from .model import Note, Notebook, Resource

# Formats Obsidian renders natively with ![[...]] embeds.
OBSIDIAN_EMBED_EXT = {
    "png", "jpg", "jpeg", "gif", "bmp", "svg", "webp", "avif",  # images
    "pdf",
    "mp3", "wav", "m4a", "ogg", "3gp", "flac", "webm",  # audio
    "mp4", "ogv", "mov", "mkv",  # video
}

_MAGIC = [
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"BM", "bmp"),
    (b"\x00\x00\x01\x00", "ico"),
    (b"%PDF-", "pdf"),
]

# Characters that are invalid in file names on common platforms or break Obsidian links.
_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|#^\[\]\x00-\x1f\x7f]')


def safe_filename(name: str, maxlen: int = 100, fallback: str = "Untitled") -> str:
    name = unicodedata.normalize("NFC", name)
    name = _BAD_NAME_CHARS.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip().lstrip(".").strip()
    if len(name) > maxlen:
        name = name[:maxlen].rstrip()
    return name or fallback


def guess_extension(res: Resource, fallback_name: str | None = None) -> str:
    """Pick a file extension from content sniffing, then MIME type, then names."""
    head = res.data[:12]
    for magic, ext in _MAGIC:
        if head.startswith(magic):
            return ext
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    for name in (fallback_name, res.relative_path):
        if name and "." in name:
            ext = name.rsplit(".", 1)[1].lower()
            if ext and ext not in {"file", "bin", "dat"} and len(ext) <= 5 and ext.isalnum():
                return ext
    if res.mime:
        ext = mimetypes.guess_extension(res.mime, strict=False)
        if ext:
            return {".jpe": "jpg", ".jpeg": "jpg"}.get(ext, ext.lstrip("."))
    return "bin"


def obsidian_tag(tag: str) -> str | None:
    """Obsidian tags allow letters, digits, _ - / and must not be purely numeric."""
    t = re.sub(r"\s+", "-", tag.strip().lstrip("#"))
    t = re.sub(r"[^\w\-/]", "", t)
    if not t:
        return None
    if t.isdigit():
        t = "_" + t
    return t


def _yaml_str(s: str) -> str:
    # JSON strings are valid YAML double-quoted scalars.
    return json.dumps(s, ensure_ascii=False)


def _yaml_datetime(dt: datetime | None) -> str | None:
    # Obsidian's datetime property type expects local wall-clock time without offset.
    return dt.strftime("%Y-%m-%dT%H:%M:%S") if dt else None


# ---------------------------------------------------------------- attachments


class AttachmentStore:
    """Writes attachments once (content-deduplicated) under globally unique names,
    so short Obsidian links like ``![[name.png]]`` are never ambiguous."""

    def __init__(self, out_root: Path, dir_name: str, per_notebook: bool):
        self.out_root = out_root
        self.dir_name = dir_name
        self.per_notebook = per_notebook
        self._by_hash: dict[str, Path] = {}
        self._used: set[str] = set()  # case-folded file names, global
        self.written = 0
        self.deduplicated = 0

    def _dir_for(self, notebook_dir: Path) -> Path:
        return (notebook_dir if self.per_notebook else self.out_root) / self.dir_name

    def _unique_name(self, stem: str, ext: str) -> str:
        candidate = f"{stem}.{ext}"
        n = 1
        while candidate.casefold() in self._used:
            n += 1
            candidate = f"{stem} {n}.{ext}"
        self._used.add(candidate.casefold())
        return candidate

    def store(self, data: bytes, stem: str, ext: str, notebook_dir: Path) -> Path:
        digest = hashlib.sha256(data).hexdigest()
        if digest in self._by_hash:
            self.deduplicated += 1
            return self._by_hash[digest]
        target_dir = self._dir_for(notebook_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / self._unique_name(safe_filename(stem, maxlen=80, fallback="attachment"), ext)
        path.write_bytes(data)
        self._by_hash[digest] = path
        self.written += 1
        return path


# ------------------------------------------------------------------ converter


@dataclass
class ConvertStats:
    notes: int = 0
    missing_resources: int = 0
    dropped_image_markers: int = 0
    warnings: list[str] = field(default_factory=list)
    empty_notes: list[str] = field(default_factory=list)
    by_notebook: Counter = field(default_factory=Counter)


class ZohoMarkdownConverter(MarkdownConverter):
    """markdownify converter that understands Zoho's custom tags.

    ``resolve`` maps a resource (or raw bytes for data: URIs) to the stored attachment
    path; ``link_for`` turns a stored path into the link text for the current note.
    """

    def __init__(
        self,
        resolve: Callable[[str], tuple[Path, str] | None],
        store_bytes: Callable[[bytes, str], tuple[Path, str]],
        link_for: Callable[[Path, str, bool, str | None, bool], str],
        stats: ConvertStats,
        **options,
    ):
        options.setdefault("heading_style", ATX)
        options.setdefault("bullets", "-")
        options.setdefault("escape_misc", False)
        options.setdefault("strong_em_symbol", "*")
        # Collapse source line breaks like a browser does (wrap without a width does not re-wrap).
        options.setdefault("wrap", True)
        options.setdefault("wrap_width", None)
        super().__init__(**options)
        self.resolve = resolve
        self.store_bytes = store_bytes
        self.link_for = link_for
        self.stats = stats

    # <znresource relative-path="x.png" type="image/png" width=".." height=".."/>
    def convert_znresource(self, el, text, parent_tags):
        rel = el.get("relative-path", "")
        resolved = self.resolve(rel)
        if resolved is None:
            self.stats.missing_resources += 1
            return ""
        path, ext = resolved
        is_image = ext in {"png", "jpg", "jpeg", "gif", "bmp", "svg", "webp", "avif", "ico"}
        width = el.get("width") if is_image else None
        in_table = bool({"td", "th"} & parent_tags)
        return self.link_for(path, ext, True, width if (width or "").isdigit() else None, in_table)

    # Images that Zoho could not save during web clipping: no data in the export.
    def convert_zimagemarker(self, el, text, parent_tags):
        self.stats.dropped_image_markers += 1
        return ""

    def convert_checkbox(self, el, text, parent_tags):
        mark = "x" if el.get("checked", "").lower() == "true" else " "
        text = text.strip()
        if "_inline" in parent_tags:
            return f"[{mark}] {text}"
        return f"\n- [{mark}] {text}\n"

    # Obsidian has no definition-list syntax, and markdownify's indented ":   " form
    # turns nested blocks into code blocks there. Use bold terms and plain paragraphs.
    def convert_dl(self, el, text, parent_tags):
        return text if "_inline" in parent_tags else f"\n\n{text.strip()}\n\n"

    def convert_dt(self, el, text, parent_tags):
        text = text.strip()
        if not text or "_inline" in parent_tags:
            return text
        if "\n" not in text and not text.startswith("**"):
            text = f"**{text}**"  # only bold single-line terms; bold can't span blocks
        return f"\n\n{text}\n\n"

    def convert_dd(self, el, text, parent_tags):
        text = text.strip()
        return text if "_inline" in parent_tags else f"\n\n{text}\n\n"

    def convert_a(self, el, text, parent_tags):
        href = (el.get("href") or "").strip()
        if not text.strip() and href.startswith(("http://", "https://")):
            return f"<{href}>"
        return super().convert_a(el, text, parent_tags)

    def convert_img(self, el, text, parent_tags):
        src = (el.get("src") or "").strip()
        alt = (el.get("alt") or "").strip()
        if src.startswith("data:"):
            stored = self._store_data_uri(src)
            if stored is None:
                return alt
            path, ext = stored
            return self.link_for(path, ext, True, None, bool({"td", "th"} & parent_tags))
        if not src:
            return alt
        alt = alt.replace("[", "(").replace("]", ")")
        return f"![{alt}]({src})"

    def _store_data_uri(self, src: str) -> tuple[Path, str] | None:
        m = re.match(r"data:([\w/+.-]*)(;base64)?,(.*)", src, re.S)
        if not m or not m.group(2):
            return None
        try:
            data = base64.b64decode(m.group(3), validate=False)
        except (binascii.Error, ValueError):
            return None
        return self.store_bytes(data, m.group(1) or "")


def tidy_markdown(md: str) -> str:
    md = md.replace("\xa0", " ")
    lines = [ln.rstrip() if not ln.strip() else ln for ln in md.split("\n")]
    md = "\n".join(lines)
    # Join task items that are separated only by blank lines into a tight list.
    md = re.sub(r"(^- \[[ x]\] .*)\n\n+(?=- \[[ x]\] )", r"\1\n", md, flags=re.M)
    md = re.sub(r"(^- \[[ x]\] .*)\n\n+(?=- \[[ x]\] )", r"\1\n", md, flags=re.M)
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip() + "\n"


def primary_url(html: str) -> str | None:
    m = re.search(r"""<a\b[^>]*\bhref\s*=\s*["'](https?://[^"']+)["']""", html, re.I)
    return m.group(1) if m else None


# --------------------------------------------------------------------- writer


@dataclass
class MarkdownOptions:
    link_style: str = "wikilink"  # or "markdown"
    attachments_dir: str = "attachments"
    attachments_per_notebook: bool = False
    include_reader_content: bool = True


class ObsidianWriter:
    def __init__(self, out_root: Path, options: MarkdownOptions | None = None):
        self.out_root = out_root
        self.opts = options or MarkdownOptions()
        self.attachments = AttachmentStore(out_root, self.opts.attachments_dir, self.opts.attachments_per_notebook)
        self.stats = ConvertStats()
        self._used_notebook_dirs: set[str] = set()
        self._used_note_names: dict[Path, set[str]] = {}

    # -- paths

    def notebook_dir(self, notebook: Notebook) -> Path:
        name = safe_filename(notebook.name, fallback=notebook.id)
        candidate, n = name, 1
        while candidate.casefold() in self._used_notebook_dirs or candidate.casefold() == self.opts.attachments_dir.casefold():
            n += 1
            candidate = f"{name} {n}"
        self._used_notebook_dirs.add(candidate.casefold())
        return self.out_root / candidate

    def _note_path(self, folder: Path, title: str) -> Path:
        used = self._used_note_names.setdefault(folder, set())
        stem = safe_filename(title)
        candidate, n = stem, 1
        while candidate.casefold() in used:
            n += 1
            candidate = f"{stem} {n}"
        used.add(candidate.casefold())
        return folder / f"{candidate}.md"

    # -- links

    def _link(self, note_path: Path, target: Path, ext: str, embed: bool, width: str | None, in_table: bool) -> str:
        bang = "!" if embed and (ext in OBSIDIAN_EMBED_EXT or ext == "ico") else ""
        # Obsidian's ![[...]] does not render .ico, but a Markdown image (an <img> tag) does.
        use_markdown = self.opts.link_style == "markdown" or ext == "ico"
        if not use_markdown:
            sep = "\\|" if in_table else "|"
            size = f"{sep}{width}" if width else ""
            return f"{bang}[[{target.name}{size}]]"
        rel = os.path.relpath(target, note_path.parent).replace(os.sep, "/")
        size = f"|{width}" if width else ""
        if in_table and size:
            size = "\\" + size
        label = "" if bang else target.name
        return f"{bang}[{label}{size}]({quote(rel)})"

    # -- notes

    def write_notebook(self, notebook: Notebook, notes) -> int:
        folder = self.notebook_dir(notebook)
        count = 0
        for note in notes:
            folder.mkdir(parents=True, exist_ok=True)
            self.write_note(note, notebook, folder)
            count += 1
        self.stats.by_notebook[notebook.name] += count
        return count

    def write_note(self, note: Note, notebook: Notebook, folder: Path) -> Path:
        title = note.title or "Untitled"
        note_path = self._note_path(folder, title)
        image_counter = [0]
        file_note = note.note_type == "note/file"

        def store_resource(res: Resource) -> tuple[Path, str]:
            ext = guess_extension(res, note.title if file_note else None)
            if file_note:
                stem = note.title.rsplit(".", 1)[0] if note.title.lower().endswith("." + ext) else note.title
            else:
                image_counter[0] += 1
                stem = f"{title} {image_counter[0]}"
            return self.attachments.store(res.data, stem or "attachment", ext, folder), ext

        def resolve(rel: str):
            res = note.resources.get(rel)
            if res is None:
                self.stats.warnings.append(f"{notebook.name}/{title}: missing attachment {rel}")
                return None
            return store_resource(res)

        def store_bytes(data: bytes, mime: str):
            return store_resource(Resource(relative_path="", data=data, mime=mime or None))

        def link_for(target: Path, ext: str, embed: bool, width: str | None, in_table: bool) -> str:
            return self._link(note_path, target, ext, embed, width, in_table)

        conv = ZohoMarkdownConverter(resolve, store_bytes, link_for, self.stats)
        body = conv.convert(note.html)
        source = None
        if note.note_type == "note/bookmark":
            source = primary_url(note.html)
            if source:
                if body.strip() in (f"<{source}>", source):
                    body = ""  # the body is only the bare link
                body = f"[{_md_link_text(title)}]({source})\n\n{body}"
        if self.opts.include_reader_content and note.reader_html and note.reader_html.strip():
            reader = conv.convert(note.reader_html)
            if reader.strip():
                body = f"{body}\n\n---\n\n{reader}"

        body = tidy_markdown(body)
        if not body.strip():
            self.stats.empty_notes.append(f"{notebook.name}/{note_path.name}")
        text = self._frontmatter(note, notebook, source) + body
        note_path.write_text(text, encoding="utf-8")
        if note.modified:
            ts = note.modified.timestamp()
            os.utime(note_path, (ts, ts))
        self.stats.notes += 1
        return note_path

    def _frontmatter(self, note: Note, notebook: Notebook, source: str | None) -> str:
        lines = ["---", f"title: {_yaml_str(note.title or 'Untitled')}"]
        for key, dt in (("created", note.created), ("modified", note.modified)):
            v = _yaml_datetime(dt)
            if v:
                lines.append(f"{key}: {v}")
        tags = [t for t in (obsidian_tag(t) for t in note.tags) if t]
        if tags:
            lines.append("tags:")
            lines.extend(f"  - {_yaml_str(t)}" for t in dict.fromkeys(tags))
        if source:
            lines.append(f"source: {_yaml_str(source)}")
        lines.append(f"zoho_notebook: {_yaml_str(notebook.name)}")
        lines.append(f"zoho_type: {note.note_type}")
        if note.stack_id:
            lines.append(f"zoho_stack: {note.stack_id}")
        lines.append(f"zoho_id: {note.id}")
        lines.append("---")
        return "\n".join(lines) + "\n\n"


def _md_link_text(s: str) -> str:
    return s.replace("[", "\\[").replace("]", "\\]")
