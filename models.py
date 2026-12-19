import csv
from functools import cached_property
import io
import json
import os
import re
from urllib.parse import urlsplit

_UNSET = object()
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]")

MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_DEPTH = 200
MAX_COPY_CHARS = 2 * 1024 * 1024


def _reject_nonstandard_constant(value):
    raise ValueError(f"Non-standard JSON constant not allowed: {value}")


def _sanitize_display(text):
    text = text.replace("\r", "").replace("\n", "\\n").replace("\t", "\\t")
    return _CTRL_RE.sub("", text)


def _is_saver_logger_csv(text):
    first_lines = [ln.strip() for ln in text.splitlines()[:15] if ln.strip()]
    return any("SAVER_LOGGER" in ln for ln in first_lines) or any(
        ln.startswith("Serial No,Host,Request Method,URL,Status Code") for ln in first_lines
    )


def _format_burp_request(row):
    """Build a Burp Suite-style HTTP request preview from a SAVER_LOGGER CSV row."""
    method = row.get("Request Method", "GET")
    url = row.get("URL", "/")
    host = row.get("Host", "")
    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    host_header = host or parts.netloc

    lines = [
        f"{method} {path} HTTP/1.1",
        f"Host: {host_header}",
    ]
    if row.get("Start Time"):
        lines.append(f"X-Start-Time: {row['Start Time']}")
    if row.get("End Time"):
        lines.append(f"X-End-Time: {row['End Time']}")
    if row.get("Tool Name"):
        lines.append(f"X-Tool: {row['Tool Name']}")
    if row.get("Status Code"):
        lines.append(f"X-Status-Code: {row['Status Code']}")
    if row.get("Request Count"):
        lines.append(f"X-Request-Count: {row['Request Count']}")
    if row.get("Insertion Point Count"):
        lines.append(f"X-Insertion-Points: {row['Insertion Point Count']}")
    lines.append("")
    lines.append(f"# URL: {url}")
    lines.append(f"# Serial No: {row.get('Serial No', '')}")
    return "\n".join(lines)


def _parse_saver_logger_csv(text, label="<pasted>"):
    metadata = {}
    csv_lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            content = stripped.lstrip("#").strip()
            if ":" in content and not content.startswith("---"):
                k, v = content.split(":", 1)
                metadata[k.strip()] = v.strip()
            continue
        csv_lines.append(line)

    if not csv_lines:
        raise DocumentLoadError(f"{label}\n\nNo CSV rows found.", title="Invalid CSV")

    reader = csv.DictReader(io.StringIO("\n".join(csv_lines)))
    rows = []
    for row in reader:
        # Clean None keys/values if a row is malformed
        clean = {k: (v if v is not None else "") for k, v in row.items() if k is not None}
        clean["_burp_request"] = _format_burp_request(clean)
        rows.append(clean)

    return {
        "format": "SAVER_LOGGER",
        "metadata": metadata,
        "requests": rows,
    }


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
        if isinstance(self.value, dict) and "_burp_request" in self.value:
            return self.value["_burp_request"]
        if self.is_container:
            return json.dumps(self.value, indent=2, ensure_ascii=False, allow_nan=False)
        return self._leaf_text

    @property
    def display_value(self):
        if isinstance(self.value, dict) and "URL" in self.value and "Request Method" in self.value:
            status = self.value.get("Status Code", "")
            return f"[{status}] {self.value['Request Method']} {self.value['URL']}"
        if isinstance(self.value, dict):
            return f"{len(self.value)} keys"
        if isinstance(self.value, list):
            return f"{len(self.value)} items"
        disp = _sanitize_display(self._leaf_text)
        return disp if len(disp) <= 500 else disp[:500] + "…"

    def children(self):
        if isinstance(self.value, dict):
            return [JsonNode(str(k), v) for k, v in self.value.items() if k != "_burp_request"]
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
    def __init__(self, data=_UNSET, path=None, size_bytes=None, is_file=False):
        self.data = data
        self.path = path
        self.size_bytes = size_bytes
        self.is_file = is_file

    @classmethod
    def from_text(cls, text, label="<pasted>", is_jsonl=False, max_bytes=MAX_FILE_BYTES, is_file=False):
        raw_bytes = text.encode("utf-8")
        byte_len = len(raw_bytes)
        if byte_len > max_bytes:
            limit_mb = max_bytes / (1024 * 1024)
            raise DocumentLoadError(
                f"{label}\n\nPayload exceeds the {limit_mb:.0f} MB safety limit.",
                title="Payload too large",
            )

        if not is_jsonl and _is_saver_logger_csv(text):
            data = _parse_saver_logger_csv(text, label=label)
            return cls(data, label, size_bytes=byte_len, is_file=is_file)

        try:
            if is_jsonl:
                data = []
                for lineno, line in enumerate(text.splitlines(), 1):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        data.append(
                            json.loads(stripped, parse_constant=_reject_nonstandard_constant)
                        )
                    except json.JSONDecodeError as e:
                        raise DocumentLoadError(
                            f"{label}\n\nLine {lineno}, column {e.colno}: {e.msg}",
                            title="Invalid JSON",
                            lineno=lineno,
                            colno=e.colno,
                        ) from None
                    except ValueError as e:
                        raise DocumentLoadError(
                            f"{label}\n\nLine {lineno}: {e}",
                            title="Invalid JSON",
                            lineno=lineno,
                        ) from None
            else:
                data = json.loads(text, parse_constant=_reject_nonstandard_constant)
        except DocumentLoadError:
            raise
        except RecursionError:
            raise DocumentLoadError(
                f"{label}\n\nJSON nesting exceeds Python's recursion limit.",
                title="Invalid JSON",
            ) from None
        except json.JSONDecodeError as e:
            raise DocumentLoadError(
                f"{label}\n\nLine {e.lineno}, column {e.colno}: {e.msg}",
                title="Invalid JSON",
                lineno=e.lineno,
                colno=e.colno,
            ) from None
        except ValueError as e:
            raise DocumentLoadError(f"{label}\n\n{e}", title="Invalid JSON") from None
        return cls(data, label, size_bytes=byte_len, is_file=is_file)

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
                text = f.read()
        except DocumentLoadError:
            raise
        except (UnicodeDecodeError, OSError) as e:
            raise DocumentLoadError(f"{name}\n\n{e}", title="Cannot open file") from None
        return cls.from_text(
            text,
            label=path,
            is_jsonl=path.lower().endswith(".jsonl"),
            max_bytes=max_bytes,
            is_file=True,
        )

    @property
    def is_loaded(self):
        return self.data is not _UNSET

    @property
    def name(self):
        if self.is_file and self.path:
            return os.path.basename(self.path.replace("/", os.path.sep))
        return self.path or "root"

    @property
    def size_label(self):
        if self.size_bytes is not None:
            return f"{self.size_bytes / 1024:,.1f} KB"
        return "in-memory"

    @property
    def root_node(self):
        return JsonNode(self.name, self.data)