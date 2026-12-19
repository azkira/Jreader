from functools import cached_property
import json
import os
import re

_UNSET = object()
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_DEPTH = 200
MAX_COPY_CHARS = 2 * 1024 * 1024


def _reject_nonstandard_constant(value):
    raise ValueError(f"Non-standard JSON constant not allowed: {value}")


def _sanitize_display(text):
    text = text.replace("\r", "").replace("\n", "\\n").replace("\t", "\\t")
    return _CTRL_RE.sub("", text)


class DocumentLoadError(Exception):
    def __init__(self, message, title="Cannot open file", lineno=None, colno=None):
        super().__init__(message)
        self.title = title
        self.lineno = lineno
        self.colno = colno


class JsonNode:
    def __init__(self, key, value):
        self.key = key
        self.value = value

    @property
    def is_container(self):
        return isinstance(self.value, (dict, list))

    @property
    def kind(self):
        if self.value is None:
            return "null"
        if isinstance(self.value, bool):
            return "bool"
        if isinstance(self.value, (int, float)):
            return "number"
        if isinstance(self.value, dict):
            return "object"
        if isinstance(self.value, list):
            return "array"
        return "string" if isinstance(self.value, str) else type(self.value).__name__

    @cached_property
    def _leaf_text(self):
        if isinstance(self.value, str):
            return self.value
        if self.value is None:
            return "null"
        if isinstance(self.value, bool):
            return "true" if self.value else "false"
        return str(self.value)

    @property
    def raw_text(self):
        if self.is_container:
            return json.dumps(self.value, indent=2, ensure_ascii=False, allow_nan=False)
        return self._leaf_text

    @property
    def display_value(self):
        if isinstance(self.value, dict):
            return f"{len(self.value)} keys"
        if isinstance(self.value, list):
            return f"{len(self.value)} items"
        disp = _sanitize_display(self._leaf_text)
        return disp if len(disp) <= 500 else disp[:500] + "…"

    def children(self):
        if isinstance(self.value, dict):
            return [JsonNode(str(k), v) for k, v in self.value.items()]
        if isinstance(self.value, list):
            return [JsonNode(f"[{i}]", v) for i, v in enumerate(self.value)]
        return []

    def matches_key(self, q):
        return bool(q) and q in self.key.lower()

    def matches_value(self, q):
        return not q or q in self._leaf_text.lower()

    def filter(self, q, depth=0):
        if depth > MAX_DEPTH:
            return None
        if not q or self.matches_key(q):
            return (self, None)
        if not self.is_container:
            return (self, None) if self.matches_value(q) else None
        matched = []
        for child in self.children():
            res = child.filter(q, depth + 1)
            if res is not None:
                matched.append(res)
        return (self, matched) if matched else None


class JsonDocument:
    def __init__(self, data=_UNSET, path=None):
        self.data = data
        self.path = path

    @classmethod
    def from_file(cls, path, max_bytes=MAX_FILE_BYTES):
        name = os.path.basename(path)
        try:
            file_size = os.path.getsize(path)
            if file_size > max_bytes:
                limit_mb = max_bytes / (1024 * 1024)
                raise DocumentLoadError(
                    f"{name}\n\nFile exceeds the {limit_mb:.0f} MB safety limit.",
                    title="File too large",
                )
            with open(path, "r", encoding="utf-8-sig") as f:
                if path.lower().endswith(".jsonl"):
                    data = []
                    for lineno, line in enumerate(f, 1):
                        stripped = line.strip()
                        if not stripped:
                            continue
                        try:
                            data.append(
                                json.loads(stripped, parse_constant=_reject_nonstandard_constant)
                            )
                        except json.JSONDecodeError as e:
                            raise DocumentLoadError(
                                f"{name}\n\nLine {lineno}, column {e.colno}: {e.msg}",
                                title="Invalid JSON",
                                lineno=lineno,
                                colno=e.colno,
                            ) from None
                        except ValueError as e:
                            raise DocumentLoadError(
                                f"{name}\n\nLine {lineno}: {e}",
                                title="Invalid JSON",
                                lineno=lineno,
                            ) from None
                else:
                    data = json.load(f, parse_constant=_reject_nonstandard_constant)
        except DocumentLoadError:
            raise
        except RecursionError:
            raise DocumentLoadError(
                f"{name}\n\nJSON nesting exceeds Python's recursion limit.",
                title="Invalid JSON",
            ) from None
        except json.JSONDecodeError as e:
            raise DocumentLoadError(
                f"{name}\n\nLine {e.lineno}, column {e.colno}: {e.msg}",
                title="Invalid JSON",
                lineno=e.lineno,
                colno=e.colno,
            ) from None
        except ValueError as e:
            raise DocumentLoadError(f"{name}\n\n{e}", title="Invalid JSON") from None
        except (UnicodeDecodeError, OSError) as e:
            raise DocumentLoadError(f"{name}\n\n{e}", title="Cannot open file") from None
        return cls(data, path)

    @property
    def is_loaded(self):
        return self.data is not _UNSET

    @property
    def name(self):
        return os.path.basename(self.path or "root")

    @property
    def size_label(self):
        try:
            return f"{os.path.getsize(self.path) / 1024:,.1f} KB"
        except (OSError, TypeError):
            return "in-memory"

    @property
    def root_node(self):
        return JsonNode(self.name, self.data)