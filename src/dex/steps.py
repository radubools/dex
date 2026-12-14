"""What a task's steps say in its Activity: each tool call, in words.

The title a tool event carries. The event keeps the call exactly as it was
made (its input), and the UI opens on it; this only decides the one line shown:

- **Paths** are cut to what tells them apart (`short_path`):
  - inside the task's own package: relative to it (`pipeline/build.py`);
  - elsewhere in its project: relative to the project (`other-pkg/x.json`);
  - in another project: `project/...`;
  - in the dex checkout: `dex/...`, and a skill's work copy `skill-work/...`;
  - the temp directory: `tmp/...`; the home directory: `~/...`;
  - an interpreter from a venv or toolchain: its bare name.
  Whatever is still long keeps its first and last two parts.
- **Commands** are parsed as a shell would split them (quotes, `$(…)`,
  heredocs, `&&` `||` `;` `|`, redirects, `for`/`while` loops). Then:
  - scaffolding is dropped: `cd X &&`, variable assignments, `timeout`,
    `nohup`, `echo ---` separators, `2>/dev/null`;
  - each program says what it does: cat reads, `sed -n` reads lines,
    `sed -i` edits, grep searches, ls lists, find finds, `python x.py` runs
    x.py, `python -c`/heredoc runs a snippet on the files it names, and so on;
  - in a pipeline the reading end speaks for it, unless a later stage
    interprets the data (python, node, jq), a closing `wc -l` counts, or a
    closing `xargs` runs something that changes the files (rm, mv, sed -i …);
  - several commands are joined with "then", with "(+N more)" past two;
    the same action on several things is said once ("List a, b, c").
- **The agent's own summary** (a command's `description`) wins when there
  is one, with its paths cut the same way.

`step_title(name, input, title, output_dir=…, project=…)` is the entry point.
`scripts/backfill_step_titles.py` rewrites the titles of stored events with it.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, replace
from typing import Any

A = re.ASCII


class Path_(str):
    """A path in a step's line (already shortened)."""


class Code(str):
    """Literal text in a step's line: a pattern, a URL, a query."""


Part = str  # plain words, a Path_, or a Code


def _obj(p: Any) -> bool:
    return isinstance(p, (Path_, Code))


@dataclass
class Ctx:
    output_dir: str | None = None
    project: str | None = None


# ------------------------------------------------------------------ JS-like helpers


def js_str(v: Any) -> str:
    """A value as JavaScript's String() spells it (inputs arrive as JSON)."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        if math.isnan(v):
            return "NaN"
        if v.is_integer() and abs(v) < 1e21:
            return str(int(v))
        return repr(v)
    if isinstance(v, list):
        return ",".join("" if x is None else js_str(x) for x in v)
    if isinstance(v, dict):
        return "[object Object]"
    return str(v)


def _truthy(v: Any) -> bool:
    """JavaScript truthiness: an empty list or dict is true, an empty string is not."""
    if isinstance(v, (list, dict)):
        return True
    return bool(v) and not (isinstance(v, float) and math.isnan(v))


def _coalesce(i: dict[str, Any], *keys: str) -> Any:
    """`a ?? b ?? c`: the first key that is present and not null."""
    for k in keys:
        if i.get(k) is not None:
            return i[k]
    return None


def _at(xs: list[str], i: int) -> str | None:
    return xs[i] if 0 <= i < len(xs) else None


def _index(xs: list[str], x: str) -> int:
    try:
        return xs.index(x)
    except ValueError:
        return -1


# ------------------------------------------------------------------ paths


@dataclass
class Roots:
    project: str | None
    pkg: str | None
    dex: str | None


def _roots(ctx: Ctx) -> Roots:
    d = re.sub(r"/+$", "", ctx.output_dir or "")
    m = re.search(r"^(.*?)/(?:dex-)?assets/([^/]+)(?:/([^/]+))?", d)
    if not m:
        # A relative output directory: project/package.
        rel = re.search(r"^([^/.~][^/]*)/([^/]+)$", d)
        project = ctx.project if ctx.project is not None else (rel.group(1) if rel else None)
        return Roots(project, rel.group(2) if rel else None, None)
    return Roots(ctx.project if ctx.project is not None else m.group(2), m.group(3), m.group(1))


MAX_PATH = 56


def _elide(p: str) -> str:
    """Keeps the first part and the last two when a path is still too long to read at a glance."""
    segs = p.split("/")

    def cut(i: int, seg: str) -> str:
        limit = 60 if i == len(segs) - 1 and re.search(r"\.\w{1,6}$", seg, A) else 34
        return f"{seg[:20]}…{seg[-10:]}" if len(seg) > limit else seg

    p = "/".join(cut(i, s) for i, s in enumerate(segs))
    if len(p) <= MAX_PATH:
        return p
    parts = p.split("/")
    if len(parts) <= 3:
        return p
    tail = "/".join(parts[-2:])
    return re.sub(r"^//", "/", f"{parts[0] or '/'}/…/{tail}")


def short_path(path: str, ctx: Ctx | None = None) -> str:
    """A path as it is shown: as short as the rules above allow, never changed in meaning."""
    ctx = ctx or Ctx()
    if path is None:
        raise TypeError("no path")
    p = re.sub(r"^['\"]|['\"]$", "", path.strip())
    if not p:
        return p
    roots = _roots(ctx)
    # ~/ is the home the dex checkout lives in, when that is known.
    hm = re.search(r"^(/(?:Users|home)/[^/]+)/", f"{roots.dex}/" if roots.dex else "")
    home = hm.group(1) if hm else None
    if home and (p == "~" or p.startswith("~/")):
        p = home + p[1:]
    trailing = len(p) > 1 and p.endswith("/")
    p = re.sub(r"/+$", "", p) or "/"
    slash = "/" if trailing else ""

    # An interpreter or a tool out of a venv or a toolchain: its name says it.
    b = re.search(r"/(?:\.?venv|node_modules/\.bin|\.local|opt/homebrew|usr(?:/local)?)(?:/[^/]+)*/bin/([^/]+)$", p)
    if b:
        return b.group(1)

    # The temp directory, however it is spelled.
    t = re.search(r"^(?:\$\{?TMPDIR\}?|/private/tmp|/tmp|/private/var/folders/[^/]+/[^/]+/T|/var/folders/[^/]+/[^/]+/T)(?:/(.*))?$", p, re.S)
    if t:
        return _elide(re.sub(r"/$", "", f"tmp/{t.group(1) or ''}")) + slash

    # Projects and packages, wherever the assets tree is mounted.
    a = re.search(r"^(?:.*/)?(?:dex-)?assets/([^/]+)(?:/(.*))?$", p, re.S)
    if a and (p.startswith("/") or p.startswith("~")):
        project, rest = a.group(1), a.group(2) or ""
        if project == roots.project:
            if roots.pkg and (rest == roots.pkg or rest.startswith(f"{roots.pkg}/")):
                shown = f"{roots.pkg}/" if rest == roots.pkg else rest[len(roots.pkg) + 1:]
            else:
                shown = rest or project
        else:
            shown = f"{project}/{rest}" if rest else project
        return _elide(re.sub(r"/$", "", shown) or shown) + ("/" if trailing or shown.endswith("/") else "")

    # The dex checkout: a skill's work copy, then the rest of it.
    dm = re.search(r"^((?:/Users|/home)/[^/]+/dex|~/dex)(?:/|$)", p)
    dex_root = roots.dex if roots.dex is not None else (dm.group(1) if dm else None)
    if dex_root and (p == dex_root or p.startswith(f"{dex_root}/")):
        rest = p[len(dex_root) + 1:]
        w = re.search(r"^\.dex/skill-work/[^/]+/work/(.*)$", rest, re.S)
        if w:
            return _elide(f"skill-work/{w.group(1)}") + slash
        return _elide(f"dex/{rest}" if rest else "dex/") + ("/" if trailing and rest else "")

    h = re.search(r"^(?:/Users|/home)/[^/]+(?:/(.*))?$", p, re.S)
    if h:
        return _elide(f"~/{h.group(1)}" if h.group(1) else "~") + slash
    return _elide(p) + slash


# An absolute or home path inside free text (not part of a URL).
PATH_IN_TEXT = re.compile(
    r"(?<![\w:/.~$])(?:~|\$\{?TMPDIR\}?|/(?=Users/|home/|Volumes/|private/|var/|tmp/|opt/|usr/))"
    r"[\w.@%+~=,*?{}\[\]-]*(?:/[\w.@%+~=,*?{}\[\]-]*)+",
    A,
)


def trim_paths(text: str, ctx: Ctx | None = None) -> str:
    """Every absolute path in a piece of text, shortened (an agent's own summary, a status line)."""
    return PATH_IN_TEXT.sub(lambda m: short_path(m.group(0), ctx), text)


def _looks_like_path(arg: str | None) -> bool:
    """Whether an argument names a file or directory rather than being a word or an option."""
    if not arg or arg.startswith("-") or re.search(r"^[a-z][\w+.-]*://", arg, A | re.I):
        return False
    return bool(
        re.search(r"^(?:/|~/|\.{1,2}/|\$\{?TMPDIR)", arg)
        or "/" in arg
        or re.search(r"^[\w.@-]+\.[A-Za-z0-9]{1,6}$", arg, A)
    )


# ------------------------------------------------------------------ shell


@dataclass
class Word:
    text: str
    quoted: bool


@dataclass
class Op:
    op: str


@dataclass
class Heredoc:
    heredoc: str


@dataclass
class Redirect:
    op: str
    target: str


@dataclass
class Simple:
    """One simple command: its words, its redirects, and a heredoc body if it has one."""
    words: list[Word] = field(default_factory=list)
    redirects: list[Redirect] = field(default_factory=list)
    heredoc: str | None = None
    raw: str = ""


@dataclass
class Pipe:
    pipeline: list[Simple]


@dataclass
class Loop:
    keyword: str
    head: str
    body: list[Any]
    raw: str


def _lex(src: str) -> list[Any]:
    """Splits a command line into words, operators and heredoc bodies. Forgiving:
    the input is often cut short (at 600 characters), so an unclosed quote or
    heredoc runs to the end instead of failing."""
    out: list[Any] = []
    pending: list[tuple[str, bool]] = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c == "\n":
            # Heredoc bodies start on the line after their `<<WORD`.
            i += 1
            for delim, strip in pending:
                lines: list[str] = []
                while i < n:
                    end = src.find("\n", i)
                    line = src[i: n if end == -1 else end]
                    i = n if end == -1 else end + 1
                    if (re.sub(r"^\t+", "", line) if strip else line).strip() == delim:
                        break
                    lines.append(line)
                out.append(Heredoc("\n".join(lines)))
            pending = []
            out.append(Op("\n"))
            continue
        if c in " \t":
            i += 1
            continue
        if c == "\\" and src[i + 1: i + 2] == "\n":
            i += 2
            continue
        if c == "#":
            # A comment runs to the end of the line.
            while i < n and src[i] != "\n":
                i += 1
            continue
        three, two = src[i: i + 3], src[i: i + 2]
        if three == "<<-" or (two == "<<" and three != "<<<"):
            j = i + (3 if three == "<<-" else 2)
            while src[j: j + 1] == " ":
                j += 1
            m = re.match(r"(['\"]?)([\w.-]+)\1", src[j:], A)
            if m:
                pending.append((m.group(2), three == "<<-"))
                i = j + len(m.group(0))
                out.append(Op("<<"))
                continue
            i = j
        if two in ("&&", "||", ">>", "2>", "&>", ";;"):
            if two in ("2>", "&>"):
                # 2>&1, 2>/dev/null, &>file: a redirect, kept as one operator.
                m = re.match(r"(?:2>>?|&>>?)(&\d)?", src[i:], A)
                assert m
                out.append(Op(m.group(0)))
                i += len(m.group(0))
                continue
            out.append(Op(two))
            i += 2
            continue
        if c in ";|&<>(){}":
            # `{` and `}` are grouping only on their own; elsewhere they are text (a brace expansion).
            nxt = src[i + 1] if i + 1 < n else " "
            if not (c in "{}" and not re.match(r"[\s;]", nxt)):
                out.append(Op(c))
                i += 1
                continue
        # A word: runs of unquoted text, quoted strings and $(…) until a space or an operator.
        text, quoted = "", False
        while i < n:
            d = src[i]
            if d in " \t\n":
                break
            if d in ";|&<>()" and not (d == "<" and src[i + 1: i + 2] == "("):
                break
            if d == "\\":
                text += src[i + 1: i + 2]
                i += 2
                continue
            if d == "'":
                quoted = True
                end = src.find("'", i + 1)
                text += src[i + 1: n if end == -1 else end]
                i = n if end == -1 else end + 1
                continue
            if d == '"':
                quoted = True
                j = i + 1
                while j < n and src[j] != '"':
                    j += 2 if src[j] == "\\" else 1
                text += re.sub(r'\\(["\\$`])', r"\1", src[i + 1: min(j, n)])
                i = min(j + 1, n)
                continue
            if d == "$" and src[i + 1: i + 2] == "(":
                depth, j = 0, i + 1
                while j < n:
                    if src[j] == "(":
                        depth += 1
                    elif src[j] == ")":
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                text += src[i: min(j + 1, n)]
                i = min(j + 1, n)
                continue
            text += d
            i += 1
        if text or quoted:
            out.append(Word(text, quoted))
    for _ in pending:
        out.append(Heredoc(""))
    return out


LOOPS = {"for": "done", "while": "done", "until": "done", "if": "fi", "case": "esac", "select": "done"}
_REDIRECTS = (">", ">>", "<", "2>", "2>>", "&>", "&>>")


def _parse(tokens: list[Any], src: str) -> list[Any]:
    """The command list a token stream holds: pipelines, and loops with their bodies."""
    k = 0

    def is_op(t: Any, op: str | None = None) -> bool:
        return isinstance(t, Op) and (op is None or t.op == op)

    def tok(j: int) -> Any:
        return tokens[j] if 0 <= j < len(tokens) else None

    def simple() -> Simple | None:
        nonlocal k
        s = Simple()
        while k < len(tokens):
            t = tokens[k]
            if isinstance(t, Word):
                s.words.append(t)
                k += 1
                continue
            if isinstance(t, Heredoc):
                s.heredoc = t.heredoc
                k += 1
                continue
            op = t.op
            if op in _REDIRECTS:
                k += 1
                target = tok(k)
                s.redirects.append(Redirect(op, target.text if isinstance(target, Word) else ""))
                if isinstance(target, Word):
                    k += 1
                continue
            if op.startswith("2>&") or re.match(r"^2>>?&\d$", op):
                k += 1
                continue
            if op == "<<":
                k += 1
                if isinstance(tok(k), Word):
                    k += 1
                continue
            if op == "&" and isinstance(tok(k + 1), Word) and re.match(r"^\d$", tok(k + 1).text):
                k += 2
                continue
            break
        s.raw = " ".join(w.text for w in s.words)
        return s if s.words or s.heredoc is not None else None

    def pipeline() -> list[Simple]:
        nonlocal k
        stages: list[Simple] = []
        while True:
            # A subshell or group is read as its first command.
            while is_op(tok(k), "(") or is_op(tok(k), "{"):
                k += 1
            s = simple()
            if s:
                stages.append(s)
            while is_op(tok(k), ")") or is_op(tok(k), "}"):
                k += 1
            if is_op(tok(k), "|"):
                k += 1
                continue
            return stages

    def lst(until: str | None = None) -> list[Any]:
        nonlocal k
        items: list[Any] = []
        while k < len(tokens):
            t = tokens[k]
            if isinstance(t, Op) and t.op in ("&&", "||", ";", "\n", "&", ";;", ")", "}"):
                k += 1
                continue
            if isinstance(t, Word) and until and t.text == until and not t.quoted:
                k += 1
                return items
            # The other words of an if or a loop (else, elif, then, do) only join its parts.
            if isinstance(t, Word) and not t.quoted and t.text in ("else", "elif", "then", "do", "in", "esac", "fi", "done"):
                k += 1
                continue
            if isinstance(t, Word) and not t.quoted and t.text in LOOPS:
                keyword = t.text
                k += 1
                head: list[str] = []
                while k < len(tokens):
                    tk = tokens[k]
                    if isinstance(tk, Word) and tk.text in ("do", "then", "in") and keyword != "for":
                        break
                    if isinstance(tk, Word) and tk.text == ("then" if keyword == "if" else "do"):
                        break
                    if isinstance(tk, Word):
                        head.append(tk.text)
                    elif is_op(tk, ";") or is_op(tk, "\n"):
                        head.append(";")
                    k += 1
                k += 1  # do / then
                body = lst(LOOPS[keyword])
                items.append(Loop(keyword, " ".join(head), body, src))
                continue
            p = pipeline()
            if p:
                items.append(Pipe(p))
            else:
                k += 1
        return items

    return lst()


# ------------------------------------------------------------------ describing commands


def _base(w: str) -> str:
    return re.sub(r"^.*/", "", w, flags=re.S)


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _quote(s: str, mx: int = 48) -> str:
    one = re.sub(r"\s+", " ", s).strip()
    return f"{one[: mx - 1]}…" if len(one) > mx else one


def _prose(s: str, ctx: Ctx, mx: int = 70) -> str:
    """Free text in a step (a message, a question): one line, its paths cut short."""
    return _quote(trim_paths(s, ctx), mx)


def _pattern(p: str) -> str:
    """A pattern as grep reads it: `a\\|b` alternatives shown as `a | b`."""
    return p.replace("\\|", " | ")


@dataclass
class Said:
    """What one simple command does: its parts, and a verb used to join it with others like it."""
    verb: str
    parts: list[str]
    paths: list[str] | None = None
    noise: bool = False


_ASSIGN_HEAD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _unwrap(words: list[str]) -> list[str]:
    """Words before the program that change nothing about what it does."""
    w = list(words)
    while True:
        if not w:
            return w
        head = _base(w[0])
        if _ASSIGN_HEAD.match(w[0]):
            w = w[1:]
            continue
        if head == "env":
            w = w[1:]
            while w and w[0].startswith("-"):
                w = w[1:]
            continue
        if head in ("timeout", "gtimeout"):
            w = w[1:]
            while w and w[0].startswith("-"):
                w = w[1 if "=" in w[0] else 2:]
            w = w[1:]
            continue
        if head in ("nohup", "time", "exec", "command", "sudo", "nice", "caffeinate", "stdbuf"):
            w = w[1:]
            while w and w[0].startswith("-"):
                w = w[1:]
            continue
        if head == "uv" and _at(w, 1) == "run":
            w = w[2:]
            while w and w[0].startswith("-"):
                w = w[1:]
            continue
        if head == "xargs":
            w = w[1:]
            while w and w[0].startswith("-"):
                w = w[2 if len(w[0]) == 2 and re.match(r"[nILPsd]", w[0][1]) else 1:]
            continue
        return w


def _operands(args: list[str], with_value: str = "") -> list[str]:
    """The operands left once a command's flags (and their values) are skipped."""
    out: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            out.extend(args[i + 1:])
            break
        if a.startswith("--"):
            if "=" not in a and a in with_value:
                i += 1
            i += 1
            continue
        if a.startswith("-") and len(a) > 1 and not re.match(r"^-\d", a):
            if len(a) == 2 and a[-1] in with_value:
                i += 1
            i += 1
            continue
        out.append(a)
        i += 1
    return out


def _path_part(p: str | None, ctx: Ctx) -> str:
    return Path_(short_path(p, ctx))  # type: ignore[arg-type]


def _path_list(paths: list[str], ctx: Ctx, mx: int = 3) -> list[str]:
    """Several paths as one run of parts: "a, b and 3 more"."""
    out: list[str] = []
    for i, p in enumerate(paths[:mx]):
        if i:
            out.append(", ")
        out.append(_path_part(p, ctx))
    if len(paths) > mx:
        out.append(f" and {len(paths) - mx} more")
    return out


_FILES_IN = re.compile(
    r"(['\"`])((?:/|~/|\$\{?TMPDIR\}?/|\.{1,2}/)?[\w.@%+~-]+(?:/[\w.@%+~-]*)*\."
    r"(?:json|jsonl|md|txt|py|js|mjs|ts|tsx|csv|tsv|html|css|yaml|yml|toml|xml|png|jpg|jpeg|svg|glb|gltf|wav|mp3|mp4|pdf|docx|xlsx|sqlite|db|log))\1",
    A,
)


def _files_in(code: str) -> list[str]:
    """The files a script names: quoted strings that look like paths, by their short names."""
    seen: dict[str, None] = {}
    for m in _FILES_IN.finditer(code):
        f = m.group(2)
        # A one-part path with a leading slash was joined onto a variable ('…' + '/report.json').
        seen[f[1:] if re.match(r"^/[^/]+$", f) else f] = None
    return list(seen)


_WRITES = re.compile(r"write_text|write_bytes|\.write\(|open\([^)]*,\s*['\"][wa]|json\.dump\(|writeFileSync|writeFile\(|\.save\(|shutil\.(copy|move)|unlink\(|rmtree")


def _snippet(lang: str, code: str, ctx: Ctx, before: list[str] | None = None) -> Said:
    """A Python or Node snippet: "Run a Python snippet on glossary.json"."""
    files = [*(before or []), *_files_in(code)]
    writes = bool(_WRITES.search(code))
    parts: list[str] = [f"Run a {lang} snippet"]
    if files:
        parts += [" writing " if writes else " on ", *_path_list([re.sub(r"^\./", "", f) for f in files], ctx, 2)]
    elif writes:
        parts.append(" that writes files")
    return Said(f"run {lang}", parts)


def _describe_simple(s: Simple, ctx: Ctx, piped: list[str] | None = None) -> Said | None:
    words = _unwrap([w.text for w in s.words])
    out = next((r for r in s.redirects if r.op in (">", ">>", "&>")), None)
    into = out if out and not re.match(r"^/dev/(null|stdout|stderr)$", out.target) else None
    if not words:
        if s.heredoc is not None and into:
            return Said("write", ["Append to " if into.op == ">>" else "Write ", _path_part(into.target, ctx)], [into.target])
        return None
    prog = _base(words[0])
    said = _program(prog, words[1:], s, ctx, piped or [])
    if not said:
        return None
    # Output saved somewhere: said after what made it.
    if into and said.verb not in ("write", "append"):
        said.parts += [" → appended to " if into.op == ">>" else " → ", _path_part(into.target, ctx)]
    return said


def _write_into(into: Redirect, ctx: Ctx) -> Said:
    return Said("append" if into.op == ">>" else "write", ["Append to " if into.op == ">>" else "Write ", _path_part(into.target, ctx)], [into.target])


def _program(prog: str, args: list[str], s: Simple, ctx: Ctx, piped: list[str]) -> Said | None:
    """The rules for each program. None: nothing worth a line (a separator echo, `true`)."""

    def ops(with_value: str = "") -> list[str]:
        return _operands(args, with_value)

    flags = " ".join(a for a in args if a.startswith("-"))
    into = next((r for r in s.redirects if r.op in (">", ">>")), None)

    if re.match(r"^python[\d.]*$", prog) or prog == "pypy3":
        m = _index(args, "-m")
        first = next((j for j, a in enumerate(args) if not a.startswith("-") or a in ("-m", "-c")), -1)
        if m != -1 and m == first:
            mod = _at(args, m + 1) or ""
            rest = args[m + 2:]
            if mod == "pytest":
                targets = [t for t in _operands(rest, "-k-m-p-n--maxfail--deselect-o--tb") if _looks_like_path(t)]
                k = _index(rest, "-k")
                parts: list[str] = ["Run tests"]
                if targets:
                    parts += [" in ", *_path_list(targets, ctx, 2)]
                if k != -1 and _at(rest, k + 1):
                    parts += [" matching ", Code(_quote(rest[k + 1], 40))]
                return Said("test", parts)
            if mod in ("py_compile", "compileall"):
                return Said("check", ["Check the syntax of ", *_path_list([a for a in _operands(rest) if _looks_like_path(a)], ctx, 2)])
            if mod == "json.tool":
                o = _operands(rest)
                return Said("read", ["Pretty-print JSON", *([" from ", _path_part(o[0], ctx)] if o and o[0] else [])])
            if mod == "http.server":
                o = _operands(rest)
                return Said("serve", ["Serve files over HTTP", *([" on port ", o[0]] if o and o[0] else [])])
            if mod == "pip":
                return Said("install", [f"pip {' '.join(rest[:3])}".strip()])
            if mod == "manim":
                src = [a for a in _operands(rest, "-o-r-q") if _looks_like_path(a)]
                return Said("render", ["Render an animation", *([" from ", _path_part(src[0], ctx)] if src else [])])
            return Said("run", ["Run ", Code(mod), *_args_tail(rest, ctx)])
        c = _index(args, "-c")
        if c != -1:
            return _snippet("Python", _at(args, c + 1) or "", ctx, piped)
        script = next((a for a in ops() if a != "-"), None)
        if not script or "-" in args:
            return _snippet("Python", s.heredoc or "", ctx, piped)
        return Said("run", ["Run ", _path_part(script, ctx), *_args_tail(args[args.index(script) + 1:], ctx)])
    if prog in ("node", "bun", "deno", "tsx", "ts-node"):
        e = next((j for j, a in enumerate(args) if a in ("-e", "--eval", "-p", "--print")), -1)
        if e != -1:
            return _snippet("Node", _at(args, e + 1) or "", ctx, piped)
        if "--check" in args or "-c" in args:
            return Said("check", ["Check the syntax of ", *_path_list([a for a in ops() if _looks_like_path(a)], ctx, 2)])
        script = next((a for a in ops("--input-type--import--require-r") if a != "-"), None)
        if not script or "-" in args:
            return _snippet("Node", s.heredoc or "", ctx, piped)
        return Said("run", ["Run ", _path_part(script, ctx), *_args_tail(args[args.index(script) + 1:], ctx)])
    if prog in ("npx", "pnpx") or (prog == "pnpm" and _at(args, 0) == "exec"):
        rest = _operands(args[1:] if prog == "pnpm" else args, "-p--package")
        tool = _at(rest, 0) or ""
        tool_args = rest[1:]
        if tool in ("vitest", "jest", "mocha"):
            return _tests_in(tool_args, ctx)
        if tool == "playwright" and _at(tool_args, 0) == "test":
            t = _tests_in(tool_args[1:], ctx)
            return replace(t, parts=["Run browser tests", *t.parts[1:]])
        if tool == "tsc":
            return Said("check", ["Type-check", *([" ", _path_part(_at(args, args.index("-p") + 1) or "", ctx)] if "-p" in args else [])])
        if tool == "vite" and _at(tool_args, 0) == "build":
            return Said("build", ["Build with Vite"])
        if tool == "vite":
            return Said("serve", ["Start the Vite dev server"])
        if tool in ("eslint", "prettier"):
            on = [a for a in tool_args if _looks_like_path(a)]
            return Said("check", [f"Run {tool}", *([" on ", *_path_list(on, ctx, 2)] if on else [])])
        return Said("run", ["Run ", Code(tool), *_args_tail(tool_args, ctx)])
    if prog in ("npm", "pnpm", "yarn"):
        sub = _at(args, 0) or ""
        if sub in ("test", "t"):
            return Said("test", ["Run the tests"])
        if sub == "run" or (prog == "yarn" and sub and sub not in ("install", "add")):
            script = next((a for j, a in enumerate(args) if j > 0 and not a.startswith("-")), "") if sub == "run" else sub
            return Said("run", ["Run the ", Code(script), " script"])
        if sub in ("install", "i", "ci", "add"):
            pkgs = _operands(args[1:])
            return Said("install", ["Install ", Code(_quote(" ".join(pkgs), 40))] if pkgs else ["Install dependencies"])
        return Said("run", [Code(f"{prog} {_quote(' '.join(args), 40)}")])
    if prog == "pytest":
        return _tests_in(args, ctx, "Run tests")
    if prog in ("cat", "bat", "less", "more"):
        files = [f for f in ops() if f != "-"]
        if not files and s.heredoc is not None and into:
            return _write_into(into, ctx)
        if not files:
            return None
        return Said("read", ["Read ", *_path_list(files, ctx)], files)
    if prog in ("head", "tail"):
        files = [f for f in ops("-n-c") if not re.match(r"^[-+]\d+$", f)]
        n_idx = next((j for j, a in enumerate(args) if a == "-n" or re.match(r"^-n?\d+$", a) or a.startswith("-n")), -1)
        count = None if n_idx == -1 else (_at(args, n_idx + 1) if args[n_idx] == "-n" else re.sub(r"^-n?", "", args[n_idx]))
        if n_idx == -1:
            count = ""
        if "-c" in args:
            count = ""
        follow = prog == "tail" and bool(re.search(r"-\w*f", flags, A))
        if not files:
            return None
        if count and re.match(r"^\+?\d+$", count):
            lines = (f"the first {count} lines of " if prog == "head" else
                     f"from line {count[1:]} of " if count.startswith("+") else f"the last {count} lines of ")
        else:
            lines = "the start of " if prog == "head" else "the end of "
        return Said("watch" if follow else "read", ["Follow " if follow else f"Read {lines}", *_path_list(files, ctx)], files)
    if prog in ("sed", "gsed"):
        in_place = any(re.match(r"^-i", a) or a == "--in-place" for a in args)
        exprs: list[str] = []
        rest = []
        i = 0
        while i < len(args):
            if args[i] in ("-e", "--expression"):
                i += 1
                exprs.append(_at(args, i) or "")
                i += 1
                continue
            if args[i] == "-i" and _at(args, i + 1) == "":
                i += 2
                continue
            if args[i].startswith("-"):
                i += 1
                continue
            rest.append(args[i])
            i += 1
        if not exprs and rest:
            exprs.append(rest.pop(0))
        files = rest
        if in_place:
            return Said("edit", ["Edit ", *_path_list(files, ctx)], files)
        e0 = exprs[0] if exprs else ""
        rng = re.match(r"^(\d+)(?:,(\d+|\$))?p$", e0)
        if "-n" in args and rng:
            lines = (f"from line {rng.group(1)}" if rng.group(2) == "$" else f"lines {rng.group(1)}–{rng.group(2)}") if rng.group(2) else f"line {rng.group(1)}"
            if not files:
                return None
            return Said("read", [f"Read {lines} of ", *_path_list(files, ctx)], files)
        if "-n" in args and e0.endswith("p") and files:
            am = re.match(r"^/(.+?)/", e0, re.S)
            addr = am.group(1) if am else None
            if addr:
                return Said("read", ["Read the part matching ", Code(_quote(addr, 32)), " of ", *_path_list(files, ctx)], None)
            return Said("read", ["Read part of ", *_path_list(files, ctx)], files)
        if not files:
            return None
        return Said("transform", ["Transform ", *_path_list(files, ctx), " with ", Code(_quote(e0, 30))])
    if prog in ("grep", "egrep", "fgrep", "rg", "ag", "zgrep"):
        pat: str | None = None
        rest = []
        i = 0
        while i < len(args):
            a = args[i]
            if a in ("-e", "--regexp"):
                # `pat ?? args[++i]`: a second -e leaves its pattern to be read as a file.
                if pat is None:
                    i += 1
                    pat = _at(args, i) or ""
                i += 1
                continue
            if a in ("-A", "-B", "-C", "-m", "--max-count", "-g", "--glob", "-t", "--type", "--include", "--exclude", "--exclude-dir", "-f"):
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            if pat is None:
                pat = a
            else:
                rest.append(a)
            i += 1
        count = bool(re.match(r"^-\w*c", flags, A)) or "--count" in args
        names = bool(re.match(r"^-\w*l", flags, A)) or "--files-with-matches" in args or any(re.match(r"^-[a-zA-Z]*l[a-zA-Z]*$", a) for a in args)
        verb = "Count " if count else "Find files with " if names else "Search for "
        shown = _pattern(pat or "") if prog == "grep" and "E" not in flags else (pat or "")
        parts = [verb, Code(_quote(trim_paths(shown, ctx), 40))]
        if rest:
            parts += [" in ", *_path_list(rest, ctx, 2)]
        elif piped:
            parts += [" in ", *_path_list(piped, ctx, 2)]
        elif prog == "rg" or re.search(r"-\w*r", flags, A | re.I):
            parts.append(" here")
        return Said("search", parts, rest)
    if prog in ("ls", "tree", "exa", "eza"):
        paths = ops("-I-L--ignore")
        return Said("list", ["List ", *_path_list(paths, ctx)] if paths else ["List this folder"], paths if paths else ["."])
    if prog in ("find", "fd"):
        # find's folders come before its first test; a test after -not or ! is what it leaves out.
        first_test = next((j for j, a in enumerate(args) if a.startswith("-") or a in ("(", "!")), -1)
        where = [a for a in args if not a.startswith("-")] if prog == "fd" else args[: len(args) if first_test == -1 else first_test]
        name = next((j for j, a in enumerate(args)
                     if a in ("-name", "-iname", "-path", "-ipath", "-regex") and (args[j - 1] if j > 0 else "") not in ("-not", "!")), -1)
        parts = ["Find "]
        if prog == "fd" and where and where[0]:
            parts += [Code(where[0]), " in ", *_path_list(where[1:] or ["."], ctx, 2)]
        else:
            parts.append(Code(_at(args, name + 1) or "") if name != -1 else "folders" if "d" in args and "-type" in args else "files")
            if where and where[0] != ".":
                parts += [" in ", *_path_list(where, ctx, 2)]
        if "-delete" in args:
            parts[0] = "Delete "
        return Said("find", parts)
    if prog == "wc":
        files = ops()
        what = "lines" if "-l" in args else "words" if "-w" in args else "bytes" if "-c" in args else "lines, words and bytes"
        if not files:
            return None
        return Said("count", [f"Count {what} in ", *_path_list(files, ctx)], files)
    if prog in ("echo", "printf"):
        text = " ".join(_operands(args)).strip()
        if into:
            return _write_into(into, ctx)
        # A separator between outputs (=== --- a blank line) says nothing.
        if not re.search(r"[A-Za-z0-9$]", text) or (
            re.match(r"^[=\-#*~\s]*[A-Za-z0-9 _./:$-]*[=\-#*~\s]*$", text) and len(text) < 30 and re.search(r"^[=\-#*~]|[=\-#*~]$", text)
        ):
            return Said("print", [], noise=True)
        return Said("print", ["Print ", Code(_quote(trim_paths(text, ctx), 40))], noise=True)
    if prog == "tee":
        return Said("write", ["Append to " if "-a" in args else "Write ", *_path_list(ops(), ctx)])
    if prog == "touch":
        return Said("create", ["Create ", *_path_list(ops(), ctx)])
    if prog == "mkdir":
        return Said("create folder", ["Create the folder ", *_path_list(ops("-m"), ctx)])
    if prog in ("rm", "rmdir", "trash", "unlink"):
        files = ops()
        return Said("delete", ["Delete ", *_path_list(files, ctx)], files)
    if prog in ("cp", "mv", "rsync", "ln", "ditto"):
        files = ops("-t--target-directory-e")
        dest = files.pop() if files else ""
        verb = "Move" if prog == "mv" else "Link" if prog == "ln" else "Sync" if prog == "rsync" else "Copy"
        if not files:
            return Said(verb.lower(), [f"{verb} ", _path_part(dest, ctx)])
        return Said(verb.lower(), [f"{verb} ", *_path_list(files, ctx, 2), " to ", _path_part(dest, ctx)])
    if prog in ("chmod", "chown"):
        # The mode is the first operand; what follows are the files it applies to.
        operands = ops()
        return Said("permissions", ["Change permissions of ", *_path_list(operands[1:], ctx)] if operands[1:] else ["Change permissions"])
    if prog in ("cd", "pushd"):
        return Said("go", ["Go to ", _path_part(_at(args, 0) if _at(args, 0) is not None else "~", ctx)], noise=True)
    if prog == "pwd":
        return Said("pwd", ["Show the current folder"], noise=True)
    if prog in ("vitest", "jest", "mocha"):
        return _tests_in(args, ctx)
    if prog == "playwright" and _at(args, 0) == "test":
        t = _tests_in(args[1:], ctx)
        return replace(t, parts=["Run browser tests", *t.parts[1:]])
    if prog.startswith("$") and _at(args, 0) and _looks_like_path(args[0]):
        return Said("run", ["Run ", _path_part(args[0], ctx), *_args_tail(args[1:], ctx)])
    if prog in ("xcodegen", "xcrun"):
        return Said("build", [Code(_quote(f"{prog} {' '.join(args)}", 50))])
    if prog in ("popd", "true", "false", ":", "set", "export", "unset", "clear", "wait", "exit", "return", "shift", "local"):
        return None
    if prog == "sleep":
        a0 = _at(args, 0) or ""
        unit = " s" if re.match(r"^[0-9]+(\.[0-9]+)?$", a0) else ""
        return Said("wait", [f"Wait {a0}{unit}"], noise=True)
    if prog in ("source", "."):
        return Said("load", ["Load settings from ", _path_part(_at(args, 0) or "", ctx)])
    if prog in ("bash", "sh", "zsh"):
        c = _index(args, "-c") if "-c" in args else _index(args, "-lc")
        if c != -1:
            return _describe_command_said(_at(args, c + 1) or "", ctx)
        o = ops()
        return Said("run", ["Run ", _path_part(o[0], ctx)]) if o and o[0] else Said("run", ["Run a shell script"])
    if prog == "git":
        return _git_said(args, ctx)
    if prog == "gh":
        return Said("github", ["GitHub: ", Code(_quote(" ".join(args[:3]), 40))])
    if prog in ("curl", "wget", "http", "xh"):
        url = next((a for a in args if re.match(r"^https?://|^localhost|^127\.0\.0\.1", a)), None)
        if url is None:
            url = next((a for a in args if re.match(r"^\$\{?\w+\}?$", a, A)), "")
        method = (_at(args, args.index("-X") + 1) if "-X" in args else
                  "POST" if any(re.match(r"^(-d|--data|--data-raw|--json|-F|--form)", a) for a in args) else "")
        save = _at(args, args.index("-o") + 1) if "-o" in args else "a file" if "-O" in args else ""
        parts = ["Send " + method + " to " if method and method != "GET" else "Fetch ", Code(_quote(re.sub(r"^https?://", "", url), 60))]
        if save and save != "/dev/null":
            parts += [" → ", "a file" if save == "a file" else _path_part(save, ctx)]
        return Said("fetch", parts)
    if prog == "jq":
        o = ops("--arg--argjson")
        files = o[1:]
        flt = o[0] if o else ""
        on = files or piped
        return Said("query json", ["Query JSON", *([" in ", *_path_list(on, ctx, 2)] if files or piped else []), " with ", Code(_quote(flt, 32))])
    if prog in ("diff", "cmp", "comm"):
        pl = _path_list(ops("-U-u"), ctx, 2)
        return Said("compare", ["Compare ", *[" and " if j == len(pl) - 2 and type(p) is str and p == ", " else p for j, p in enumerate(pl)]])
    if prog in ("sort", "uniq", "cut", "tr", "awk", "gawk", "column", "nl", "rev", "paste", "fold", "shuf"):
        files = ops("-F-v")[1:] if prog in ("awk", "gawk") else ops("-k-t-f-d")
        if not files:
            return None
        return Said("read", ["Process " if prog in ("awk", "gawk") else "Read ", *_path_list(files, ctx, 2)], files)
    if prog in ("stat", "du", "file", "md5", "shasum", "sha256sum", "md5sum", "xxd", "hexdump", "od", "strings"):
        what = {"stat": "Check the details of ", "du": "Check the size of ", "file": "Check the type of ", "strings": "Read the text in ",
                "xxd": "Read the bytes of ", "hexdump": "Read the bytes of ", "od": "Read the bytes of "}
        files = ops("-f-d")
        return Said("inspect", [what.get(prog, "Checksum "), *_path_list(files or ["."], ctx, 2)])
    if prog in ("ffprobe", "mediainfo", "exiftool", "identify"):
        return Said("inspect", ["Inspect ", *_path_list([a for a in ops("-v-show_entries-of-select_streams") if _looks_like_path(a)], ctx, 2)])
    if prog == "ffmpeg":
        inputs = [_at(args, j + 1) for j, a in enumerate(args) if a == "-i"]
        output = _at(args, len(args) - 1)
        return Said("convert", ["Convert ", *_path_list(inputs, ctx, 2),  # type: ignore[arg-type]
                                *([" to ", _path_part(output, ctx)] if _looks_like_path(output) and output not in inputs else [])])
    if prog in ("sips", "convert", "magick", "textutil", "pandoc", "soffice", "pdftotext", "qpdf", "pdftoppm"):
        # The output, when a flag names it (-o, -output, --out), goes after "to"; pdftotext's is its last operand.
        out_at = next((j for j, a in enumerate(args) if a in ("-o", "-output", "--out", "--output", "-O")), -1)
        named = None if out_at == -1 else _at(args, out_at + 1)
        files = [f for f in ops("-o--out--output-output-O-Z-z-s--resampleWidth--resampleHeight-c--format--convert-t-f") if _looks_like_path(f) and f != named]
        output = named
        if not files:
            files = [f for f in ops("-g-Z-z-s-o--out") if re.search(r"[\w*]\.\w+$", f, A)]
        # pdftotext, magick and convert write their last operand.
        if not output and prog in ("pdftotext", "magick", "convert") and len(files) >= 2:
            files, output = files[:-1], files[-1]
        if prog == "sips" and "-g" in args:
            return Said("inspect", ["Read the size of ", *_path_list(files, ctx, 2)])
        to = _at(args, args.index("-convert") + 1) if prog == "textutil" and "-convert" in args else None
        return Said("convert", [
            "Convert ", *_path_list(files, ctx, 2),
            *([f" to {'text' if to == 'txt' else to}"] if to else []),
            *([" in " if to else " to ", _path_part(output, ctx)] if output and _looks_like_path(output) else []),
        ])
    if prog in ("tar", "unzip", "zip", "gunzip", "gzip", "7z"):
        files = [f for f in ops("-f-C-d") if _looks_like_path(f)]
        making = prog in ("zip", "gzip") or (prog == "tar" and "c" in (_at(args, 0) or ""))
        return Said("archive", ["Pack " if making else "Unpack ", *_path_list(files, ctx, 2)])
    if prog == "open":
        return Said("open", ["Open ", *_path_list(ops("-a"), ctx, 2)])
    if prog in ("which", "type", "whereis", "command"):
        return Said("find", ["Find where ", Code(", ".join(a for a in args if not a.startswith("-"))), " is installed"])
    if prog in ("date", "cal"):
        return Said("check", ["Check the date and time"], noise=True)
    if prog in ("ps", "pgrep", "top", "htop", "jobs"):
        o = ops()
        return Said("check processes", ["Check running processes", *([" matching ", Code(_quote(o[-1] if o else "", 30))] if prog == "pgrep" else [])])
    if prog in ("lsof", "netstat", "nc", "ss"):
        port = re.search(r":(\d{2,5})\b|-z \S+ (\d{2,5})", " ".join(args), A)
        return Said("check ports", [f"Check what is on port {port.group(1) or port.group(2)}" if port else "Check open ports and files"])
    if prog in ("kill", "pkill", "killall"):
        o = ops("-s")
        what = f"process {', '.join(o)}" if prog == "kill" else "processes matching "
        return Said("stop", [f"Stop {what}", *([] if prog == "kill" else [Code(_quote(o[-1] if o else "", 30))])])
    if prog == "pm2":
        return Said("pm2", ["pm2: ", Code(_quote(" ".join(args), 40))])
    if prog in ("psql", "sqlite3", "mysql"):
        c = next((j for j, a in enumerate(args) if a in ("-c", "--command")), -1)
        if c != -1:
            sql = _at(args, c + 1)
        elif s.heredoc is not None:
            sql = s.heredoc
        else:
            sql = next((a for a in args if re.search(r"\b(select|insert|update|delete|create)\b", a, A | re.I)), "")
        return Said("query", ["Query the database", *([": ", Code(_quote(sql, 60))] if sql else [])])
    if prog in ("make", "cargo", "go", "swift", "xcodebuild", "cmake"):
        return Said("build", [Code(_quote(f"{prog} {' '.join(args)}", 50))])
    if prog in ("brew", "pip", "pip3", "uv"):
        rest = args[1:] if prog == "uv" and _at(args, 0) == "pip" else args
        sub = _at(rest, 0) or ""
        pkgs = _operands(rest[1:], "--python-p-r--index-url-e")
        if re.match(r"^(install|add|sync)$", sub):
            return Said("install", ["Install ", Code(_quote(" ".join(pkgs), 40))] if pkgs else ["Install dependencies"])
        return Said(prog, [Code(_quote(trim_paths(f"{prog} {' '.join(rest)}", ctx), 50))])
    if prog in ("say", "afplay"):
        return Said("play", ["Play audio"])
    if prog in ("test", "[", "[["):
        e = next((j for j, a in enumerate(args) if re.match(r"^-[efsdx]$", a)), -1)
        if e != -1 and _at(args, e + 1):
            return Said("check", ["Check that ", _path_part(args[e + 1], ctx), " is a folder" if args[e] == "-d" else " exists"])
        return Said("check", ["Check a condition"], noise=True)
    if prog in ("seq", "yes", "basename", "dirname", "realpath", "readlink"):
        return None
    if prog in ("tmux", "screen"):
        return Said("terminal", [f"{prog}: ", Code(_quote(" ".join(args), 40))])
    if prog in ("claude", "opencode", "codex"):
        return Said("ask", [f"Run {prog}"])
    # A script run by its path.
    if re.match(r"^\.{0,2}/", prog) or re.search(r"\.(sh|py|mjs|js|rb)$", prog):
        return Said("run", ["Run ", _path_part(s.words[0].text, ctx), *_args_tail(args, ctx)])
    # Anything else: the command itself, with its paths cut short.
    return Said(prog, [Code(_quote(trim_paths(" ".join([prog, *args]), ctx), 60))])


def _args_tail(args: list[str], ctx: Ctx) -> list[str]:
    """A run's arguments, shortened: paths cut, the whole kept to a glance."""
    shown = " ".join(short_path(a, ctx) if _looks_like_path(a) else a for a in args if a != "2>&1")
    return [" ", Code(_quote(shown, 40))] if shown else []


def _tests_in(args: list[str], ctx: Ctx, label: str = "Run tests") -> Said:
    targets = [a for a in _operands([a for a in args if a != "run"], "-t-k--reporter--config-c-g--grep--project") if _looks_like_path(a)]
    t = next((j for j, a in enumerate(args) if a in ("-t", "-k", "-g", "--grep", "--testNamePattern")), -1)
    parts: list[str] = [label]
    if targets:
        parts += [" in ", *_path_list(targets, ctx, 2)]
    if t != -1 and _at(args, t + 1):
        parts += [" matching ", Code(_quote(args[t + 1], 40))]
    return Said("test", parts)


_GIT = {
    "status": "Check git status", "diff": "Show changes", "log": "Show git history", "show": "Show a commit", "add": "Stage",
    "commit": "Commit", "push": "Push", "pull": "Pull", "fetch": "Fetch from the remote", "checkout": "Switch to", "switch": "Switch to",
    "branch": "List branches", "stash": "Stash changes", "merge": "Merge", "rebase": "Rebase", "reset": "Reset", "restore": "Restore",
    "worktree": "Manage worktrees", "blame": "Show who changed", "clone": "Clone", "init": "Start a repository", "ls-files": "List tracked files",
    "grep": "Search the repository for", "rm": "Remove from git", "mv": "Move in git", "tag": "Tag", "rev-parse": "Look up a revision",
    "apply": "Apply a patch",
}


def _git_said(args: list[str], ctx: Ctx) -> Said:
    rest = args
    while _at(rest, 0) in ("-C", "-c"):
        rest = rest[2:]
    sub = _at(rest, 0) or ""
    more = rest[1:]
    parts: list[str] = [_GIT.get(sub, f"git {sub}")]
    paths = [a for a in _operands(more, "-m-n--format--pretty--since--until--author-U") if _looks_like_path(a)]
    if sub == "commit":
        m = _index(more, "-m")
        if m != -1:
            parts += [": ", Code(_quote(_at(more, m + 1) or "", 50))]
    elif sub == "grep":
        parts += [" ", Code(_quote(_at(_operands(more, "-e"), 0) or "", 30))]
    elif sub in ("checkout", "switch", "merge", "rebase", "push", "pull", "clone", "tag"):
        target = _at(_operands(more, "-b-B-c"), 1 if sub in ("push", "pull") else 0)
        if target is None:
            target = _at(_operands(more), 0)
        if target:
            parts += [" ", Code(_quote(target, 40))]
    elif paths:
        parts += [" ", *_path_list(paths, ctx, 2)]
    elif sub in ("show", "diff"):
        ref = _at(_operands(more, "--format--pretty-U"), 0)
        if ref:
            parts += [" ", Code(_quote(ref, 24))]
    return Said(f"git {sub}", parts)


def _describe_pipeline(p: list[Simple], ctx: Ctx) -> Said | None:
    """A pipeline: the stage that says what it is for speaks for it."""
    if len(p) == 1:
        return _describe_simple(p[0], ctx)
    progs = [_base(_at(_unwrap([w.text for w in s.words]), 0) or "") for s in p]
    # Something that interprets the data (python, node, jq) says what is done with it,
    # and the files read into it say what it is done on.
    interp = next((j for j, x in enumerate(progs) if j > 0 and (re.match(r"^python[\d.]*$", x) or x in ("node", "jq", "psql"))), -1)
    if interp != -1:
        fed: list[str] = []
        for s in p[:interp]:
            d = _describe_simple(s, ctx)
            fed += (d.paths if d and d.paths is not None else [])
        return _describe_simple(p[interp], ctx, fed)
    first = _describe_simple(p[0], ctx)
    if not first:
        return next((d for d in (_describe_simple(s, ctx) for s in p[1:]) if d), None)
    last = progs[-1]
    last_words = [w.text for w in p[-1].words]
    # `cmd | xargs X` runs X on what cmd found. The unwrapped program (X) says
    # what happens to them — a `rm` there must not be hidden behind the `find`
    # before it — and the stage before says where the files come from.
    if _base(_at(last_words, 0) or "") == "xargs":
        tail = _describe_simple(p[-1], ctx)
        if tail:
            tail.parts = [x for x in tail.parts if str(x) != ""]
        if tail and tail.parts:
            from_where = f" (from {progs[-2]})"
            if type(tail.parts[-1]) is str:
                tail.parts[-1] = tail.parts[-1].rstrip() + from_where
            else:
                tail.parts.append(from_where)
            return tail
    if last == "wc" and "-l" in last_words:
        first.parts.append(" (counted)")
    gi = next((j for j, x in enumerate(progs) if j > 0 and x in ("grep", "rg") and not any(re.match(r"^-\w*[vc]", w.text, A) for w in p[j].words)), -1)
    if gi != -1 and last != "wc":
        g = _describe_simple(p[gi], ctx)
        pat = next((x for x in g.parts if isinstance(x, Code)), None) if g else None
        if pat is not None and first.verb != "search":
            first.parts += [" for ", pat]
    return first


_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_VAR = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")


def _substitute(text: str, vars: dict[str, str]) -> str:
    return _VAR.sub(lambda m: vars.get(m.group(1), m.group(0)), text) if vars else text


def _mentions_sleep(items: list[Any]) -> bool:
    """Whether a loop's body sleeps anywhere (it is a wait, then)."""
    def texts(x: Any) -> list[str]:
        if isinstance(x, Pipe):
            return [t for s in x.pipeline for t in [*(w.text for w in s.words), *(r.target for r in s.redirects), s.heredoc or "", s.raw]]
        if isinstance(x, Loop):
            return [x.keyword, x.head, x.raw, *(t for b in x.body for t in texts(b))]
        return []
    return any(re.search(r"\bsleep\b", t, A) for b in items for t in texts(b))


def _describe_item(item: Any, ctx: Ctx, vars: dict[str, str] | None = None) -> Said | None:
    """One item of a command list. Variables set earlier in the same command
    (`f=/path/x; tail $f`) are read back into later words, so a path said
    through a variable is said as the path. An assignment from `$(…)` says
    what that command does; any other assignment says nothing."""
    vars = {} if vars is None else vars
    if isinstance(item, Pipe):
        for stage in item.pipeline:
            for w in stage.words:
                w.text = _substitute(w.text, vars)
        only = item.pipeline[0] if len(item.pipeline) == 1 else None
        words = [w.text for w in only.words] if only else []
        assigns = words[1:] if words and words[0] in ("export", "local", "readonly") else words
        if only and assigns and all(_ASSIGN.match(w) for w in assigns):
            said: Said | None = None
            for a in assigns:
                m = _ASSIGN.match(a)
                assert m
                name, value = m.group(1), m.group(2)
                sub = re.match(r"^\$\((.*)\)$", value, re.S)
                if sub:
                    said = said or _describe_command_said(sub.group(1), ctx, vars)
                else:
                    vars[name] = value
            return said or Said("set", [f"Set {', '.join(_ASSIGN.match(a).group(1) for a in assigns)}"], noise=True)  # type: ignore[union-attr]
        return _describe_pipeline(item.pipeline, ctx)
    inner = [x for x in (_describe_item(b, ctx, dict(vars)) for b in item.body) if x and not x.noise]
    first = inner[0] if inner else None
    if item.keyword in ("for", "select"):
        m = re.match(r"^(\w+)\s+in\s+(.*?)\s*;?$", item.head, A)
        name = m.group(1) if m else ""
        lst = _substitute(m.group(2) if m else "", vars)
        words = [w for w in re.split(r"\s+", lst) if w]
        literal = bool(words) and not re.search(r"[$`(]", lst)
        # The same action on each item of a written-out list: said once, over all of them.
        ref = re.compile(r"\$\{?" + re.escape(name) + r"\}?")
        if (literal and first and first.paths and any(ref.search(p) for p in first.paths)
                and len(first.parts) == 1 + (len(first.paths) * 2 - 1)):
            expanded = [ref.sub(lambda _m, w=w: w, p) for w in words for p in first.paths]
            return Said(first.verb, [first.parts[0], *_path_list(expanded, ctx, 3)], expanded)
        glob = bool(re.search(r"[*?]", lst))
        count = _plural(len(words), "match" if glob else "item", "matches" if glob else "items") if literal else "each item"
        if not first:
            return Said("loop", [f"Loop over {count}"])
        return Said("loop", [f"For {count}: " if literal else "For each: ", *_lower_first(first.parts)])
    if item.keyword in ("while", "until"):
        head = _substitute(re.sub(r";\s*$", "", item.head), vars)
        if _mentions_sleep(item.body) or re.search(r"\bsleep\b", head, A):
            exists = re.search(r"(?:^|\s)-[fes]\s+(\S+)", head)
            if exists:
                return Said("wait", ["Wait until " if item.keyword == "until" else "Wait while ", _path_part(exists.group(1), ctx), " exists"])
            url = re.search(r"https?://\S+|localhost:\d+|127\.0\.0\.1:\d+", head)
            if url:
                return Said("wait", ["Wait until ", Code(re.sub(r"^https?://", "", url.group(0))), " answers"])
            cond = _describe_command_said(head, ctx, vars)
            return Said("wait", ["Wait until: ", *_lower_first(cond.parts)] if cond and not cond.noise else ["Wait for a condition"])
        return Said("loop", ["Repeat: ", *_lower_first(first.parts)] if first else ["Repeat"])
    # if / case: what it runs, or what it checks when what it runs says nothing.
    if first:
        return first
    cond = _describe_command_said(re.sub(r"^!\s*", "", _substitute(re.sub(r";\s*$", "", item.head), vars)), ctx, vars)
    return Said("check", ["Check: ", *_lower_first(cond.parts)]) if cond and not cond.noise else None


def _lower_first(parts: list[str]) -> list[str]:
    if parts and type(parts[0]) is str and re.match(r"^[A-Z][a-z]", parts[0]):
        return [parts[0][0].lower() + parts[0][1:], *parts[1:]]
    return list(parts)


def _join_said(all_: list[Said]) -> list[str]:
    """Joins what several commands do: the same action on several things once, then "then", then a count."""
    kept = [s for s in all_ if not s.noise and s.parts]
    lst = kept or [s for s in all_ if s.parts]
    if not lst:
        return []

    def simple(x: Said) -> bool:
        return x.paths is not None and len(x.parts) == 2 and type(x.parts[0]) is str and _obj(x.parts[1])

    def lead(x: Said) -> str:
        return x.parts[0] if type(x.parts[0]) is str else ""

    # The same verb on paths alone (List a; List b) is one line: List a, b.
    merged: list[Said] = []
    for s in lst:
        prev = merged[-1] if merged else None
        # Two looks at the same file (head, then tail) are one: Read the start and the end of a.
        if prev and prev.verb == s.verb and simple(prev) and simple(s) and ",".join(prev.paths or []) == ",".join(s.paths or []):
            a, b = lead(prev), lead(s)
            if a == b:
                continue
            vm = re.match(r"^\w+ ", a, A)
            if vm and b.startswith(vm.group(0)) and a.endswith(" of ") and b.endswith(" of "):
                merged[-1] = replace(prev, parts=[f"{a[:-4]} and {b[len(vm.group(0)):]}", prev.parts[1]])
                continue
        if (prev and prev.verb == s.verb and simple(s) and prev.paths is not None
                and all(i == 0 or type(p) is not str or p == ", " or re.match(r"^ and \d+ more$", p) for i, p in enumerate(prev.parts))):
            paths = list(dict.fromkeys([*prev.paths, *(s.paths or [])]))
            merged[-1] = replace(prev, paths=paths, parts=[prev.parts[0], *_path_list(paths, Ctx(), 3)])
            continue
        merged.append(s)
    out = list(merged[0].parts)
    if len(merged) >= 2:
        out += [", then ", *_lower_first(merged[1].parts)]
    if len(merged) > 2:
        out.append(f" (+{len(merged) - 2} more)")
    return out


def _describe_command_said(command: str, ctx: Ctx, vars: dict[str, str] | None = None) -> Said | None:
    vars = {} if vars is None else vars
    items = _parse(_lex(command), command)
    said = [x for x in (_describe_item(it, ctx, vars) for it in items) if x]
    if not said:
        return None
    return Said(said[0].verb, _join_said(said), noise=all(s.noise for s in said))


def describe_command(command: str, ctx: Ctx | None = None) -> list[str]:
    """A shell command in words."""
    ctx = ctx or Ctx()
    try:
        said = _describe_command_said(command, ctx)
        if said and said.parts:
            return said.parts
        if re.match(r"^\s*(true|:|wait)\s*$", command):
            return ["Do nothing"]
    except Exception:  # noqa: BLE001 - a parser that cannot read a command must not hide it
        pass
    first = command.strip().split("\n")[0]
    return [Code(_quote(trim_paths(first, ctx), 80))]


# ------------------------------------------------------------------ tools


def tool_name(name: str) -> tuple[str, str | None, bool]:
    """A tool's name as models spell it: `mcp__dex__start_task`, `oc:Read`, `oc:tools.dex.find_tasks`, `agy: run_command`.
    Returns the tool, its server, and whether the name was malformed."""
    malformed = bool(re.search(r"[<>\n]", name))
    n = re.sub(r"^(?:oc|agy)\s*:\s*", "", re.split(r"[<>\n]", name)[0].strip())
    server = None
    mcp = re.match(r"^mcp__([^_]+(?:_[^_]+)*)__(.+)$", n, re.S)
    if mcp:
        server, n = mcp.group(1), mcp.group(2)
    tools = re.match(r"^tools[.=]([\w-]+)[.=](.+)$", n, re.S | A)
    if tools:
        server, n = tools.group(1), tools.group(2)
    return n, server, malformed or not n


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return float(v)
    try:
        return float(str(v).strip() or 0)
    except ValueError:
        return math.nan


def _fmt(x: float) -> str:
    return js_str(x)


def _count_of(v: Any) -> int:
    """How many items a list argument holds, even as its repr ("['a', 'b']")."""
    if isinstance(v, list):
        return len(v)
    s = js_str(v).strip()
    if not s:
        return 0
    try:
        parsed = json.loads(s.replace("'", '"'))
        if isinstance(parsed, list):
            return len(parsed)
    except ValueError:
        pass
    return s.count(",") + 1


def _first_line(s: str) -> str:
    return s.strip().split("\n")[0]


def _capital(s: str) -> str:
    return s[0].upper() + s[1:] if s else s


def step_parts(name: str, data: dict[str, Any] | None, title: str = "", ctx: Ctx | None = None) -> list[str]:
    """A step in words: a tool call's name and input, as parts (words, `Path_`, `Code`)."""
    ctx = ctx or Ctx()
    i = data if isinstance(data, dict) else {}
    tool, server, malformed = tool_name(name)
    if malformed and not i:
        return ["A malformed tool call (", Code(_quote(name, 30)), ")"]
    # The agent's own summary of a command is the best line there is.
    description = js_str(i.get("description")).strip()
    command = js_str(_coalesce(i, "command", "cmd", "CommandLine", "commandLine"))
    file = js_str(_coalesce(i, "file_path", "filePath", "path", "AbsolutePath", "TargetFile"))
    get = lambda *keys: js_str(_coalesce(i, *keys))  # noqa: E731

    def line_range() -> str:
        offset, limit = _num(i.get("offset")), _num(i.get("limit"))
        if offset is not None and limit is not None:
            return f" (lines {_fmt(offset)}–{_fmt(offset + limit)})"
        if offset is not None:
            return f" (from line {_fmt(offset)})"
        if limit is not None:
            return f" (first {_fmt(limit)} lines)"
        return ""

    match tool:
        case "Bash" | "exec" | "shell" | "run" | "run_command" | "bash" | "execute_command":
            if description:
                return [trim_paths(_first_line(description), ctx)]
            if not command:
                return ["Run in " if tool == "run" and file else "Run a command", *([_path_part(file, ctx)] if file else [])]
            background = bool(re.match(r"^(true|True)$", js_str(i.get("run_in_background"))))
            return [*describe_command(command, ctx), *([" (in the background)"] if background else [])]
        case "Read" | "read" | "read_file" | "view_file":
            return ["Read ", _path_part(file, ctx), line_range()]
        case "Write" | "write" | "write_to_file" | "create_file":
            return ["Write ", _path_part(file, ctx)]
        case "Edit" | "edit" | "replace_file_content" | "str_replace":
            every = bool(re.match(r"^(true|True)$", js_str(i.get("replace_all"))))
            return ["Edit ", _path_part(file, ctx), " (every occurrence)" if every else ""]
        case "MultiEdit" | "multi_replace_file_content":
            return ["Edit ", _path_part(file, ctx), f" ({_plural(_count_of(i.get('edits')), 'change')})"]
        case "NotebookEdit":
            return ["Edit the notebook ", _path_part(js_str(i.get("notebook_path")) or file, ctx)]
        case "Grep" | "grep" | "grep_search":
            pattern = get("pattern", "Query", "query")
            mode = js_str(i.get("output_mode"))
            flt = get("glob", "type", "Includes")
            parts = ["Count " if mode == "count" else "Find files with " if mode == "files_with_matches" else "Search for ",
                     Code(_quote(trim_paths(pattern, ctx), 48))]
            if file:
                parts += [" in ", _path_part(file, ctx)]
            if flt:
                parts += [" (", Code(_quote(flt, 20)), ")"]
            return parts
        case "Glob" | "glob" | "find_by_name" | "list_dir" | "ls":
            pattern = get("pattern", "Pattern")
            if not pattern:
                return ["List ", _path_part(file or ".", ctx)]
            return ["Find files matching ", Code(_quote(trim_paths(pattern, ctx), 48)), *([" in ", _path_part(file, ctx)] if file else [])]
        case "WebFetch" | "fetch" | "read_url_content":
            url = get("url", "Url")
            prompt = js_str(i.get("prompt")).strip()
            return ["Read the page ", Code(_quote(re.sub(r"^https?://(www\.)?", "", url), 60)), *([" for ", _quote(prompt, 50)] if prompt else [])]
        case "WebSearch" | "search_web" | "web_search":
            return ["Search the web for ", Code(_quote(get("query", "Query"), 60))]
        case "ToolSearch":
            q = js_str(i.get("query"))
            sm = re.match(r"^select:(.*)$", q)
            if sm:
                names = [tool_name(x.strip())[0] for x in sm.group(1).split(",")]
                return [f"Load the {', '.join(names).replace('_', ' ')} tool{'' if len(names) == 1 else 's'}"]
            return [f"Look for tools: {_quote(q, 40)}"]
        case "TodoWrite" | "update_plan":
            return [f"Update the plan ({_plural(_count_of(_coalesce(i, 'todos', 'plan')), 'step')})"]
        case "Agent" | "Task":
            return ["Hand off to a helper: ", _prose(js_str(i.get("description")) or _first_line(js_str(i.get("prompt"))), ctx)]
        case "SendMessage":
            return ["Message a helper", *([" ", Code(js_str(i["to"]))] if _truthy(i.get("to")) else [])]
        case "ListAgents":
            return ["List the helpers"]
        case "TaskOutput" | "BashOutput":
            return ["Check on a background command"]
        case "TaskStop" | "KillShell" | "KillBash":
            return ["Stop a background command"]
        case "Monitor":
            return ["Watch a background command", *([": ", _quote(description, 50)] if description else [])]
        case "Workflow":
            return ["Run a workflow"]
        case "skill" | "Skill":
            return ["Load the ", Code(get("id", "skill", "name")), " skill"]
        case "load_existing_code":
            return ["Load the existing code"]
        case "manage_task":
            action = get("Action", "action").lower()
            said = {"list": "List the background tasks", "status": "Check on a background task", "kill": "Stop a background task",
                    "stop": "Stop a background task", "output": "Read a background task's output"}
            return [said.get(action) or (f"{_capital(action)} a background task" if action else "Manage a background task")]
        case "manage_subagents" | "define_subagent":
            return ["Manage helpers"]
        case "search" | "Search":
            return ["Search the sources for " if server == "survey" else "Search for ", Code(_quote(get("query", "q", "pattern"), 48))]

    # dex's own tools.
    match tool:
        case "log_idea":
            return ["Note an idea: ", _prose(get("text", "idea"), ctx, 80)]
        case "query_database":
            return ["Query the database: ", Code(_quote(re.sub(r"\s+", " ", js_str(i.get("sql"))), 70))]
        case "add_todos":
            return [f"Add {_plural(_count_of(i.get('todos')), 'todo')}"]
        case "start_task":
            return ["Start a task: ", _prose(js_str(i.get("title")) or js_str(i.get("slug")) or _first_line(js_str(i.get("brief"))), ctx)]
        case "start_power_task":
            return ["Start a code change: ", _prose(js_str(i.get("title")) or _first_line(get("brief", "problem")), ctx)]
        case "continue_task":
            return ["Message ", Code(js_str(i.get("task"))), ": ", _prose(js_str(i.get("message")), ctx, 60)]
        case "wait_for_tasks":
            return [f"Wait for {_plural(_count_of(i.get('tasks')), 'task')}"]
        case "find_tasks":
            return ["Find tasks matching ", Code(_quote(js_str(i.get("query")), 40))]
        case "task_status":
            return [f"Check on {_plural(_count_of(i.get('tasks')), 'task') if _truthy(i.get('tasks')) else 'tasks'}"]
        case "ask_user":
            return ["Ask: ", _prose(js_str(i.get("question")), ctx, 80)]
        case "utility_proposals_enabled":
            return ["Check whether utility proposals are on"]
        case "project_threads":
            return ["List the project's threads"]
        case "link_local_source":
            return ["Link the folder ", _path_part(js_str(i.get("path")), ctx)]
        case "list_sources":
            return ["List the sources"]
        case "outline_url":
            return ["Outline ", Code(_quote(re.sub(r"^https?://", "", js_str(i.get("url"))), 60))]
        case "outline":
            return ["Outline ", Code(_quote(get("source", "name"), 50))]
        case "peek":
            return ["Read ", Code(_quote(re.sub(r"^https?://", "", js_str(i.get("source"))), 50)),
                    *([f" from line {js_str(i['line'])}"] if _truthy(i.get("line")) else [])]

    # Unknown: the runner's title if it says more than the name, else the name in words.
    words = re.sub(r"([a-z])([A-Z])", r"\1 \2", re.sub(r"[_-]+", " ", tool)).strip()
    titled = trim_paths(title, ctx) if title and title != name and title != tool else _capital(words.lower())
    if malformed:
        return [titled, " (malformed call)"]
    return [titled or name]


def step_title(name: str, data: dict[str, Any] | None, title: str = "", *, output_dir: str | None = None,
               project: str | None = None) -> str:
    """A tool call's one line in the task panel, as plain text (at most `MAX_TITLE` characters)."""
    text = "".join(step_parts(name, data, title, Ctx(output_dir, project)))
    return text if len(text) <= MAX_TITLE else text[: MAX_TITLE - 1].rstrip() + "…"


#: The longest a step's title gets (an agent's own description can run on).
MAX_TITLE = 200
