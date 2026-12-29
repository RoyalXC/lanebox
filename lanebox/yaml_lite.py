"""Pure-stdlib YAML subset parser for LaneBox declarative configs."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any


@dataclass(frozen=True)
class _Line:
    lineno: int
    indent: int
    text: str


def _strip_comment(line: str) -> str:
    in_sq = False
    in_dq = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_dq:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_dq = False
        elif in_sq:
            if ch == "'":
                in_sq = False
        else:
            if ch == '"':
                in_dq = True
            elif ch == "'":
                in_sq = True
            elif ch == "#" and (idx == 0 or line[idx - 1].isspace()):
                return line[:idx].rstrip()
    return line.rstrip()


def _find_unquoted_colon(text: str) -> int:
    in_sq = False
    in_dq = False
    escaped = False
    depth_sq = 0
    depth_br = 0
    for idx, ch in enumerate(text):
        if in_dq:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_dq = False
        elif in_sq:
            if ch == "'":
                in_sq = False
        else:
            if ch == '"':
                in_dq = True
            elif ch == "'":
                in_sq = True
            elif ch == "[":
                depth_sq += 1
            elif ch == "]":
                depth_sq = max(0, depth_sq - 1)
            elif ch == "{":
                depth_br += 1
            elif ch == "}":
                depth_br = max(0, depth_br - 1)
            elif ch == ":" and depth_sq == 0 and depth_br == 0:
                if idx + 1 == len(text) or text[idx + 1].isspace():
                    return idx
    return -1


def _split_flow_items(inner: str, lineno: int) -> list[str]:
    if not inner.strip():
        return []
    items: list[str] = []
    cur: list[str] = []
    in_sq = False
    in_dq = False
    escaped = False
    depth_sq = 0
    depth_br = 0
    for ch in inner:
        if in_dq:
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_dq = False
        elif in_sq:
            cur.append(ch)
            if ch == "'":
                in_sq = False
        else:
            if ch == '"':
                in_dq = True
                cur.append(ch)
            elif ch == "'":
                in_sq = True
                cur.append(ch)
            elif ch == "[":
                depth_sq += 1
                cur.append(ch)
            elif ch == "]":
                depth_sq = max(0, depth_sq - 1)
                cur.append(ch)
            elif ch == "{":
                depth_br += 1
                cur.append(ch)
            elif ch == "}":
                depth_br = max(0, depth_br - 1)
                cur.append(ch)
            elif ch == "," and depth_sq == 0 and depth_br == 0:
                items.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
    if in_sq or in_dq:
        raise ValueError(f"Line {lineno}: unterminated string in flow collection")
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _parse_scalar(raw: str, lineno: int) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if val.startswith('"'):
        if len(val) < 2 or not val.endswith('"'):
            raise ValueError(f"Line {lineno}: unterminated double-quoted string")
        out: list[str] = []
        i = 1
        end = len(val) - 1
        while i < end:
            ch = val[i]
            if ch == "\\" and i + 1 < end:
                nxt = val[i + 1]
                esc = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"', "/": "/"}
                out.append(esc.get(nxt, nxt))
                i += 2
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    if val.startswith("'"):
        if len(val) < 2 or not val.endswith("'"):
            raise ValueError(f"Line {lineno}: unterminated single-quoted string")
        return val[1:-1].replace("''", "'")
    if val.startswith("[") and val.endswith("]"):
        return [_parse_scalar(it, lineno) for it in _split_flow_items(val[1:-1], lineno)]
    if val.startswith("{") and val.endswith("}"):
        out_dict: dict[str, Any] = {}
        for item in _split_flow_items(val[1:-1], lineno):
            cpos = _find_unquoted_colon(item)
            if cpos == -1:
                raise ValueError(f"Line {lineno}: invalid flow mapping entry {item!r}")
            k = str(_parse_scalar(item[:cpos], lineno))
            out_dict[k] = _parse_scalar(item[cpos + 1 :], lineno)
        return out_dict

    low = val.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if val.isdigit() or (val.startswith("-") and val[1:].isdigit()):
        return int(val)
    try:
        if "." in val and not val.startswith("."):
            return float(val)
    except ValueError:
        pass
    return val


_BLOCK_HEADER_RE = re.compile(r"^(.*?(?::\s+|-\s+))([|>])([+-]?)$")


def _quote_block(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _fold_block(lines: list[str]) -> str:
    out: list[str] = []
    pending_newlines = 0
    for line in lines:
        if not line:
            pending_newlines += 1
            continue
        if out:
            out.append("\n" * pending_newlines if pending_newlines else " ")
        out.append(line)
        pending_newlines = 0
    return "".join(out)


def _render_block(style: str, chomp: str, lines: list[str]) -> str:
    text = "\n".join(lines) if style == "|" else _fold_block(lines)
    if chomp == "-":
        return text.rstrip("\n")
    if chomp == "+":
        return text + "\n"
    return text.rstrip("\n") + "\n" if text.strip() else ""


def _tokenize(text: str) -> list[_Line]:
    raw_lines = text.splitlines()
    tokens: list[_Line] = []
    idx = 0
    while idx < len(raw_lines):
        raw_line = raw_lines[idx]
        lineno = idx + 1
        idx += 1
        if "\t" in raw_line[: len(raw_line) - len(raw_line.lstrip(" \t"))]:
            raise ValueError(f"Line {lineno}: tabs are not allowed in YAML indentation")
        cleaned = _strip_comment(raw_line)
        stripped = cleaned.lstrip(" ")
        if not stripped:
            continue
        if stripped in ("---", "..."):
            continue
        indent = len(cleaned) - len(stripped)
        header = _BLOCK_HEADER_RE.match(stripped)
        if header:
            block_lines: list[str] = []
            while idx < len(raw_lines):
                nxt = raw_lines[idx]
                if nxt.strip() and len(nxt) - len(nxt.lstrip(" ")) <= indent:
                    break
                block_lines.append(nxt)
                idx += 1
            nonblank = [ln for ln in block_lines if ln.strip()]
            base = min((len(ln) - len(ln.lstrip(" ")) for ln in nonblank), default=indent + 2)
            content = [ln[base:] if ln.strip() else "" for ln in block_lines]
            value = _render_block(header.group(2), header.group(3), content)
            tokens.append(_Line(lineno=lineno, indent=indent, text=header.group(1) + _quote_block(value)))
            continue
        tokens.append(_Line(lineno=lineno, indent=indent, text=stripped))
    return tokens


def _parse_block(tokens: list[_Line], idx: int, base_indent: int) -> tuple[Any, int]:
    tok = tokens[idx]
    if tok.text == "-" or tok.text.startswith("- "):
        return _parse_list(tokens, idx, tok.indent)
    return _parse_dict(tokens, idx, base_indent)


def _parse_list(tokens: list[_Line], idx: int, base_indent: int) -> tuple[list[Any], int]:
    result: list[Any] = []
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok.indent < base_indent:
            break
        if tok.indent > base_indent:
            raise ValueError(f"Line {tok.lineno}: unexpected indentation inside list")
        if not (tok.text == "-" or tok.text.startswith("- ")):
            break
        rest = tok.text[1:].lstrip(" ")
        idx += 1
        if not rest:
            if idx < n and tokens[idx].indent > base_indent:
                val, idx = _parse_block(tokens, idx, tokens[idx].indent)
                result.append(val)
            else:
                result.append(None)
            continue

        cpos = _find_unquoted_colon(rest)
        if cpos != -1:
            key = str(_parse_scalar(rest[:cpos], tok.lineno))
            val_raw = rest[cpos + 1 :].strip()
            item_indent = tok.indent + (len(tok.text) - len(rest))
            item: dict[str, Any] = {}
            if val_raw:
                item[key] = _parse_scalar(val_raw, tok.lineno)
            elif idx < n and tokens[idx].indent > item_indent:
                sub_val, idx = _parse_block(tokens, idx, tokens[idx].indent)
                item[key] = sub_val
            elif idx < n and tokens[idx].indent == item_indent and (
                tokens[idx].text == "-" or tokens[idx].text.startswith("- ")
            ):
                sub_val, idx = _parse_list(tokens, idx, item_indent)
                item[key] = sub_val
            else:
                item[key] = {}

            if idx < n and tokens[idx].indent > base_indent:
                extra, idx = _parse_dict(tokens, idx, tokens[idx].indent)
                item.update(extra)
            result.append(item)
        else:
            result.append(_parse_scalar(rest, tok.lineno))
    return result, idx


def _parse_dict(tokens: list[_Line], idx: int, base_indent: int) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok.indent < base_indent:
            break
        if tok.indent > base_indent:
            raise ValueError(f"Line {tok.lineno}: unexpected indentation")
        if tok.text == "-" or tok.text.startswith("- "):
            break
        cpos = _find_unquoted_colon(tok.text)
        if cpos == -1:
            raise ValueError(f"Line {tok.lineno}: expected 'key: value', got {tok.text!r}")
        key = str(_parse_scalar(tok.text[:cpos], tok.lineno))
        val_raw = tok.text[cpos + 1 :].strip()
        idx += 1
        if val_raw:
            result[key] = _parse_scalar(val_raw, tok.lineno)
        elif idx < n and tokens[idx].indent > base_indent:
            val, idx = _parse_block(tokens, idx, tokens[idx].indent)
            result[key] = val
        elif idx < n and tokens[idx].indent == base_indent and (
            tokens[idx].text == "-" or tokens[idx].text.startswith("- ")
        ):
            val, idx = _parse_list(tokens, idx, base_indent)
            result[key] = val
        else:
            result[key] = {}
    return result, idx


def parse_yaml(text: str) -> dict[str, Any]:
    """Parse a YAML document into a top-level dictionary."""
    tokens = _tokenize(text)
    if not tokens:
        return {}
    data, idx = _parse_block(tokens, 0, tokens[0].indent)
    if idx != len(tokens):
        raise ValueError(f"Line {tokens[idx].lineno}: unexpected trailing content")
    if not isinstance(data, dict):
        raise ValueError("Top-level YAML document must be a mapping")
    return data
