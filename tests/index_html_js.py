# -*- coding: utf-8 -*-
"""Extract named declarations from templates/index.html without depending on order."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX_HTML = ROOT / "templates" / "index.html"

_FUNCTION_RE = re.compile(
    r"(^|\n)([ \t]*)(async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(",
)
_BINDING_RE = re.compile(
    r"(^|\n)([ \t]*)(?:const|let|var)\s+([A-Za-z_$][\w$]*)\b",
)
_REGEX_PREFIX_CHARS = set("([{,;:=!&|?~^%*+-<>")
_REGEX_PREFIX_WORDS = {
    "return",
    "case",
    "throw",
    "else",
    "do",
    "typeof",
    "void",
    "delete",
    "in",
    "of",
    "instanceof",
    "new",
    "yield",
    "await",
}


def read_index_html() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


def extract_index_js(html: str, *names: str) -> str:
    """Return the named functions/bindings from the gallery page source."""
    return "\n".join(extract_index_decl(html, name) for name in names)


def extract_index_decl(html: str, name: str) -> str:
    function_src = _extract_function(html, name)
    if function_src is not None:
        return function_src
    binding_src = _extract_binding(html, name)
    if binding_src is not None:
        return binding_src
    raise KeyError(f"index.html has no function or binding named {name!r}")


def extract_css_rule(html: str, selector: str) -> str:
    start = html.find(selector)
    if start < 0:
        raise KeyError(f"index.html has no CSS selector {selector!r}")
    brace = html.find("{", start)
    if brace < 0:
        raise KeyError(f"CSS selector {selector!r} has no rule body")
    end = _match_pair(html, brace, "{", "}")
    return html[start : end + 1]


def _extract_function(html: str, name: str) -> str | None:
    for match in _FUNCTION_RE.finditer(html):
        if match.group(4) != name:
            continue
        start = match.start(2)
        paren = match.end() - 1
        after_params = _match_pair(html, paren, "(", ")")
        brace = _skip_ws_and_comments(html, after_params + 1)
        if brace >= len(html) or html[brace] != "{":
            raise ValueError(f"function {name} has no body")
        end = _match_pair(html, brace, "{", "}")
        return html[start : end + 1]
    return None


def _extract_binding(html: str, name: str) -> str | None:
    for match in _BINDING_RE.finditer(html):
        if match.group(3) != name:
            continue
        start = match.start(2)
        end = _end_of_statement(html, match.end())
        return html[start:end].rstrip()
    return None


def _end_of_statement(source: str, index: int) -> int:
    i = index
    depth_paren = depth_brace = depth_bracket = 0
    while i < len(source):
        i = _skip_ws_and_comments(source, i)
        if i >= len(source):
            break
        ch = source[i]
        if ch in ("'", '"', "`"):
            i = _skip_string(source, i)
            continue
        if ch == "/" and _is_regex_start(source, i):
            i = _skip_regex(source, i)
            continue
        if ch == "(":
            depth_paren += 1
        elif ch == ")":
            depth_paren -= 1
        elif ch == "{":
            depth_brace += 1
        elif ch == "}":
            depth_brace -= 1
        elif ch == "[":
            depth_bracket += 1
        elif ch == "]":
            depth_bracket -= 1
        elif (
            ch == ";"
            and depth_paren == 0
            and depth_brace == 0
            and depth_bracket == 0
        ):
            return i + 1
        i += 1
    return len(source)


def _match_pair(source: str, open_index: int, opener: str, closer: str) -> int:
    if source[open_index] != opener:
        raise ValueError(f"expected {opener!r} at {open_index}")
    depth = 0
    i = open_index
    while i < len(source):
        i = _skip_ws_and_comments(source, i)
        if i >= len(source):
            break
        ch = source[i]
        if ch in ("'", '"', "`"):
            i = _skip_string(source, i)
            continue
        if ch == "/" and _is_regex_start(source, i):
            i = _skip_regex(source, i)
            continue
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError(f"unbalanced {opener}{closer} starting at {open_index}")


def _skip_ws_and_comments(source: str, index: int) -> int:
    i = index
    length = len(source)
    while i < length:
        ch = source[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "/" and i + 1 < length:
            nxt = source[i + 1]
            if nxt == "/":
                i += 2
                while i < length and source[i] not in "\r\n":
                    i += 1
                continue
            if nxt == "*":
                end = source.find("*/", i + 2)
                if end < 0:
                    return length
                i = end + 2
                continue
        break
    return i


def _skip_string(source: str, index: int) -> int:
    quote = source[index]
    i = index + 1
    length = len(source)
    if quote == "`":
        while i < length:
            ch = source[i]
            if ch == "\\":
                i += 2
                continue
            if ch == "`":
                return i + 1
            if ch == "$" and i + 1 < length and source[i + 1] == "{":
                i = _match_pair(source, i + 1, "{", "}") + 1
                continue
            i += 1
        return length
    while i < length:
        ch = source[i]
        if ch == "\\":
            i += 2
            continue
        if ch == quote:
            return i + 1
        i += 1
    return length


def _skip_regex(source: str, index: int) -> int:
    i = index + 1
    length = len(source)
    in_class = False
    while i < length:
        ch = source[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            in_class = True
        elif ch == "]" and in_class:
            in_class = False
        elif ch == "/" and not in_class:
            i += 1
            while i < length and source[i].isalpha():
                i += 1
            return i
        elif ch in "\r\n":
            return i
        i += 1
    return length


def _is_regex_start(source: str, index: int) -> bool:
    if index + 1 < len(source) and source[index + 1] in "/*":
        return False
    j = index - 1
    while j >= 0 and source[j] in " \t\r\n":
        j -= 1
    if j < 0:
        return True
    prev = source[j]
    if prev in _REGEX_PREFIX_CHARS:
        return True
    if prev.isalnum() or prev in "_$":
        k = j
        while k >= 0 and (source[k].isalnum() or source[k] in "_$"):
            k -= 1
        word = source[k + 1 : j + 1]
        return word in _REGEX_PREFIX_WORDS
    return False
