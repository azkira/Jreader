from array import array
import difflib
import json
import re

from .models import MAX_DEPTH, _sanitize_display

DEFAULT_MAX_DIFFS = 5_000
# How much work (roughly, loop steps) the minimal line diff may take before falling back to
# difflib's faster but less precise matcher: a few seconds of pure Python at most.
_MAX_LINE_DIFF_WORK = 5_000_000
_SIMPLE_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _fmt_val(value):
    if isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False)
        except RecursionError:
            text = "<nested too deeply to show>"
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


def _same_type(a, b):
    # CSV request rows are a dict subclass; compare them like any other object.
    if isinstance(a, dict) and isinstance(b, dict):
        return True
    return type(a) is type(b)


def _deep_equal(a, b):
    """Equality with the same type rules as diff_json, without recursion (any depth)."""
    stack = [(a, b)]
    while stack:
        x, y = stack.pop()
        if not _same_type(x, y):
            return False
        if isinstance(x, dict):
            if x.keys() != y.keys():
                return False
            stack.extend((x[k], y[k]) for k in x)
        elif isinstance(x, list):
            if len(x) != len(y):
                return False
            stack.extend(zip(x, y))
        elif x != y:
            return False
    return True


def _split_lines(text):
    # Split on "\n" only, like editors number lines: str.splitlines() also breaks on
    # \f, \v, U+2028 etc., which would shift every line number after them.
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in lines]


def diff_json(left, right, max_diffs=DEFAULT_MAX_DIFFS):
    diffs = []
    truncated = False

    def _walk(a, b, path, depth):
        nonlocal truncated
        if len(diffs) >= max_diffs:
            truncated = True
            return
        if depth > MAX_DEPTH:
            # Too deep to walk further: report the subtree as a whole, and only if it differs.
            if not _deep_equal(a, b):
                diffs.append(("changed", path, "<max depth>", "<max depth>"))
            return
        if not _same_type(a, b):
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


def _myers_matching_blocks(a, b, max_work):
    """Matching blocks (i, j, size) of a minimal edit script turning a into b.

    Myers' O(ND) algorithm. Returns None once it has spent about max_work steps, so very
    different inputs fall back to a cheaper matcher instead of taking minutes.
    """
    n, m = len(a), len(b)
    if n == 0 or m == 0:
        return []
    max_d = n + m
    offset = max_d + 1
    v = array("i", [0]) * (2 * max_d + 3)  # v[offset + k]: furthest x reached on diagonal k
    trace = []  # trace[d]: v for diagonals -d..d as it was before step d
    work = 0
    for d in range(max_d + 1):
        trace.append(v[offset - d : offset + d + 1])
        work += 2 * d + 1
        for k in range(-d, d + 1, 2):
            if k == -d or (k != d and v[offset + k - 1] < v[offset + k + 1]):
                x = v[offset + k + 1]
            else:
                x = v[offset + k - 1] + 1
            y = x - k
            start = x
            while x < n and y < m and a[x] == b[y]:
                x += 1
                y += 1
            work += 1 + x - start
            v[offset + k] = x
            if x >= n and y >= m:
                return _myers_backtrack(trace, x, y)
        if work > max_work:
            return None
    return None


def _myers_backtrack(trace, x, y):
    blocks = []
    for d in range(len(trace) - 1, 0, -1):
        prev = trace[d]  # prev[k + d] is diagonal k
        k = x - y
        if k == -d or (k != d and prev[k - 1 + d] < prev[k + 1 + d]):
            prev_k = k + 1  # came down: b[prev_y] was inserted
            prev_x = prev[prev_k + d]
            mid_x = prev_x
        else:
            prev_k = k - 1  # came right: a[prev_x] was deleted
            prev_x = prev[prev_k + d]
            mid_x = prev_x + 1
        if x > mid_x:
            blocks.append((mid_x, mid_x - k, x - mid_x))
        x, y = prev_x, prev_x - prev_k
    if x > 0:
        blocks.append((0, 0, x))
    blocks.reverse()
    return blocks


def _line_change_opcodes(a, b):
    """Non-equal difflib-style opcodes (tag, i1, i2, j1, j2) turning line list a into b.

    Common leading and trailing lines are trimmed, then the rest is diffed with Myers'
    algorithm, which finds a minimal set of changes. difflib.SequenceMatcher on its own
    misaligns text with many repeated lines, so one edit can show up as hundreds of
    changed lines; it is only used when the inputs differ too much for Myers to be quick.
    """
    n, m = len(a), len(b)
    lo = 0
    while lo < n and lo < m and a[lo] == b[lo]:
        lo += 1
    hi = 0
    while hi < n - lo and hi < m - lo and a[n - 1 - hi] == b[m - 1 - hi]:
        hi += 1
    mid_a, mid_b = a[lo : n - hi], b[lo : m - hi]

    blocks = _myers_matching_blocks(mid_a, mid_b, _MAX_LINE_DIFF_WORK)
    if blocks is None:
        blocks = [tuple(blk) for blk in difflib.SequenceMatcher(None, mid_a, mid_b).get_matching_blocks()]
    blocks = [(i + lo, j + lo, size) for i, j, size in blocks if size]
    blocks.append((n - hi, m - hi, 0))

    i = j = lo
    for ai, bj, size in blocks:
        if i < ai and j < bj:
            yield ("replace", i, ai, j, bj)
        elif i < ai:
            yield ("delete", i, ai, j, bj)
        elif j < bj:
            yield ("insert", i, ai, j, bj)
        i, j = ai + size, bj + size


def diff_text_lines(left_text, right_text, left_name="File A", right_name="File B", max_diffs=DEFAULT_MAX_DIFFS):
    left_lines = _split_lines(left_text)
    right_lines = _split_lines(right_text)
    diffs = []
    truncated = False

    for tag, i1, i2, j1, j2 in _line_change_opcodes(left_lines, right_lines):
        if len(diffs) >= max_diffs:
            truncated = True
            break

        if tag == "replace":
            span = max(i2 - i1, j2 - j1)
            for offset in range(span):
                if len(diffs) >= max_diffs:
                    truncated = True
                    break
                has_l = (i1 + offset) < i2
                has_r = (j1 + offset) < j2
                if has_l and has_r:
                    left, right = left_lines[i1 + offset], right_lines[j1 + offset]
                    if left == right:
                        continue
                    loc = f"L{i1 + offset + 1} → L{j1 + offset + 1}"
                    diffs.append(("changed", loc, _fmt_val(left), _fmt_val(right)))
                elif has_l:
                    diffs.append(("removed", f"{left_name}:L{i1 + offset + 1}", _fmt_val(left_lines[i1 + offset]), ""))
                else:
                    diffs.append(("added", f"{right_name}:L{j1 + offset + 1}", "", _fmt_val(right_lines[j1 + offset])))
        elif tag == "delete":
            for i in range(i1, i2):
                if len(diffs) >= max_diffs:
                    truncated = True
                    break
                diffs.append(("removed", f"{left_name}:L{i + 1}", _fmt_val(left_lines[i]), ""))
        elif tag == "insert":
            for j in range(j1, j2):
                if len(diffs) >= max_diffs:
                    truncated = True
                    break
                diffs.append(("added", f"{right_name}:L{j + 1}", "", _fmt_val(right_lines[j])))

    return diffs, truncated
