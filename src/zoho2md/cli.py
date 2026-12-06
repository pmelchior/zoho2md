"""Command-line interface: ``zoho2md list|convert|bookmarks``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .bookmarks import collect, render_netscape
from .markdown import MarkdownOptions, ObsidianWriter
from .reader import ZNoteExport


def _add_source_and_filter(p: argparse.ArgumentParser) -> None:
    p.add_argument("source", type=Path, help="ZNote export: the .zip from Zoho, or its unpacked directory")
    p.add_argument(
        "-n", "--notebook", action="append", default=[], metavar="NAME",
        help="only this notebook (name, case-insensitive glob like 'Re*', or id); repeatable",
    )
    p.add_argument(
        "-x", "--exclude-notebook", action="append", default=[], metavar="NAME",
        help="skip this notebook (same matching as --notebook); repeatable",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zoho2md",
        description="Convert a Zoho Notebook ZNote export to Obsidian Markdown and browser bookmarks.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("list", help="list notebooks in the export")
    p.add_argument("source", type=Path, help="ZNote export (.zip or directory)")

    p = sub.add_parser("convert", help="write notes as Markdown files (one folder per notebook)")
    _add_source_and_filter(p)
    p.add_argument("-o", "--output", type=Path, required=True, help="output folder, e.g. inside your Obsidian vault")
    p.add_argument(
        "--link-style", choices=["wikilink", "markdown"], default="wikilink",
        help="attachment links: Obsidian ![[name]] (default) or standard ![](path)",
    )
    p.add_argument("--attachments-dir", default="attachments", help="folder name for attachments (default: attachments)")
    p.add_argument(
        "--attachments-per-notebook", action="store_true",
        help="put attachments in <notebook>/<attachments-dir> instead of one folder at the output root",
    )
    p.add_argument(
        "--no-reader-content", action="store_true",
        help="omit the saved article text that Zoho stores with bookmark notes",
    )
    p.add_argument("--force", action="store_true", help="write into a non-empty output folder (overwrites same-named files)")

    p = sub.add_parser("bookmarks", help="extract URLs into a bookmark file for browser import")
    _add_source_and_filter(p)
    p.add_argument("-o", "--output", type=Path, required=True, help="bookmark file to write, e.g. bookmarks.html")
    p.add_argument(
        "--mode", choices=["primary", "all"], default="primary",
        help="primary: one bookmark per note (its first link, titled by the note); all: every link in every note",
    )
    p.add_argument("--flat", action="store_true", help="no folder per notebook")
    p.add_argument("--root-folder", default="Zoho Notebook", help="name of the enclosing folder ('' for none)")
    p.add_argument("--keep-tracking", action="store_true", help="keep utm_* and similar tracking parameters")
    p.add_argument("--no-dedupe", action="store_true", help="keep duplicate URLs")
    p.add_argument("--force", action="store_true", help="overwrite an existing output file")
    return parser


def cmd_list(args) -> int:
    with ZNoteExport(args.source) as export:
        notebooks = export.select()
        width = max((len(nb.name) for nb in notebooks), default=4)
        print(f"{'NOTEBOOK'.ljust(width)}  {'NOTES':>5}  CREATED     ID")
        for nb in notebooks:
            created = nb.created.strftime("%Y-%m-%d") if nb.created else "".ljust(10)
            print(f"{nb.name.ljust(width)}  {export.note_count(nb.id):>5}  {created}  {nb.id}")
        print(f"\n{len(notebooks)} notebooks, {sum(export.note_count(nb.id) for nb in notebooks)} notes")
    return 0


def cmd_convert(args) -> int:
    out: Path = args.output
    if out.exists() and not out.is_dir():
        raise SystemExit(f"error: {out} exists and is not a folder")
    if out.is_dir() and any(out.iterdir()) and not args.force:
        raise SystemExit(f"error: {out} is not empty (use --force to write into it anyway)")
    opts = MarkdownOptions(
        link_style=args.link_style,
        attachments_dir=args.attachments_dir,
        attachments_per_notebook=args.attachments_per_notebook,
        include_reader_content=not args.no_reader_content,
    )
    with ZNoteExport(args.source) as export:
        notebooks = export.select(args.notebook, args.exclude_notebook)
        out.mkdir(parents=True, exist_ok=True)
        writer = ObsidianWriter(out, opts)
        for nb in notebooks:
            n = writer.write_notebook(nb, export.iter_notes(nb))
            print(f"  {nb.name}: {n} notes", file=sys.stderr)
    s, a = writer.stats, writer.attachments
    print(
        f"Wrote {s.notes} notes from {len(notebooks)} notebooks to {out}; "
        f"{a.written} attachments ({a.deduplicated} duplicates reused).",
        file=sys.stderr,
    )
    if s.missing_resources:
        print(f"warning: {s.missing_resources} referenced attachments were missing from the export", file=sys.stderr)
        for w in s.warnings[:10]:
            print(f"  {w}", file=sys.stderr)
    if s.empty_notes:
        print(f"note: {len(s.empty_notes)} notes have no content in the export:", file=sys.stderr)
        for name in s.empty_notes:
            print(f"  {name}", file=sys.stderr)
    if s.dropped_image_markers:
        print(
            f"note: dropped {s.dropped_image_markers} placeholders for web-clip images that Zoho never saved",
            file=sys.stderr,
        )
    return 0


def cmd_bookmarks(args) -> int:
    out: Path = args.output
    if out.exists() and not args.force:
        raise SystemExit(f"error: {out} exists (use --force to overwrite)")
    with ZNoteExport(args.source) as export:
        notebooks = export.select(args.notebook, args.exclude_notebook)
        folders, stats = collect(
            ((nb, export.iter_notes(nb)) for nb in notebooks),
            mode=args.mode,
            remove_tracking=not args.keep_tracking,
            dedupe=not args.no_dedupe,
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_netscape(folders, args.root_folder or None, args.flat), encoding="utf-8")
    print(
        f"Wrote {stats.bookmarks} bookmarks from {stats.notes} notes to {out} "
        f"({stats.duplicates} duplicates dropped, {stats.notes_without_links} notes without links).",
        file=sys.stderr,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return {"list": cmd_list, "convert": cmd_convert, "bookmarks": cmd_bookmarks}[args.command](args)
    except ValueError as e:
        raise SystemExit(f"error: {e}")
