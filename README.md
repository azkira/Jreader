# Jreader

A JSON viewer built with tkinter: open files, paste JSON, diff two documents, and save documents to SQLite for later comparison. Standard library only — no PyPI packages.

## Requirements

Python 3.13+ (uses tkinter, which ships with the standard installer).

## Usage

Open the GUI:

```
python -m Jreader
```

Or open a file directly:

```
python -m Jreader data.json
```

### In the window

Three tabs:

**Tree** — the loaded document as a tree.
- **Open JSON…** — load a file from disk
- **Paste JSON** (or `Ctrl+V`) — paste JSON or JSONL text; optionally check **Save to SQLite** to keep it
- **Expand all / Collapse all** — toggle every branch
- **Search** — filter by key or value; Enter applies, **Clear** resets
- **Ctrl+C** — copy the selected node (`key: value`) to the clipboard
- **Readable View** — a pane below the tree shows the selected node pretty-printed (preferring `code`/`content`/`body`/`message`/`text` keys); **Copy value only** copies its value without the key

**Diff** — two comparison modes:
- **Compare Saved Data** — pick any two saved documents from the dropdowns (Left/Right) and compare them node by node
- **Compare Between .txt Files** — pick two `.txt` files for a line-level diff (via `difflib`)
- **Ctrl+C** — copy the selected diff row

**Saved** — documents saved to the SQLite database.
- **Open selected / Compare with current / Delete selected / Refresh**
- **Purge all data** — delete every saved document and shrink the database file

Saved documents are stored in `~/.jreader/history.db` (table `pasted_json`): up to 200 items, 5 MB each.

## Layout

```
Jreader/
  __init__.py    package exports
  __main__.py    entry point (python -m Jreader [file])
  models.py      parsing and the node tree
  viewer.py      the tkinter window
  diff.py        node-level diff between two documents
  storage.py     SQLite persistence
```