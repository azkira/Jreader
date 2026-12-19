import os
import sqlite3
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .diff import DEFAULT_MAX_DIFFS, diff_json, diff_text_lines
from .models import (
    DocumentLoadError,
    JsonDocument,
    JsonNode,
    MAX_COPY_CHARS,
    MAX_FILE_BYTES,
    MAX_PREVIEW_CHARS,
    SearchBudget,
    _sanitize_display,
)
from .storage import SqliteStore

_PLACEHOLDER_TAG = "__lazy__"
_MORE_TAG = "__more__"
_MAX_EXPAND_NODES = 10_000
# Rows inserted per container at a time; the rest sit behind a "… N more" row.
_MAX_CHILD_ROWS = 5_000
_MAX_SEARCH_MATCHES = 5_000
_PREFERRED_PREVIEW_KEYS = ("code", "content", "body", "message", "text")
_DB_FAILED = object()


class JsonViewer(tk.Tk):
    def __init__(self, path=None):
        super().__init__()
        self.title("Jreader")
        self.geometry("1080x720")
        self.minsize(760, 480)
        self.doc = JsonDocument()
        # Without a usable database the viewer still works; only saving and the Saved tab don't.
        self.store = None
        self._store_error = None
        try:
            self.store = SqliteStore()
        except (sqlite3.Error, OSError) as e:
            self._store_error = str(e)
        self._nodes = {}
        self._more_rows = {}
        self._saved_map = {}
        self._load_gen = 0
        self._diff_gen = 0
        self._build_ui()
        self._refresh_saved()
        if self.store is None:
            self.status.config(text=f"Saved history unavailable: {self._store_error}")
        if path:
            self.load(path)

    def _build_ui(self):
        bar = ttk.Frame(self, padding=(12, 8))
        bar.pack(fill="x")
        ttk.Button(bar, text="Open…", command=self.open_file).pack(side="left")
        ttk.Button(bar, text="Paste", command=self.open_paste_dialog).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Expand", command=lambda: self._set_open(True)).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Collapse", command=lambda: self._set_open(False)).pack(side="left", padx=(6, 0))
        ttk.Label(bar, text="Search").pack(side="left", padx=(14, 4))
        self.query = tk.StringVar()
        entry = ttk.Entry(bar, textvariable=self.query, width=28)
        entry.pack(side="left")
        entry.bind("<Return>", lambda _e: self.render())
        ttk.Button(bar, text="Clear", command=self._clear_search).pack(side="left", padx=(6, 0))

        self.status = ttk.Label(self, text="No file loaded", anchor="w", padding=(12, 6), relief="sunken")
        self.status.pack(side="bottom", fill="x", padx=12, pady=(0, 8))

        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True, padx=12, pady=(0, 8))

        self._build_tree_tab()
        self._build_diff_tab()
        self._build_saved_tab()

        self.bind("<Control-o>", lambda _e: self.open_file())
        self.bind("<Control-v>", self._maybe_open_paste)

    def _build_tree_tab(self):
        pane = ttk.PanedWindow(self.tabs, orient="vertical")
        self.tabs.add(pane, text="Tree Viewer")

        wrap = ttk.Frame(pane, padding=(8, 6, 8, 2))
        self.tree = ttk.Treeview(wrap, columns=("value", "type"), show="tree headings", selectmode="browse")
        for col, text, width in (("#0", "Key", 260), ("value", "Value", 640), ("type", "Type", 90)):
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

        for tag, color in (
            ("string", "#0a7a2f"),
            ("number", "#1a5fb4"),
            ("bool", "#a35a00"),
            ("null", "#888888"),
            (_MORE_TAG, "#888888"),
        ):
            self.tree.tag_configure(tag, foreground=color)

        self.tree.bind("<<TreeviewOpen>>", self._on_expand)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Control-c>", self._copy_selected)
        self.tree.bind("<Double-1>", lambda e: self._load_more(self.tree.identify_row(e.y)))
        self.tree.bind("<Return>", lambda _e: self._load_more(self.tree.focus()))

        reader = ttk.Frame(pane, padding=(8, 6))
        header = ttk.Frame(reader)
        header.pack(fill="x", pady=(0, 4))
        self.preview_label = ttk.Label(header, text="Readable View — select any item above", anchor="w")
        self.preview_label.pack(side="left")
        ttk.Button(header, text="Copy value", command=self._copy_value_only).pack(side="right")

        text_wrap = ttk.Frame(reader)
        text_wrap.pack(fill="both", expand=True)
        self.preview_text = tk.Text(text_wrap, wrap="none", font=("Consolas", 10), state="disabled", padx=8, pady=6)
        pysb = ttk.Scrollbar(text_wrap, orient="vertical", command=self.preview_text.yview)
        pxsb = ttk.Scrollbar(text_wrap, orient="horizontal", command=self.preview_text.xview)
        self.preview_text.configure(yscrollcommand=pysb.set, xscrollcommand=pxsb.set)
        self.preview_text.grid(row=0, column=0, sticky="nsew")
        pysb.grid(row=0, column=1, sticky="ns")
        pxsb.grid(row=1, column=0, sticky="ew")
        text_wrap.rowconfigure(0, weight=1)
        text_wrap.columnconfigure(0, weight=1)

        pane.add(wrap, weight=2)
        pane.add(reader, weight=3)

    def _build_diff_tab(self):
        tab = ttk.Frame(self.tabs, padding=(8, 6))
        self.tabs.add(tab, text="Compare / Diff")

        top = ttk.Frame(tab)
        top.pack(fill="x", pady=(0, 6))

        self.diff_mode = tk.StringVar(value="saved")
        ttk.Radiobutton(
            top, text="Saved (SQLite)", variable=self.diff_mode, value="saved", command=self._toggle_diff_mode
        ).pack(side="left")
        ttk.Radiobutton(
            top, text=".txt Files", variable=self.diff_mode, value="txt", command=self._toggle_diff_mode
        ).pack(side="left", padx=(8, 12))

        self._diff_saved_row = ttk.Frame(top)
        ttk.Label(self._diff_saved_row, text="A:").pack(side="left")
        self.diff_saved_a = tk.StringVar()
        self.diff_saved_a_cb = ttk.Combobox(
            self._diff_saved_row, textvariable=self.diff_saved_a, state="readonly", width=28
        )
        self.diff_saved_a_cb.pack(side="left", padx=(4, 8))
        ttk.Label(self._diff_saved_row, text="B:").pack(side="left")
        self.diff_saved_b = tk.StringVar()
        self.diff_saved_b_cb = ttk.Combobox(
            self._diff_saved_row, textvariable=self.diff_saved_b, state="readonly", width=28
        )
        self.diff_saved_b_cb.pack(side="left", padx=(4, 8))
        ttk.Button(self._diff_saved_row, text="Compare", command=self._diff_saved_pair).pack(side="left")
        self._diff_saved_row.pack(side="left")

        self._diff_txt_row = ttk.Frame(top)
        self.diff_txt_a = tk.StringVar()
        self.diff_txt_b = tk.StringVar()
        ttk.Label(self._diff_txt_row, text="A:").pack(side="left")
        ttk.Entry(self._diff_txt_row, textvariable=self.diff_txt_a, width=26, state="readonly").pack(
            side="left", padx=(4, 3)
        )
        ttk.Button(self._diff_txt_row, text="…", width=3, command=lambda: self._pick_txt(self.diff_txt_a)).pack(
            side="left", padx=(0, 8)
        )
        ttk.Label(self._diff_txt_row, text="B:").pack(side="left")
        ttk.Entry(self._diff_txt_row, textvariable=self.diff_txt_b, width=26, state="readonly").pack(
            side="left", padx=(4, 3)
        )
        ttk.Button(self._diff_txt_row, text="…", width=3, command=lambda: self._pick_txt(self.diff_txt_b)).pack(
            side="left", padx=(0, 8)
        )
        ttk.Button(self._diff_txt_row, text="Compare", command=self._diff_txt_pair).pack(side="left")

        self.diff_summary = ttk.Label(
            tab, text="Choose two saved items or two .txt files to compare.", anchor="w"
        )
        self.diff_summary.pack(fill="x", pady=(0, 4))

        wrap = ttk.Frame(tab)
        wrap.pack(fill="both", expand=True)
        self.diff_tree = ttk.Treeview(
            wrap, columns=("status", "path", "old", "new"), show="headings", selectmode="browse"
        )
        for col, text, width in (
            ("status", "Change", 110),
            ("path", "Path / Line", 260),
            ("old", "Left (A)", 320),
            ("new", "Right (B)", 320),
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

    def _toggle_diff_mode(self):
        if self.diff_mode.get() == "saved":
            self._diff_txt_row.pack_forget()
            self._diff_saved_row.pack(side="left")
        else:
            self._diff_saved_row.pack_forget()
            self._diff_txt_row.pack(side="left")

    def _build_saved_tab(self):
        tab = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(tab, text="Saved (SQLite)")

        controls = ttk.Frame(tab)
        controls.pack(fill="x", pady=(0, 6))
        ttk.Button(controls, text="Open selected", command=self._open_saved).pack(side="left")
        ttk.Button(controls, text="Delete selected", command=self._delete_saved).pack(side="left", padx=(6, 0))
        ttk.Button(controls, text="Purge all data", command=self._purge_saved).pack(side="left", padx=(14, 0))
        ttk.Button(controls, text="Refresh", command=self._refresh_saved).pack(side="left", padx=(6, 0))
        db_text = f"DB: {self.store.db_path}" if self.store else f"DB unavailable: {self._store_error}"
        ttk.Label(controls, text=db_text).pack(side="right")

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

    def _set_preview(self, label, text):
        self.preview_label.config(text=label)
        self.preview_text.config(state="normal")
        self.preview_text.delete("1.0", "end")
        self.preview_text.insert("1.0", text)
        self.preview_text.config(state="disabled")

    def _on_select(self, _event=None):
        sel = self.tree.selection()
        if not sel:
            return
        node = self._nodes.get(sel[0])
        if not node:
            return
        try:
            text, truncated = node.bounded_text(MAX_PREVIEW_CHARS)
        except ValueError as e:
            text, truncated = f"<cannot format value: {e}>", False
        if truncated:
            text += "\n… (preview truncated)"
        title = f"Readable View — {_sanitize_display(node.key)} ({node.kind})"
        self._set_preview(title, text)

    def _maybe_open_paste(self, event):
        if isinstance(event.widget, (ttk.Entry, tk.Entry, tk.Text)):
            return
        self.open_paste_dialog()

    def open_paste_dialog(self, title="Paste JSON"):
        # Ask the database before the modal window exists, so a failure can't leave it half-built.
        default_label = "pasted.json"
        if self.store is not None:
            try:
                default_label = self.store.next_label()
            except (sqlite3.Error, OSError):
                pass

        win = tk.Toplevel(self)
        win.title(title)
        win.geometry("680x480")
        win.transient(self)
        win.grab_set()

        top = ttk.Frame(win, padding=(8, 8, 8, 4))
        top.pack(fill="x")
        ttk.Label(top, text="Label:").pack(side="left")
        label_var = tk.StringVar(value=default_label)
        ttk.Entry(top, textvariable=label_var, width=32).pack(side="left", padx=(6, 12))
        jsonl_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="JSONL (one object per line)", variable=jsonl_var).pack(side="left")
        save_var = tk.BooleanVar(value=self.store is not None)
        ttk.Checkbutton(
            top,
            text="Save to SQLite",
            variable=save_var,
            state="normal" if self.store is not None else "disabled",
        ).pack(side="right")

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
            label = label_var.get().strip() or default_label
            is_jsonl = jsonl_var.get()
            try:
                doc = JsonDocument.from_text(raw, label=label, is_jsonl=is_jsonl)
            except DocumentLoadError as e:
                messagebox.showerror(e.title, str(e), parent=win)
                return
            if save_var.get() and self.store is not None:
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
            title="Open JSON / CSV file",
            filetypes=[
                ("JSON & SAVER_LOGGER CSV", "*.json *.jsonl *.geojson *.csv *.txt"),
                ("All files", "*.*"),
            ],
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
            except Exception as e:  # noqa: BLE001 - report it rather than leave "Loading…" up forever
                err = DocumentLoadError(f"{os.path.basename(path)}\n\n{type(e).__name__}: {e}")
                self.after(0, lambda err=err: self._on_load_error(gen, err))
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
        self._apply_document(JsonDocument(data, label))

    def _apply_document(self, doc):
        # Any document shown (pasted, opened from Saved, or a finished load) makes a
        # file load still running in the background stale, so it can't replace this one.
        self._load_gen += 1
        self.doc = doc
        self.title(f"Jreader — {doc.name if doc.path else '<memory>'}")
        self.query.set("")
        self.render()

    def render(self):
        self.tree.delete(*self.tree.get_children())
        self._nodes.clear()
        self._more_rows.clear()
        self._set_preview("Readable View — select any item above", "")
        if not self.doc.is_loaded:
            return

        q = self.query.get().strip().lower()
        root_node = self.doc.root_node
        root_id = self.tree.insert("", "end", text=_sanitize_display(root_node.key), values=("", ""), open=True)
        self._nodes[root_id] = root_node
        budget = SearchBudget(_MAX_SEARCH_MATCHES) if q else None

        if root_node.is_container:
            if q:
                inserted = 0
                for child in root_node.iter_children():
                    filtered = child.filter(q, budget=budget)
                    if filtered is not None:
                        inserted += self._insert_filtered(root_id, filtered)
                    if budget.hit:
                        break
            else:
                inserted = self._insert_children(root_id, root_node)
        else:
            leaf = JsonNode("value", root_node.value)
            filtered = leaf.filter(q, budget=budget)
            inserted = self._insert_filtered(root_id, filtered) if filtered is not None else 0

        if q and not inserted:
            self.tree.insert(
                root_id, "end", text=f'no match for "{_sanitize_display(self.query.get())}"', values=("", "info")
            )
        if budget is not None and budget.hit:
            self.tree.insert(
                root_id,
                "end",
                text=f"… showing the first {_MAX_SEARCH_MATCHES:,} matches",
                values=("refine the search to see the rest", ""),
                tags=(_MORE_TAG,),
            )

        self._auto_select_readable(root_id)

        filt = f"  ·  filter: '{_sanitize_display(self.query.get())}'" if q else ""
        if budget is not None and budget.hit:
            filt += f" (first {_MAX_SEARCH_MATCHES:,} matches)"
        self.status.config(
            text=f"{self.doc.name if self.doc.path else ''}  ·  {self.doc.size_label}  ·  {inserted:,} visible rows{filt}"
        )

    def _auto_select_readable(self, root_id):
        best_id = None
        for child_id in self.tree.get_children(root_id):
            node = self._nodes.get(child_id)
            if node and isinstance(node.value, str) and node.key in _PREFERRED_PREVIEW_KEYS:
                best_id = child_id
                break
        target = best_id or root_id
        # selection_set fires <<TreeviewSelect>>, which fills the Readable View via _on_select.
        self.tree.selection_set(target)
        self.tree.focus(target)

    def _render_diffs(self, label_a, label_b, diffs, truncated):
        self.diff_tree.delete(*self.diff_tree.get_children())
        for status, path, old_val, new_val in diffs:
            self.diff_tree.insert("", "end", values=(status, path, old_val, new_val), tags=(status,))
        if diffs:
            suffix = f" (truncated at {DEFAULT_MAX_DIFFS:,})" if truncated else ""
            self.diff_summary.config(
                text=f"Comparing {label_a} vs {label_b} — {len(diffs):,} difference(s){suffix}"
            )
        else:
            self.diff_summary.config(text=f"No differences between {label_a} and {label_b}.")
        self.tabs.select(1)

    def _diff_saved_pair(self):
        key_a = self.diff_saved_a.get()
        key_b = self.diff_saved_b.get()
        id_a = self._saved_map.get(key_a)
        id_b = self._saved_map.get(key_b)
        if id_a is None or id_b is None:
            messagebox.showinfo("Select saved items", "Select both Left and Right saved items to compare.")
            return
        row_a = self._db("Compare", "get", id_a)
        row_b = row_a if row_a is _DB_FAILED else self._db("Compare", "get", id_b)
        if row_a is _DB_FAILED or row_b is _DB_FAILED:
            return
        if not row_a or not row_b:
            messagebox.showerror("Not found", "One of the selected saved items no longer exists.")
            self._refresh_saved()
            return

        def compute():
            doc_a = JsonDocument.from_text(row_a["content"], label=row_a["label"], is_jsonl=bool(row_a["is_jsonl"]))
            doc_b = JsonDocument.from_text(row_b["content"], label=row_b["label"], is_jsonl=bool(row_b["is_jsonl"]))
            return diff_json(doc_a.data, doc_b.data, max_diffs=DEFAULT_MAX_DIFFS)

        self._start_diff(row_a["label"], row_b["label"], compute)

    def _start_diff(self, label_a, label_b, compute):
        """Run compute() -> (diffs, truncated) on a worker thread; only the latest compare is shown."""
        self._diff_gen += 1
        gen = self._diff_gen
        self.diff_summary.config(text=f"Comparing {label_a} vs {label_b}…")
        self.tabs.select(1)

        def worker():
            try:
                diffs, truncated = compute()
            except DocumentLoadError as e:
                err = (e.title, str(e))
            except Exception as e:  # noqa: BLE001 - report it rather than leave "Comparing…" up forever
                err = ("Compare failed", f"{type(e).__name__}: {e}")
            else:
                self.after(0, lambda: self._on_diff_done(gen, label_a, label_b, diffs, truncated))
                return
            self.after(0, lambda: self._on_diff_error(gen, *err))

        threading.Thread(target=worker, daemon=True).start()

    def _on_diff_done(self, gen, label_a, label_b, diffs, truncated):
        if gen == self._diff_gen:
            self._render_diffs(label_a, label_b, diffs, truncated)

    def _on_diff_error(self, gen, title, message):
        if gen != self._diff_gen:
            return
        self.diff_summary.config(text="Compare failed.")
        messagebox.showerror(title, message)

    def _pick_txt(self, target_var):
        path = filedialog.askopenfilename(
            title="Select .txt file",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        if path:
            target_var.set(path)

    def _read_txt_safe(self, path):
        name = os.path.basename(path)
        size = os.path.getsize(path)
        if size > MAX_FILE_BYTES:
            limit_mb = MAX_FILE_BYTES / (1024 * 1024)
            raise ValueError(f"{name} exceeds the {limit_mb:.0f} MB safety limit.")
        with open(path, "r", encoding="utf-8-sig") as f:
            return f.read(), name

    def _diff_txt_pair(self):
        path_a = self.diff_txt_a.get().strip()
        path_b = self.diff_txt_b.get().strip()
        if not path_a or not path_b:
            messagebox.showinfo("Select .txt files", "Select both File A and File B to compare.")
            return
        name_a, name_b = os.path.basename(path_a), os.path.basename(path_b)

        def compute():
            try:
                text_a, _ = self._read_txt_safe(path_a)
                text_b, _ = self._read_txt_safe(path_b)
            except (ValueError, UnicodeDecodeError, OSError) as e:
                raise DocumentLoadError(str(e), title="Cannot read .txt file") from None
            return diff_text_lines(text_a, text_b, name_a, name_b, max_diffs=DEFAULT_MAX_DIFFS)

        self._start_diff(name_a, name_b, compute)

    def _selected_saved_id(self):
        sel = self.saved_tree.selection()
        if not sel:
            return None
        return int(self.saved_tree.item(sel[0], "values")[0])

    def _db(self, action, method, *args, **kwargs):
        """Call a SqliteStore method; on a database error show it and return _DB_FAILED."""
        try:
            if self.store is None:
                raise sqlite3.OperationalError(f"Saved history is unavailable: {self._store_error}")
            return getattr(self.store, method)(*args, **kwargs)
        except (sqlite3.Error, OSError) as e:
            messagebox.showerror(f"{action} failed", str(e))
            return _DB_FAILED

    def _refresh_saved(self):
        self.saved_tree.delete(*self.saved_tree.get_children())
        self._saved_map.clear()
        choices = []
        rows = self._db("Refresh", "list_items") if self.store is not None else []
        if rows is _DB_FAILED:
            rows = []
        for row in rows:
            fmt = "JSONL" if row["is_jsonl"] else "JSON"
            size = f"{row['size_bytes'] / 1024:,.1f} KB"
            self.saved_tree.insert("", "end", values=(row["id"], row["label"], fmt, size, row["created_at"]))
            display = f"#{row['id']} — {row['label']} ({fmt})"
            self._saved_map[display] = row["id"]
            choices.append(display)

        self.diff_saved_a_cb["values"] = choices
        self.diff_saved_b_cb["values"] = choices
        if self.diff_saved_a.get() not in self._saved_map:
            self.diff_saved_a.set(choices[0] if choices else "")
        if self.diff_saved_b.get() not in self._saved_map:
            self.diff_saved_b.set(choices[1] if len(choices) > 1 else (choices[0] if choices else ""))

    def _open_saved(self):
        item_id = self._selected_saved_id()
        if item_id is None:
            return
        row = self._db("Open", "get", item_id)
        if row is _DB_FAILED:
            return
        if not row:
            messagebox.showerror("Not found", "The selected saved item no longer exists.")
            self._refresh_saved()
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
        if self._db("Delete", "delete", item_id) is not _DB_FAILED:
            self._refresh_saved()

    def _purge_saved(self):
        items = self._db("Purge", "list_items", limit=1)
        if items is _DB_FAILED:
            return
        if not items:
            messagebox.showinfo("Nothing to purge", "The SQLite database is already empty.")
            return
        if not messagebox.askyesno(
            "Confirm purge",
            "Permanently delete ALL saved JSON entries from the SQLite database?\n\nThis cannot be undone.",
        ):
            return
        if self._db("Purge", "purge") is _DB_FAILED:
            return
        self._refresh_saved()
        self.status.config(text="SQLite database purged")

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

    def _insert_children(self, parent_id, node, start=0):
        """Insert up to _MAX_CHILD_ROWS children of node from index start, then a '… N more' row."""
        total = node.child_count
        stop = min(total, start + _MAX_CHILD_ROWS)
        for child in node.iter_children(start, stop):
            self._insert_lazy(parent_id, child)
        if stop < total:
            more_id = self.tree.insert(
                parent_id,
                "end",
                text=f"… {total - stop:,} more",
                values=(f"double-click to show the next {min(_MAX_CHILD_ROWS, total - stop):,}", ""),
                tags=(_MORE_TAG,),
            )
            self._more_rows[more_id] = (node, stop)
        return stop - start

    def _load_more(self, item_id):
        entry = self._more_rows.pop(item_id, None)
        if entry is None:
            return None
        node, start = entry
        parent_id = self.tree.parent(item_id)
        index = self.tree.index(item_id)
        self.tree.delete(item_id)
        self._insert_children(parent_id, node, start)
        new_rows = self.tree.get_children(parent_id)[index:]
        if new_rows:
            self.tree.selection_set(new_rows[0])
            self.tree.focus(new_rows[0])
            self.tree.see(new_rows[0])
        return "break"

    def _materialize(self, item_id):
        """Replace a lazy placeholder with the real children; returns the number of rows inserted."""
        children = self.tree.get_children(item_id)
        if len(children) == 1 and _PLACEHOLDER_TAG in self.tree.item(children[0], "tags"):
            self.tree.delete(children[0])
            node = self._nodes.get(item_id)
            if node and node.is_container:
                return self._insert_children(item_id, node)
        return 0

    def _on_expand(self, _event=None):
        item_id = self.tree.focus()
        if item_id:
            self._materialize(item_id)

    def _set_open(self, state):
        # Iterative walk: a recursive one overflows the stack on deeply nested documents.
        roots = self.tree.get_children("")
        stack = list(reversed(roots))
        rows = 0
        while stack:
            item_id = stack.pop()
            if state:
                if rows >= _MAX_EXPAND_NODES:
                    self.status.config(text=f"Expand stopped at {_MAX_EXPAND_NODES:,} nodes to keep UI responsive")
                    return
                rows += 1 + self._materialize(item_id)
            self.tree.item(item_id, open=state or item_id in roots)
            stack.extend(reversed(self.tree.get_children(item_id)))

    def _copy_selected(self, _event=None):
        sel = self.tree.selection()
        if not sel:
            return
        node = self._nodes.get(sel[0])
        if not node:
            return
        try:
            value, too_long = node.bounded_text(MAX_COPY_CHARS)
        except ValueError as e:
            messagebox.showerror("Copy failed", str(e))
            return "break"
        if too_long:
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

    def _copy_value_only(self):
        sel = self.tree.selection()
        if not sel:
            return
        node = self._nodes.get(sel[0])
        if not node:
            return
        try:
            value, too_long = node.bounded_text(MAX_COPY_CHARS)
        except ValueError as e:
            messagebox.showerror("Copy failed", str(e))
            return
        if too_long:
            self.status.config(text=f"Copy blocked: value exceeds {MAX_COPY_CHARS // (1024 * 1024)} MB limit")
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(value)
        except tk.TclError:
            self.status.config(text="Clipboard unavailable")
            return
        self.status.config(text=f"Copied raw value of {_sanitize_display(node.key)}")

    def _copy_diff_selected(self, _event=None):
        sel = self.diff_tree.selection()
        if not sel:
            return
        status, path, old_val, new_val = self.diff_tree.item(sel[0], "values")
        text = f"[{status}] {path}\n  left:  {old_val}\n  right: {new_val}"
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