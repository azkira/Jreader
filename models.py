import csv
from functools import cached_property
import io
from itertools import islice
import json
import os
import re
from urllib.parse import urlsplit

_UNSET = object()
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]")

MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_DEPTH = 200
MAX_COPY_CHARS = 2 * 1024 * 1024
MAX_PREVIEW_CHARS = 256 * 1024


class SearchBudget:
    """Caps how many matches JsonNode.filter collects; `hit` is set once a match is left out."""

    __slots__ = ("left", "hit")

    def __init__(self, limit):
        self.left = limit
        self.hit = False

    def take(self):
        if self.left <= 0:
            self.hit = True
            return False
        self.left -= 1
        return True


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


class _CsvRow(dict):
    """A request row parsed from a SAVER_LOGGER CSV.

    Marking rows with their own type (instead of guessing from key names) keeps
    ordinary JSON objects that happen to have "URL" or "Request Method" keys
    from being shown as CSV requests.
    """

    __slots__ = ()


def _format_burp_request(row):
    """Build a Burp Suite-style HTTP request preview from a SAVER_LOGGER CSV row."""
    method = row.get("Request Method", "GET")
    url = row.get("URL", "/")
    host = row.get("Host", "")
    try:
        parts = urlsplit(url)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        netloc = parts.netloc
    except ValueError:
        # Malformed URL (e.g. an unbalanced IPv6 bracket): show it as-is.
        path, netloc = url or "/", ""
    host_header = host or netloc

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


def _add_metadata(metadata, comment_line):
    content = comment_line.strip().lstrip("#").strip()
    if ":" in content and not content.startswith("---"):
        k, v = content.split(":", 1)
        metadata[k.strip()] = v.strip()


def _parse_saver_logger_csv(text, label="<pasted>"):
    metadata = {}
    buf = io.StringIO(text, newline="")

    # Leading '#' comment lines hold metadata; the first other non-blank line is the header.
    # Everything from the header on goes to the CSV reader untouched, so blank lines and
    # '#' lines inside quoted multi-line fields stay part of the field.
    prelude_lines = 0
    while True:
        pos = buf.tell()
        line = buf.readline()
        if not line:
            break
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            buf.seek(pos)
            break
        if stripped:
            _add_metadata(metadata, stripped)
        prelude_lines += 1

    reader = csv.reader(buf)
    rows = []
    try:
        header = next(reader, None)
        if header is None:
            raise DocumentLoadError(f"{label}\n\nNo CSV rows found.", title="Invalid CSV")
        for fields in reader:
            if not any(f.strip() for f in fields):
                continue
            if fields[0].lstrip().startswith("#"):
                # A comment line between or after the rows.
                _add_metadata(metadata, ",".join(fields))
                continue
            # Missing trailing fields become "", extra fields are dropped.
            fields += [""] * (len(header) - len(fields))
            rows.append(_CsvRow(zip(header, fields)))
    except csv.Error as e:
        lineno = prelude_lines + reader.line_num
        raise DocumentLoadError(
            f"{label}\n\nCSV line {lineno}: {e}", title="Invalid CSV", lineno=lineno
        ) from None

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
        if isinstance(self.value, _CsvRow):
            return _format_burp_request(self.value)
        if self.is_container:
            try:
                return json.dumps(self.value, indent=2, ensure_ascii=False, allow_nan=False)
            except RecursionError:
                raise ValueError("value is nested too deeply to format") from None
        return self._leaf_text

    @property
    def display_value(self):
        if isinstance(self.value, _CsvRow) and "URL" in self.value and "Request Method" in self.value:
            status = self.value.get("Status Code", "")
            disp = _sanitize_display(f"[{status}] {self.value['Request Method']} {self.value['URL']}")
            return disp if len(disp) <= 500 else disp[:500] + "…"
        if isinstance(self.value, dict):
            return f"{len(self.value)} keys"
        if isinstance(self.value, list):
            return f"{len(self.value)} items"
        disp = _sanitize_display(self._leaf_text)
        return disp if len(disp) <= 500 else disp[:500] + "…"

    @property
    def child_count(self):
        return len(self.value) if self.is_container else 0

    def iter_children(self, start=0, stop=None):
        """Child nodes from index `start` up to `stop`, created lazily."""
        if isinstance(self.value, dict):
            return (JsonNode(str(k), v) for k, v in islice(self.value.items(), start, stop))
        if isinstance(self.value, list):
            end = len(self.value) if stop is None else min(stop, len(self.value))
            return (JsonNode(f"[{i}]", self.value[i]) for i in range(start, end))
        return iter(())

    def children(self):
        return list(self.iter_children())

    def bounded_text(self, limit):
        """raw_text cut to `limit` characters, as (text, truncated).

        Containers are serialized incrementally and serialization stops just past `limit`,
        so previewing the root of a 50 MB document costs about `limit` characters of work
        instead of a full json.dumps. Raises ValueError if the value can't be formatted.
        """
        if self.is_container and not isinstance(self.value, _CsvRow):
            encoder = json.JSONEncoder(indent=2, ensure_ascii=False, allow_nan=False)
            parts, size = [], 0
            try:
                for chunk in encoder.iterencode(self.value):
                    parts.append(chunk)
                    size += len(chunk)
                    if size > limit:
                        break
            except RecursionError:
                raise ValueError("value is nested too deeply to format") from None
            text = "".join(parts)
        else:
            text = self.raw_text
        if len(text) > limit:
            return text[:limit], True
        return text, False

    def matches_key(self, q):
        return bool(q) and q in self.key.lower()

    def matches_value(self, q):
        return not q or q in self._leaf_text.lower()

    def filter(self, q, depth=0, budget=None):
        """Matching subtree as (node, matched_children), or None.

        With a SearchBudget, stops collecting once the budget's match count is used up.
        """
        if depth > MAX_DEPTH or (budget is not None and budget.hit):
            return None
        if not q or self.matches_key(q):
            return (self, None) if budget is None or budget.take() else None
        if not self.is_container:
            if self.matches_value(q) and (budget is None or budget.take()):
                return (self, None)
            return None
        matched = []
        for child in self.iter_children():
            res = child.filter(q, depth + 1, budget)
            if res is not None:
                matched.append(res)
            if budget is not None and budget.hit:
                break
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

        try:
            if is_jsonl:
                data = []
                # Split on "\n" only: str.splitlines() also breaks on U+2028, U+0085, \f etc.,
                # which are legal inside JSON strings.
                for lineno, line in enumerate(text.split("\n"), 1):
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
                # JSON first: only text that is not valid JSON is considered as SAVER_LOGGER
                # CSV, so a JSON value that merely mentions "SAVER_LOGGER" stays JSON.
                try:
                    data = json.loads(text, parse_constant=_reject_nonstandard_constant)
                except ValueError:
                    if not _is_saver_logger_csv(text):
                        raise
                    data = _parse_saver_logger_csv(text, label=label)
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