# zoho2md

Convert a **Zoho Notebook** export to **Obsidian Markdown**, and extract the URLs in your notes into a **bookmark file** that any browser can import.

## Getting the export

Zoho can only export all notebooks at once. In the Zoho Notebook web app (notebook.zoho.com), open Settings → *Export / Download all your Notebook Data* and choose **ZNote**. Zoho emails you a download link. Pick individual notebooks afterwards with `--notebook`.

## Usage

```sh
uv run zoho2md list sources/Notebook_*.zip

# All notebooks into a folder in your vault
uv run zoho2md convert sources/Notebook_*.zip -o ~/Vault/Zoho

# Only some notebooks (name, case-insensitive glob, or id; repeatable)
uv run zoho2md convert sources/Notebook_*.zip -o ~/Vault/Zoho -n Research -n 'Rec*' -x Archive

# Bookmarks: one per note (its first link, named after the note), with a folder per notebook
uv run zoho2md bookmarks sources/Notebook_*.zip -o bookmarks.html -n Bookmarks
```

The source can be the ZIP itself or an unpacked copy of it.

### `convert` options

| Option | Effect |
|---|---|
| `--link-style wikilink\|markdown` | `![[img.png\|150]]` (default) or `![\|150](attachments/img.png)` |
| `--attachments-dir NAME` | attachment folder name (default `attachments`) |
| `--attachments-per-notebook` | `<notebook>/attachments/` instead of one shared folder |
| `--no-reader-content` | drop the saved article text Zoho stores with bookmark cards |
| `--force` | write into a non-empty output folder (overwrites same-named files) |

### `bookmarks` options

| Option | Effect |
|---|---|
| `--mode primary\|all` | one bookmark per note (default), or every link in every note |
| `--flat` | no folder per notebook |
| `--root-folder NAME` | enclosing folder (default `Zoho Notebook`; `''` for none) |
| `--keep-tracking` | keep `utm_*`, `fbclid`, … parameters (stripped by default) |
| `--no-dedupe` | keep duplicate URLs (by default, `http`/`https`, `www.` and trailing-slash variants count as one) |

The output is a Netscape bookmark HTML file. Chrome, Firefox, Safari, Edge, Raindrop and Pinboard all import it. Zoho tags go into the `TAGS` attribute, which Firefox uses.

## What the conversion does

- **One folder per notebook, one `.md` per note**, named after the note title. Characters that are invalid in file names or break Obsidian links are replaced, and duplicate titles get ` 2`, ` 3`, ….
- **Front matter:**
  - `title`, plus `created` and `modified` as Zoho's local wall-clock time, so Obsidian recognizes them as datetimes.
  - `tags`: Zoho tags adjusted to fit Obsidian's tag rules.
  - `source` for bookmark cards.
  - `zoho_notebook`, `zoho_type`, `zoho_stack` (the stack, if the note is in one) and `zoho_id`.
  - The file's modification time is set to the note's modified date.
- **Attachments** (images, PDFs, files) are copied into the vault:
  - Names follow the note title, and are unique across the vault so short `![[name]]` links always resolve.
  - Identical files are stored once.
  - The file type is detected from the content. Zoho labels some favicons `image/png` when they are really `.ico`. Those get a Markdown-style image link, because Obsidian's `![[…]]` can't display `.ico`.
- **Images that point to the web** stay as links to the web.
- **Checklists** become Obsidian task lists (`- [x]`, `- [ ]`).

## Known limitations of the source data

- Some notes are empty in the export, and `convert` lists them.
- Old web clips (imported from Evernote) contain placeholders (`<zimagemarker>`) for images that were never saved. These are dropped and counted.
- In some old clipped pages, spaces are missing between lines (e.g. `calibrationis`). The damage is already in Zoho's stored HTML.

## Development

```sh
uv run pytest
```

The tests build a small synthetic export (`tests/conftest.py`), so no private data is needed.

### Export format notes

Zoho doesn't document this format. The following was observed in a 2026 export:

```
Notebook_<date>.zip
  <user id>/<notebook id>/meta.json             {"data_type": "NOTEBOOK", "name": ...}
  <user id>/<notebook id>/<note id>.znote       POSIX tar: <note id>/Note.znel + attachments
  <user id>/<notebook id>/<stack id>/meta.json  {"data_type": "NOTEGROUP", ...}
```

- `Note.znel` is XML: `<ZNote><ZMeta>…</ZMeta><ZContent>HTML</ZContent><ZReaderContent>…</ZReaderContent><ZTags>…</ZTags></ZNote>`.
- The HTML in `ZContent` can be stored as CDATA or as escaped text.
- Zoho-specific tags:
  - `<znresource relative-path type width height>` references an attachment.
  - `<checkbox checked>` is a checklist item.
  - `<zimagemarker>` is an image that was never saved.
- Note types: `note/mixed`, `note/file`, `note/bookmark`.
