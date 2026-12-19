import json
import re

from .models import MAX_DEPTH, _sanitize_display

DEFAULT_MAX_DIFFS = 5_000
_SIMPLE_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _fmt_val(value):
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
    elif value is None:
        text = "null"
    elif isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(value)
    text = _sanitize_display(text)
    return text if len(text) <= 200 else text[:200] + "…"


def _type_name(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return "string" if isinstance(value, str) else type(value).__name__


def _format_key_path(parent_path, key):
    key_str = str(key)
    if _SIMPLE_KEY_RE.match(key_str):
        return f"{parent_path}.{key_str}"
    return f"{parent_path}[{json.dumps(key_str, ensure_ascii=False)}]"


def diff_json(left, right, max_diffs=DEFAULT_MAX_DIFFS):
    diffs = []
    truncated = False

    def _walk(a, b, path, depth):
        nonlocal truncated
        if len(diffs) >= max_diffs:
            truncated = True
            return
        if depth > MAX_DEPTH:
            diffs.append(("changed", path, "<max depth>", "<max depth>"))
            return
        if type(a) is not type(b):
            diffs.append(
                ("type_changed", path, f"{_type_name(a)}: {_fmt_val(a)}", f"{_type_name(b)}: {_fmt_val(b)}")
            )
            return
        if isinstance(a, dict):
            for key in sorted(set(a.keys()) | set(b.keys()), key=str):
                if len(diffs) >= max_diffs:
                    truncated = True
                    return
                child_path = _format_key_path(path, key)
                if key not in a:
                    diffs.append(("added", child_path, "", _fmt_val(b[key])))
                elif key not in b:
                    diffs.append(("removed", child_path, _fmt_val(a[key]), ""))
                else:
                    _walk(a[key], b[key], child_path, depth + 1)
            return
        if isinstance(a, list):
            for i in range(max(len(a), len(b))):
                if len(diffs) >= max_diffs:
                    truncated = True
                    return
                child_path = f"{path}[{i}]"
                if i >= len(a):
                    diffs.append(("added", child_path, "", _fmt_val(b[i])))
                elif i >= len(b):
                    diffs.append(("removed", child_path, _fmt_val(a[i]), ""))
                else:
                    _walk(a[i], b[i], child_path, depth + 1)
            return
        if a != b:
            diffs.append(("changed", path, _fmt_val(a), _fmt_val(b)))

    _walk(left, right, "$", 0)
    return diffs, truncated