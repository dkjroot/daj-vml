"""Context-typed injection-safe templates (`SqlQuery`, `HtmlFragment`, `SafeUrl`) and handle-relative `RelPath`."""

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re
import sqlite3
from urllib.parse import quote

from tree import At, Diagnostic


@dataclass(frozen=True)
class SqlQuery:
    """Parameterised SQL statement. No `Str -> SqlQuery` coercion exists (CWE-89 prevention)."""

    statement: str
    params: tuple[int | str | bytes, ...]

    def execute(self, conn: sqlite3.Connection) -> list[tuple]:
        return conn.execute(self.statement, self.params).fetchall()


@dataclass(frozen=True)
class HtmlFragment:
    """Context-escaped HTML markup. Interpolated `str` values are escaped; nested `HtmlFragment`s compose safely."""

    markup: str


@dataclass(frozen=True)
class SafeUrl:
    """Validated HTTP(S) URL with RFC 3986 percent-encoded path/query interpolations."""

    url: str


@dataclass(frozen=True)
class RelPath:
    """Handle-relative directory path rejecting traversal (`..`), absolute roots, drive prefixes and NULs (CWE-22)."""

    posix_rel: str


_HTML_ESCAPE_TABLE = str.maketrans({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#x27;",
})

_HOLE_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")


def _split_template(template: str) -> tuple[list[str], list[str]]:
    """Split a template into `(statics, hole_names)`, rejecting unclosed or malformed `{...}` braces."""
    statics: list[str] = []
    holes: list[str] = []
    pos = 0
    for m in _HOLE_RE.finditer(template):
        chunk = template[pos:m.start()]
        if "{" in chunk or "}" in chunk:
            raise Diagnostic("E-TEMPLATE-SYNTAX", At(1, pos + 1),
                             "malformed interpolation brace in context-typed template")
        statics.append(chunk)
        holes.append(m.group(1))
        pos = m.end()
    tail = template[pos:]
    if "{" in tail or "}" in tail:
        raise Diagnostic("E-TEMPLATE-SYNTAX", At(1, pos + 1),
                         "unclosed or invalid interpolation brace in context-typed template")
    statics.append(tail)
    return statics, holes


def sql_template(template: str, bindings: dict[str, object]) -> SqlQuery:
    """Compile `sql"..."` into a bound `SqlQuery`, rejecting quoted holes, comments, or multi-statement `;`."""
    if not isinstance(template, str):
        raise TypeError("sql_template requires a literal template string")
    statics, holes = _split_template(template)

    # Check static SQL skeleton: forbid `--` / `/*` comments, multi-statement `;` before end,
    # and forbid placing `{hole}` inside single or double quotes (parameters bind values, never string fragments!).
    in_single = False
    in_double = False
    out_parts: list[str] = []
    params: list[int | str | bytes] = []

    for idx, chunk in enumerate(statics):
        if "--" in chunk or "/*" in chunk:
            raise Diagnostic("E-SQL-TEMPLATE", At(1, 1), "SQL comments are forbidden in sql\"...\" templates")
        for ch in chunk:
            if ch == "'" and not in_double:
                in_single = not in_single
            elif ch == '"' and not in_single:
                in_double = not in_double
            elif ch == ";" and not in_single and not in_double:
                raise Diagnostic("E-SQL-TEMPLATE", At(1, 1),
                                 "semicolons / multi-statement batches are forbidden in sql\"...\" templates")
        out_parts.append(chunk)
        if idx < len(holes):
            if in_single or in_double:
                raise Diagnostic("E-SQL-QUOTED-HOLE", At(1, 1),
                                 f"SQL hole '{{{holes[idx]}}}' must not appear inside quotes; sql\"...\" binds parameters directly")
            h_name = holes[idx]
            if h_name not in bindings:
                raise Diagnostic("E-TEMPLATE-BIND", At(1, 1), f"missing SQL template binding '{h_name}'")
            val = bindings[h_name]
            if isinstance(val, bool):
                val = int(val)
            elif not isinstance(val, (int, str, bytes)):
                raise Diagnostic("E-SQL-TYPE", At(1, 1),
                                 f"SQL parameter '{h_name}' must be scalar int, Str, Bytes or bool")
            params.append(val)
            out_parts.append("?")

    if in_single or in_double:
        raise Diagnostic("E-SQL-TEMPLATE", At(1, 1), "unclosed quote in sql\"...\" template")

    return SqlQuery("".join(out_parts).strip(), tuple(params))


def html_template(template: str, bindings: dict[str, object]) -> HtmlFragment:
    """Compile `html"..."` with context-aware entity escaping and safe nested `HtmlFragment` composition."""
    statics, holes = _split_template(template)
    # Forbid `<script` or inline `on*=` event handlers in static markup or unquoted dangerous contexts!
    joined_static = "".join(statics).lower()
    if "<script" in joined_static or re.search(r"\bon[a-z]+\s*=", joined_static):
        raise Diagnostic("E-HTML-UNSAFE", At(1, 1),
                         "inline <script> tags and on*= event attributes are forbidden in html\"...\" templates")

    parts: list[str] = []
    for idx, chunk in enumerate(statics):
        parts.append(chunk)
        if idx < len(holes):
            h_name = holes[idx]
            if h_name not in bindings:
                raise Diagnostic("E-TEMPLATE-BIND", At(1, 1), f"missing HTML template binding '{h_name}'")
            val = bindings[h_name]
            # Check if hole immediately follows `=` in an unquoted attribute (`class={cls}`) -> wrap in quotes!
            attr_eq = chunk.rstrip().endswith("=")
            if isinstance(val, HtmlFragment):
                if attr_eq:
                    raise Diagnostic("E-HTML-CONTEXT", At(1, 1),
                                     f"nested HtmlFragment '{h_name}' cannot be placed inside an attribute value")
                rendered = val.markup
            else:
                escaped = str(val).translate(_HTML_ESCAPE_TABLE)
                rendered = f'"{escaped}"' if attr_eq else escaped
            parts.append(rendered)
    return HtmlFragment("".join(parts))


def url_template(template: str, bindings: dict[str, object]) -> SafeUrl:
    """Compile `url"..."` enforcing http(s) scheme and percent-encoding path vs query holes."""
    statics, holes = _split_template(template)
    head = statics[0].lstrip()
    if not (head.startswith("https://") or head.startswith("http://") or head.startswith("/")):
        raise Diagnostic("E-URL-SCHEME", At(1, 1),
                         "url\"...\" requires explicit https://, http://, or root-relative / scheme")
    if statics[0] == "" and holes:
        raise Diagnostic("E-URL-SCHEME", At(1, 1), "URL scheme/origin cannot come from an untrusted hole")

    parts: list[str] = []
    in_query = False
    for idx, chunk in enumerate(statics):
        if "?" in chunk:
            in_query = True
        parts.append(chunk)
        if idx < len(holes):
            h_name = holes[idx]
            if h_name not in bindings:
                raise Diagnostic("E-TEMPLATE-BIND", At(1, 1), f"missing URL template binding '{h_name}'")
            raw = str(bindings[h_name])
            # Encode all reserved delimiters including `/` in path segments and `&`/`=` in query values!
            parts.append(quote(raw, safe=""))
    return SafeUrl("".join(parts))


def parse_rel_path(raw: str) -> RelPath:
    """Validate a handle-relative path (rejecting `..`, drive letters, leading slashes, backslashes, NULs)."""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise Diagnostic("E-PATH-INVALID", At(1, 1), "relative path must be a non-empty NUL-free string")
    if any(ord(c) < 32 for c in raw):
        raise Diagnostic("E-PATH-INVALID", At(1, 1), "control characters are forbidden in relative paths")
    if "\\" in raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise Diagnostic("E-PATH-ESCAPE", At(1, 1), f"absolute, drive-prefixed or backslash path {raw!r} rejected")
    segments = raw.split("/")
    if any(seg in {"", ".", ".."} for seg in segments):
        raise Diagnostic("E-PATH-ESCAPE", At(1, 1), f"path traversal or empty segment in {raw!r} rejected")
    norm = str(PurePosixPath(*segments))
    return RelPath(norm)


def resolve_in_dir_handle(root_dir: Path, rel: RelPath) -> Path:
    """Resolve a validated `RelPath` under a `Dir` capability root, rejecting symlinks that escape `root_dir`."""
    if not isinstance(rel, RelPath):
        raise TypeError("Dir handle requires a validated RelPath, never a raw str")
    base = root_dir.resolve()
    candidate = (base / rel.posix_rel).resolve()
    if candidate != base and base not in candidate.parents:
        raise Diagnostic("E-PATH-ESCAPE", At(1, 1), "symlink or path escaped Dir capability boundary")
    return candidate
