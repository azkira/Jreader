# Jreader

A JSON viewer built with tkinter. It reads a file from disk, renders the tree in a window, and lets you search, expand, and collapse nodes. Standard library only — no PyPI packages.

## Requirements

Python 3.13+ on Windows (uses tkinter, which ships with the standard installer).

## Usage

Open the GUI (no file loads until you pick one):

```
python -m Jreader
```

Or open a file directly:

```
python -m Jreader data.json
```

You can also import it:

```python
from Jreader import JsonDocument, JsonViewer

doc = JsonDocument.from_file("data.json")
viewer = JsonViewer("data.json").mainloop()
```

### In the window

- **Open JSON…** — pick a file to load
- **Expand all / Collapse all** — toggle every branch
- **Search** — filter by key or value; Enter applies, **Clear** resets
- Click a triangle or double-click a row to expand/collapse a node
- Large files are parsed lazily, so big documents don't block the window

## Layout

```
Jreader/
  __init__.py    package exports
  __main__.py    entry point (python -m Jreader [file])
  models.py      parsing and the node tree
  viewer.py      the tkinter window
  diff.py        (empty, placeholder)
  storage.py     (empty, placeholder)
```