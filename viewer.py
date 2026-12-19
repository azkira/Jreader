import os
import sqlite3
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .diff import DEFAULT_MAX_DIFFS, diff_json
from .models import DocumentLoadError, JsonDocument, JsonNode, MAX_COPY_CHARS, _sanitize_display
from .storage import SqliteStore

_PLACEHOLDER_TAG = "__lazy__"
_MAX_EXPAND_NODES = 10_000


class JsonViewer(tk.Tk):
    def __init__(self, path=None):
        super().__init__()
        self.title("Jreader")
        self.geometry("1080x680")
        self.minsize(760, 460)
        self.doc = JsonDocument()
        self.store = SqliteStore()
        self._nodes = {}
        self._load_gen = 0
        self._build_ui()
        self._refresh_saved()
        if path:
            self.load(path)

    def _build_ui(self):
        bar = ttk.Frame(self, padding=(8, 6))
        bar.pack(fill="x")
        ttk.Button(bar, text="Open JSON…", command=self.open_file).pack(side="left")
        ttk.Button(bar, text="Paste JSON", command=self.open_paste_dialog).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Expand all", command=lambda: self._set_open(True)).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Collapse all", command=lambda: self._set_open(False)).pack(side="left", padx=(6, 0))
        ttk.Label(bar, text="Search").pack(side="left", padx=(14, 4))
        self.query = tk.StringVar()
        entry = ttk.Entry(bar, textvariable=self.query, width=28)
        entry.pack(side="left")
        entry.bind("<Return>", lambda _e: self.render())
        ttk.Button(bar, text="Clear", command=self._clear_search).pack(side="left", padx=(6, 0))

        self.status = ttk.Label(self, text="No file loaded", anchor="w", padding=(8, 4), relief="sunken")
        self.status.pack(side="bottom", fill="x")

        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True)

        self._build_tree_tab()
        self._build_diff_tab()
        self._build_saved_tab()

        self.bind("<Control-o>", lambda _e: self.open_file())
        self.bind("<Control-v>", self._maybe_open_paste)

    def _build_tree_tab(self):
        wrap = ttk.Frame(self.tabs)
        self.tabs.add(wrap, text="Tree Viewer")
        self.tree = ttk.Treeview(wrap, columns=("value", "type"), show="tree headings", selectmode="browse")
        for col, text, width in (("#0", "Key", 280), ("value", "Value", 620), ("type", "Type", 90)):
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

    def _build_diff_tab(self):
        tab = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(tab, text="Compare / Diff")

        controls = ttk.Frame(tab)
        controls.pack(fill="x", pady=(0, 6))
        ttk.Label(controls, text="Compare current document against:").pack(side="left")
        ttk.Button(controls, text="Open file…", command=self._diff_with_file).pack(side="left", padx=(8, 0))
        ttk.Button(controls, text="Paste JSON…", command=self._diff_with_paste).pack(side="left", padx=(6, 0))
        ttk.Button(controls, text="Selected saved item", command=self._diff_with_saved).pack(side="left", padx=(6, 0))

        self.diff_summary = ttk.Label(tab, text="Load a document, then choose a target to compare.", anchor="w")
        self.diff_summary.pack(fill="x", pady=(0, 6))

        wrap = ttk.Frame(tab)
        wrap.pack(fill="both", expand=True)
        self.diff_tree = ttk.Treeview(
            wrap, columns=("status", "path", "old", "new"), show="headings", selectmode="browse"
        )
        for col, text, width in (
            ("status", "Change", 110),
            ("path", "Path", 310),
            ("old", "Current", 300),
            ("new", "Compared", 300),
        ):
            self.diff_tree.heading(col, text=text)
            self.diff_tree.column(col, width=width, anchor="w")

        ysb = ttk.Scrollbar(wrap, orient="vertical", command=self.diff_tree.yview)
        xsb = ttk.Scrollbar(wrap, orient="horizontal", command=self.diff_tree.xview)
        self.diff_tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.diff_tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)

        for tag, color in (
            ("added", "#0a7a2f"),
            ("removed", "#c01c28"),
            ("changed", "#a35a00"),
            ("type_changed", "#613583"),
        ):
            self.diff_tree.tag_configure(tag, foreground=color)

        self.diff_tree.bind("<Control-c>", self._copy_diff_selected)

    def _build_saved_tab(self):
        tab = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(tab, text="Saved (SQLite)")

        controls = ttk.Frame(tab)
        controls.pack(fill="x", pady=(0, 6))
        ttk.Button(controls, text="Open selected", command=self._open_saved).pack(side="left")
        ttk.Button(controls, text="Compare with current", command=self._diff_with_saved).pack(side="left", padx=(6, 0))
        ttk.Button(controls, text="Delete selected", command=self._delete_saved).pack(side="left", padx=(6, 0))
        ttk.Button(controls, text="Refresh", command=self._refresh_saved).pack(side="left", padx=(6, 0))
        ttk.Label(controls, text=f"DB: {self.store.db_path}").pack(side="right")

        wrap = ttk.Frame(tab)
        wrap.pack(fill="both", expand=True)
        self.saved_tree = ttk.Treeview(
            wrap, columns=("id", "label", "format", "size", "created"), show="headings", selectmode="browse"
        )
        for col, text, width in (
            ("id", "ID", 60),
            ("label", "Label", 360),
            ("format", "Format", 90),
            ("size", "Size", 110),
            ("created", "Saved (UTC)", 200),
        ):
            self.saved_tree.heading(col, text=text)
            self.saved_tree.column(col, width=width, anchor="w")

        ysb = ttk.Scrollbar(wrap, orient="vertical", command=self.saved_tree.yview)
        self.saved_tree.configure(yscrollcommand=ysb.set)
        self.saved_tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        self.saved_tree.bind("<Double-1>", lambda _e: self._open_saved())

    def _maybe_open_paste(self, event):
        if isinstance(event.widget, (ttk.Entry, tk.Entry, tk.Text)):
            return
        self.open_paste_dialog()

    def open_paste_dialog(self, on_submit=None, title="Paste JSON"):
        win = tk.Toplevel(self)
        win.title(title)
        win.geometry("680x480")
        win.transient(self)
        win.grab_set()

        top = ttk.Frame(win, padding=(8, 8, 8, 4))
        top.pack(fill="x")
        ttk.Label(top, text="Label:").pack(side="left")
        label_var = tk.StringVar(value="pasted.json")
        ttk.Entry(top, textvariable=label_var, width=32).pack(side="left", padx=(6, 12))
        jsonl_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="JSONL (one object per line)", variable=jsonl_var).pack(side="left")
        save_var = tk.BooleanVar(value=on_submit is None)
        if on_submit is None:
            ttk.Checkbutton(top, text="Save to SQLite", variable=save_var).pack(side="right")

        text_box = tk.Text(win, wrap="none", undo=True)
        text_box.pack(fill="both", expand=True, padx=8, pady=4)
        text_box.focus_set()

        btns = ttk.Frame(win, padding=8)
        btns.pack(fill="x")

        def submit():
            raw = text_box.get("1.0", "end-1c")
            if not raw.strip():
                messagebox.showwarning("Empty input", "Paste JSON content first.", parent=win)
                return
            label = label_var.get().strip() or "pasted.json"
            is_jsonl = jsonl_var.get()
            try:
                doc = JsonDocument.from_text(raw, label=label, is_jsonl=is_jsonl)
            except DocumentLoadError as e:
                messagebox.showerror(e.title, str(e), parent=win)
                return
            if on_submit is not None:
                on_submit(doc)
            else:
                if save_var.get():
                    try:
                        self.store.save(label, raw, is_jsonl=is_jsonl)
                        self._refresh_saved()
                    except (sqlite3.Error, ValueError, OSError) as e:
                        messagebox.showerror("SQLite save failed", str(e), parent=win)
                self._apply_document(doc)
                self.tabs.select(0)
            win.destroy()

        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="Load", command=submit).pack(side="right")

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
            self.tabs.select(0)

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
            self.tree.insert(
                root_id, "end", text=f'no match for "{_sanitize_display(self.query.get())}"', values=("", "info")
            )

        filt = f"  ·  filter: '{_sanitize_display(self.query.get())}'" if q else ""
        self.status.config(
            text=f"{self.doc.name if self.doc.path else ''}  ·  {self.doc.size_label}  ·  {inserted:,} visible rows{filt}"
        )

    def _run_diff(self, other_doc):
        if not self.doc.is_loaded:
            messagebox.showinfo("Nothing loaded", "Open or paste a JSON document first.")
            return
        self.diff_tree.delete(*self.diff_tree.get_children())
        diffs, truncated = diff_json(self.doc.data, other_doc.data, max_diffs=DEFAULT_MAX_DIFFS)
        for status, path, old_val, new_val in diffs:
            self.diff_tree.insert("", "end", values=(status, path, old_val, new_val), tags=(status,))
        if diffs:
            suffix = f" (truncated at {DEFAULT_MAX_DIFFS:,})" if truncated else ""
            self.diff_summary.config(
                text=f"Comparing {self.doc.name} vs {other_doc.name} — {len(diffs):,} difference(s){suffix}"
            )
        else:
            self.diff_summary.config(text=f"No differences between {self.doc.name} and {other_doc.name}.")
        self.tabs.select(1)

    def _diff_with_file(self):
        if not self.doc.is_loaded:
            messagebox.showinfo("Nothing loaded", "Open or paste a JSON document first.")
            return
        path = filedialog.askopenfilename(
            title="Select JSON file to compare",
            filetypes=[("JSON files", "*.json *.jsonl *.geojson"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            other = JsonDocument.from_file(path)
        except DocumentLoadError as e:
            messagebox.showerror(e.title, str(e))
            return
        self._run_diff(other)

    def _diff_with_paste(self):
        if not self.doc.is_loaded:
            messagebox.showinfo("Nothing loaded", "Open or paste a JSON document first.")
            return
        self.open_paste_dialog(on_submit=self._run_diff, title="Paste JSON to Compare")

    def _selected_saved_id(self):
        sel = self.saved_tree.selection()
        if not sel:
            return None
        return int(self.saved_tree.item(sel[0], "values")[0])

    def _diff_with_saved(self):
        item_id = self._selected_saved_id()
        if item_id is None:
            messagebox.showinfo("No selection", "Select an item in the Saved (SQLite) tab first.")
            return
        row = self.store.get(item_id)
        if not row:
            return
        try:
            other = JsonDocument.from_text(row["content"], label=row["label"], is_jsonl=bool(row["is_jsonl"]))
        except DocumentLoadError as e:
            messagebox.showerror(e.title, str(e))
            return
        self._run_diff(other)

    def _refresh_saved(self):
        self.saved_tree.delete(*self.saved_tree.get_children())
        for row in self.store.list_items():
            fmt = "JSONL" if row["is_jsonl"] else "JSON"
            size = f"{row['size_bytes'] / 1024:,.1f} KB"
            self.saved_tree.insert("", "end", values=(row["id"], row["label"], fmt, size, row["created_at"]))

    def _open_saved(self):
        item_id = self._selected_saved_id()
        if item_id is None:
            return
        row = self.store.get(item_id)
        if not row:
            return
        try:
            doc = JsonDocument.from_text(row["content"], label=row["label"], is_jsonl=bool(row["is_jsonl"]))
        except DocumentLoadError as e:
            messagebox.showerror(e.title, str(e))
            return
        self._apply_document(doc)
        self.tabs.select(0)

    def _delete_saved(self):
        sel = self.saved_tree.selection()
        if not sel:
            return
        values = self.saved_tree.item(sel[0], "values")
        item_id, label = int(values[0]), values[1]
        if not messagebox.askyesno("Confirm delete", f"Delete saved entry #{item_id} ('{label}') from SQLite?"):
            return
        self.store.delete(item_id)
        self._refresh_saved()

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

    def _copy_diff_selected(self, _event=None):
        sel = self.diff_tree.selection()
        if not sel:
            return
        status, path, old_val, new_val = self.diff_tree.item(sel[0], "values")
        text = f"[{status}] {path}\n  current:  {old_val}\n  compared: {new_val}"
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
        except tk.TclError:
            self.status.config(text="Clipboard unavailable")
            return "break"
        self.status.config(text=f"Copied diff: {path}")
        return "break"

    def _clear_search(self):
        self.query.set("")
        self.render()