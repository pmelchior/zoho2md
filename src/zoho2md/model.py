"""Data model for a parsed Zoho Notebook export."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Resource:
    """An attachment stored inside a ``.znote`` archive."""

    relative_path: str  # name inside the archive, as referenced by <znresource relative-path>
    data: bytes
    mime: str | None = None


@dataclass
class Note:
    id: str
    title: str
    created: datetime | None
    modified: datetime | None
    note_type: str  # note/mixed, note/file, note/bookmark, ...
    color: str | None
    tags: list[str]
    html: str  # body of <ZContent>
    reader_html: str | None  # body of <ZReaderContent> (saved article for bookmark notes)
    resources: dict[str, Resource]
    notebook_id: str
    stack_id: str | None = None  # Zoho "note group" (stack) the note belongs to


@dataclass
class Notebook:
    id: str
    name: str
    created: datetime | None
    modified: datetime | None
    notes: list[Note] = field(default_factory=list)
