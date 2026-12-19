import os
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .models import DocumentLoadError, JsonDocument, JsonNode, MAX_COPY_CHARS, _sanitize_display

_PLACEHOLDER_TAG = "__lazy__"
_MAX_EXPAND_NODES = 10_000


class JsonViewer(tk.Tk):
    def __init__(self, path=None):
        super().__init__()
        self.title("Jreader")
        self.geometry("980x620")
        self.minsize(640, 400)
        self.doc = JsonDocument()
        self._nodes = {}
        self._load_gen = 0
        self._build_ui()
        if path:
            self.load(path)

    def _build_ui(self):
        bar = ttk.Frame(self, padding=(8, 6))
        bar.pack(fill="x")
        ttk.Button(bar, text="Open JSON…", command=self.open_file).pack(side="left")
        ttk.Button(bar, text="Expand all", command=lambda: self._set_open(True)).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Collapse all", command=lambda: self._set_open(False)).pack(side="left", padx=(6, 0))
        ttk.Label(bar, text="Search").pack(side="left", padx=(14, 4))
        self.query = tk.StringVar()
        entry = ttk.Entry(bar, textvariable=self.query, width=30)
        entry.pack(side="left")
        entry.bind("<Return>", lambda _e: self.render())
        ttk.Button(bar, text="Clear", command=self._clear_search).pack(side="left", padx=(6, 0))

        self.status = ttk.Label(self, text="No file loaded", anchor="w", padding=(8, 4), relief="sunken")
        self.status.pack(side="bottom", fill="x")

        wrap = ttk.Frame(self)
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(wrap, columns=("value", "type"), show="tree headings", selectmode="browse")
        for col, text, width in (("#0", "Key", 280), ("value", "Value", 560), ("type", "Type", 90)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="w")

        ysb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        xsb = ttk.Scrollbar(wrap, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)

        for tag, color in (("string", "#0a7a2f"), ("number", "#1a5fb4"), ("bool", "#a35a00"), ("null", "#888888")):
            self.tree.tag_configure(tag, foreground=color)

        self.tree.bind("<<TreeviewOpen>>", self._on_expand)
        self.tree.bind("<Control-c>", self._copy_selected)
        self.bind("<Control-o>", lambda _e: self.open_file())

    def open_file(self):
        path = filedialog.askopenfilename(
            title="Open JSON file",
            filetypes=[("JSON files", "*.json *.jsonl *.geojson"), ("All files", "*.*")],
        )
        if path:
            self.load(path)

    def load(self, path):
        self._load_gen += 1
        gen = self._load_gen
        self.status.config(text=f"Loading {os.path.basename(path)}…")

        def worker():
            try:
                doc = JsonDocument.from_file(path)
            except DocumentLoadError as e:
                self.after(0, lambda err=e: self._on_load_error(gen, err))
                return
            self.after(0, lambda d=doc: self._on_load_success(gen, d))

        threading.Thread(target=worker, daemon=True).start()

    def _on_load_success(self, gen, doc):
        if gen == self._load_gen:
            self._apply_document(doc)

    def _on_load_error(self, gen, err):
        if gen != self._load_gen:
            return
        self.status.config(text="Load failed")
        messagebox.showerror(err.title, str(err))

    def load_data(self, data, label="<memory>"):
        self._load_gen += 1
        self._apply_document(JsonDocument(data, label))

    def _apply_document(self, doc):
        self.doc = doc
        self.title(f"Jreader — {doc.name if doc.path else '<memory>'}")
        self.query.set("")
        self.render()

    def render(self):
        self.tree.delete(*self.tree.get_children())
        self._nodes.clear()
        if not self.doc.is_loaded:
            return

        q = self.query.get().strip().lower()
        root_node = self.doc.root_node
        root_id = self.tree.insert("", "end", text=_sanitize_display(root_node.key), values=("", ""), open=True)
        self._nodes[root_id] = root_node

        if root_node.is_container:
            if q:
                inserted = 0
                for child in root_node.children():
                    filtered = child.filter(q)
                    if filtered is not None:
                        inserted += self._insert_filtered(root_id, filtered)
            else:
                inserted = sum(self._insert_lazy(root_id, child) for child in root_node.children())
        else:
            leaf = JsonNode("value", root_node.value)
            filtered = leaf.filter(q)
            inserted = self._insert_filtered(root_id, filtered) if filtered is not None else 0

        if q and not inserted:
            self.tree.insert(root_id, "end", text=f'no match for "{_sanitize_display(self.query.get())}"', values=("", "info"))

        filt = f"  ·  filter: '{_sanitize_display(self.query.get())}'" if q else ""
        self.status.config(text=f"{self.doc.name if self.doc.path else ''}  ·  {self.doc.size_label}  ·  {inserted:,} visible rows{filt}")

    def _insert_lazy(self, parent, node):
        key_text = _sanitize_display(node.key)
        if node.is_container:
            item_id = self.tree.insert(
                parent, "end", text=key_text, values=(node.display_value, node.kind), open=False
            )
            self._nodes[item_id] = node
            if node.value:
                self.tree.insert(item_id, "end", text="", tags=(_PLACEHOLDER_TAG,))
            return 1
        item_id = self.tree.insert(
            parent, "end", text=key_text, values=(node.display_value, node.kind), tags=(node.kind,)
        )
        self._nodes[item_id] = node
        return 1

    def _insert_filtered(self, parent, entry):
        node, matched_children = entry
        if node.is_container:
            if matched_children is None:
                return self._insert_lazy(parent, node)
            item_id = self.tree.insert(
                parent, "end", text=_sanitize_display(node.key), values=(node.display_value, node.kind), open=True
            )
            self._nodes[item_id] = node
            return 1 + sum(self._insert_filtered(item_id, child) for child in matched_children)
        item_id = self.tree.insert(
            parent, "end", text=_sanitize_display(node.key), values=(node.display_value, node.kind), tags=(node.kind,)
        )
        self._nodes[item_id] = node
        return 1

    def _materialize(self, item_id):
        children = self.tree.get_children(item_id)
        if len(children) == 1 and _PLACEHOLDER_TAG in self.tree.item(children[0], "tags"):
            self.tree.delete(children[0])
            node = self._nodes.get(item_id)
            if node and node.is_container:
                for child in node.children():
                    self._insert_lazy(item_id, child)

    def _on_expand(self, _event=None):
        item_id = self.tree.focus()
        if item_id:
            self._materialize(item_id)

    def _set_open(self, state):
        expanded = 0

        def walk(item_id):
            nonlocal expanded
            if state:
                if expanded >= _MAX_EXPAND_NODES:
                    return False
                self._materialize(item_id)
            for child in self.tree.get_children(item_id):
                if state:
                    expanded += 1
                    if expanded > _MAX_EXPAND_NODES:
                        return False
                    self._materialize(child)
                self.tree.item(child, open=state)
                if not walk(child):
                    return False
            return True

        hit_limit = False
        for root_id in self.tree.get_children(""):
            self.tree.item(root_id, open=True)
            if not walk(root_id):
                hit_limit = True
                break

        if hit_limit:
            self.status.config(text=f"Expand stopped at {_MAX_EXPAND_NODES:,} nodes to keep UI responsive")

    def _copy_selected(self, _event=None):
        sel = self.tree.selection()
        if not sel:
            return
        node = self._nodes.get(sel[0])
        if not node:
            return
        try:
            value = node.raw_text
        except ValueError as e:
            messagebox.showerror("Copy failed", str(e))
            return "break"
        if len(value) > MAX_COPY_CHARS:
            self.status.config(text=f"Copy blocked: value exceeds {MAX_COPY_CHARS // (1024 * 1024)} MB limit")
            return "break"
        try:
            self.clipboard_clear()
            self.clipboard_append(f"{node.key}: {value}")
        except tk.TclError:
            self.status.config(text="Clipboard unavailable")
            return "break"
        preview = _sanitize_display(value)[:80]
        self.status.config(text=f"Copied: {_sanitize_display(node.key)}: {preview}")
        return "break"

    def _clear_search(self):
        self.query.set("")
        self.render()