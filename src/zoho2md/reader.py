"""Read a Zoho Notebook "ZNote" export.

Layout of the export (observed, not documented by Zoho)::

    Notebook_<date>.zip
      <user id>/
        <notebook id>/
          meta.json                 {"data_type": "NOTEBOOK", "name": ..., ...}
          <note id>.znote           POSIX tar: <note id>/Note.znel + attachments
          <stack id>/
            meta.json               {"data_type": "NOTEGROUP", ...}
            <note id>.znote

``Note.znel`` is XML (``<ZNote>``) with metadata and the note body as HTML in
``<ZContent>``. Attachments are referenced by ``<znresource relative-path=...>``.

The export is treated as untrusted input: nothing is extracted to disk, all
archive members are read into memory, and member names are never used as
output paths.
"""

from __future__ import annotations

import fnmatch
import io
import json
import tarfile
import zipfile
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path, PurePosixPath
import xml.etree.ElementTree as ET

from .model import Note, Notebook, Resource

DATE_FORMAT = "%Y-%m-%dT%H:%M:%S%z"


def parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), DATE_FORMAT)
    except ValueError:
        return None


class ExportSource:
    """Uniform read access to an export given as a ZIP file or an unpacked directory."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if self.path.is_dir():
            self._zip = None
            self._names = sorted(
                p.relative_to(self.path).as_posix() for p in self.path.rglob("*") if p.is_file()
            )
        elif zipfile.is_zipfile(self.path):
            self._zip = zipfile.ZipFile(self.path)
            self._names = sorted(n for n in self._zip.namelist() if not n.endswith("/"))
        else:
            raise ValueError(f"{self.path} is neither a directory nor a ZIP file")

    def names(self) -> list[str]:
        return self._names

    def read(self, name: str) -> bytes:
        if self._zip is not None:
            return self._zip.read(name)
        return (self.path / name).read_bytes()

    def close(self) -> None:
        if self._zip is not None:
            self._zip.close()

    def __enter__(self) -> "ExportSource":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class ZNoteExport:
    """A parsed export. Notebook metadata is read eagerly, notes lazily."""

    def __init__(self, path: str | Path):
        self.source = ExportSource(path)
        self.notebooks: dict[str, Notebook] = {}
        self.stacks: dict[str, dict] = {}  # stack id -> meta.json content
        self._note_files: dict[str, list[tuple[str, str | None]]] = {}  # notebook id -> [(member, stack id)]
        self._scan()

    def close(self) -> None:
        self.source.close()

    def __enter__(self) -> "ZNoteExport":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ scan

    def _scan(self) -> None:
        # Locate containers (notebooks, stacks) by their meta.json, independent of depth.
        containers: dict[PurePosixPath, tuple[str, str]] = {}  # dir -> (kind, id)
        for name in self.source.names():
            p = PurePosixPath(name)
            if p.name != "meta.json":
                continue
            try:
                meta = json.loads(self.source.read(name))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            kind = meta.get("data_type")
            if kind == "NOTEBOOK":
                nb_id = meta.get("notebook_id") or p.parent.name
                self.notebooks[nb_id] = Notebook(
                    id=nb_id,
                    name=meta.get("name") or nb_id,
                    created=parse_date(meta.get("created_date")),
                    modified=parse_date(meta.get("modified_date")),
                )
                containers[p.parent] = ("NOTEBOOK", nb_id)
            elif kind == "NOTEGROUP":
                st_id = meta.get("notegroup_id") or p.parent.name
                self.stacks[st_id] = meta
                containers[p.parent] = ("NOTEGROUP", st_id)

        for nb_id in self.notebooks:
            self._note_files[nb_id] = []
        for name in self.source.names():
            p = PurePosixPath(name)
            if p.suffix != ".znote":
                continue
            stack_id = None
            nb_id = None
            for parent in p.parents:
                kind, cid = containers.get(parent, (None, None))
                if kind == "NOTEGROUP" and stack_id is None and nb_id is None:
                    stack_id = cid
                elif kind == "NOTEBOOK":
                    nb_id = cid
                    break
            if nb_id is None:
                # Note outside any known notebook: attach to a synthetic one.
                nb_id = "_unfiled"
                if nb_id not in self.notebooks:
                    self.notebooks[nb_id] = Notebook(id=nb_id, name="Unfiled", created=None, modified=None)
                    self._note_files[nb_id] = []
            self._note_files[nb_id].append((name, stack_id))

    # ------------------------------------------------------------- selection

    def note_count(self, notebook_id: str) -> int:
        return len(self._note_files.get(notebook_id, []))

    def select(self, include: list[str] | None = None, exclude: list[str] | None = None) -> list[Notebook]:
        """Notebooks whose name (case-insensitive glob) or id matches ``include``
        (all if empty) and none of ``exclude``. Raises ValueError for include
        patterns that match nothing, to catch typos."""

        def matches(nb: Notebook, pattern: str) -> bool:
            return nb.id == pattern or fnmatch.fnmatch(nb.name.casefold(), pattern.casefold())

        notebooks = sorted(self.notebooks.values(), key=lambda nb: nb.name.casefold())
        if include:
            unmatched = [p for p in include if not any(matches(nb, p) for nb in notebooks)]
            if unmatched:
                names = ", ".join(repr(nb.name) for nb in notebooks)
                raise ValueError(f"no notebook matches {', '.join(map(repr, unmatched))}; available: {names}")
            notebooks = [nb for nb in notebooks if any(matches(nb, p) for p in include)]
        if exclude:
            notebooks = [nb for nb in notebooks if not any(matches(nb, p) for p in exclude)]
        return notebooks

    # ----------------------------------------------------------------- notes

    def iter_notes(self, notebook: Notebook) -> Iterator[Note]:
        for member, stack_id in self._note_files.get(notebook.id, []):
            yield self._read_note(member, notebook.id, stack_id)

    def _read_note(self, member: str, notebook_id: str, stack_id: str | None) -> Note:
        raw = self.source.read(member)
        znel: bytes | None = None
        resources: dict[str, Resource] = {}
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
            for info in tf.getmembers():
                if not info.isfile():
                    continue  # ignore links, devices, directories
                fh = tf.extractfile(info)
                if fh is None:
                    continue
                data = fh.read()
                base = PurePosixPath(info.name).name
                if base == "Note.znel":
                    znel = data
                else:
                    resources[base] = Resource(relative_path=base, data=data)
        if znel is None:
            raise ValueError(f"{member}: no Note.znel in archive")
        return parse_znel(znel, PurePosixPath(member).stem, notebook_id, stack_id, resources)


def parse_znel(
    data: bytes,
    note_id: str,
    notebook_id: str,
    stack_id: str | None = None,
    resources: dict[str, Resource] | None = None,
) -> Note:
    root = ET.fromstring(data)
    meta = root.find("ZMeta")

    def m(tag: str) -> str | None:
        return meta.findtext(tag) if meta is not None else None

    tags = [t.text.strip() for t in root.iterfind("ZTags/ZTag") if t.text and t.text.strip()]
    resources = resources or {}
    html = root.findtext("ZContent") or ""
    # Fill in MIME types from the references in the note body.
    for el in _iter_znresources(html):
        res = resources.get(el.get("relative-path", ""))
        if res is not None and el.get("type"):
            res.mime = el["type"]
    return Note(
        id=note_id,
        title=(m("ZTitle") or "").strip(),
        created=parse_date(m("ZCreatedDate")),
        modified=parse_date(m("ZModifiedDate")),
        note_type=(m("ZNoteType") or "note/mixed").strip(),
        color=(m("ZNoteColor") or "").strip() or None,
        tags=tags,
        html=html,
        reader_html=root.findtext("ZReaderContent"),
        resources=resources,
        notebook_id=notebook_id,
        stack_id=stack_id,
    )


def _iter_znresources(html: str):
    from bs4 import BeautifulSoup

    if "znresource" not in html:
        return []
    return BeautifulSoup(html, "html.parser").find_all("znresource")
