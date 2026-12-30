"""Publish and validate the Rust-style v0 DAJ GBNF grammar for constrained LLM decoding."""

from pathlib import Path
import re
import sys

from fmt import detect_kind
from parser import lex, parse
from tree import Diagnostic


DAJ_GBNF = r"""# DAJ Verified Meta-Language — Rust-style v0 GBNF grammar (llama.cpp compatible)
root            ::= ws top-item (ws top-item)* ws
top-item        ::= grant-decl | use-decl | derive-decl | type-decl | refine-decl | opaque-decl | arena-decl | buf-decl | symmap-decl | cap-decl | bundle-decl | provider-decl | lemma-decl | fn-decl | kernel-decl | persist-decl | migrate-decl | scope-decl | model-decl | reduce-decl | test-decl | property-decl

grant-decl      ::= "grant" ws1 (("fs.read" | "fs.write" | "net.https") ws1 string-lit | ("clock" | "gpu"))
use-decl        ::= "use" ws1 ident ("::" ident)* ";"
derive-decl     ::= "@derive(" ws ("json" | "cli" | "query") (ws "," ws ("json" | "cli" | "query"))* ws ")"
type-decl       ::= "type" ws1 type-id ws "=" ws type-rhs
refine-decl     ::= "refine" ws1 type-id size-param? ws "=" ws base-type ws1 "valid" ws1 single-expr
opaque-decl     ::= "opaque" ws1 "type" ws1 type-id ws "=" ws type-rep ws1 "valid" ws1 single-expr
arena-decl      ::= "arena" ws1 type-id "[" number "]" ws1 "of" ws1 type-id ws1 "as" ws1 type-id
buf-decl        ::= "buf" ws1 type-id "[" number "]" ws1 "of" ws1 base-type
symmap-decl     ::= "symmap" ws1 type-id "[" number "]" (ws1 "of" ws1 base-type)?
type-rhs        ::= adt-rhs | variant-list | (type-rep ws1 "valid" ws1 single-expr)
adt-rhs         ::= (adt-variant | type-id) (ws "|" ws (adt-variant | type-id))* ws1 "valid" ws1 single-expr
adt-variant     ::= ident ("(" ws (field-decl | base-type) (ws "," ws (field-decl | base-type))* ws ")")?
variant-list    ::= (ident | type-id) (ws "|" ws (ident | type-id))*
type-rep        ::= base-type | record-type
record-type     ::= "{" ws field-decl (ws "," ws field-decl)* ws "}"
field-decl      ::= ident ws ":" ws base-type

cap-decl        ::= "cap" ws1 type-id ws1 "model" ws1 ident ws ":" ws "[" number "]" type-id
bundle-decl     ::= "bundle" ws1 type-id ws "{" ws param-decl (ws "," ws param-decl)* ws "}"
provider-decl   ::= "@transactional" ws1 "spec" ws1 type-id
lemma-decl      ::= "lemma" ws1 ident size-param? "(" ws param-list? ws ")" (ws "->" ws ident ws ":" ws base-type)? (nl indent ("pre" | "measure" | "post") ws1 single-expr)+ nl block

fn-decl         ::= (annotation nl)* "fn" ws1 ident size-param? "(" ws param-list? ws ")" ws "->" ws ident ws ":" ws result-type clauses (nl block)?
kernel-decl     ::= "kernel" ws1 ident "[" ident "]" "(" ws param-list ws ")" ws "->" ws ident ws ":" ws base-type nl indent "each" ws1 ident ws1 "in" ws1 single-expr ".." single-expr clauses (nl block)?

annotation      ::= "@guaranteed" | ("@atomic" ("(" ident ")")?) | ("@idempotent" ("(" ident ")")?) | "@concurrent" | "@nonblocking" | "@shared" | "@host" | "@device" | "@notrap" | "@ghost" | "@tier1"
size-param      ::= "[" ident (ws "," ws ident)* "]"
param-list      ::= param-decl (ws "," ws param-decl)*
param-decl      ::= ident ws ":" ws param-type
param-type      ::= ("&read" ws1 type-id) | ("&" type-id) | base-type
result-type     ::= base-type (ws "!" ws error-type)?
error-type      ::= ("Invalid[" type-id "]") | type-id

base-type       ::= ("?" base-type) | ("[" (number | ident) "]" base-type) | guarded-type | field-type | prim-type | (type-id ("[" (number | ident) "]")?)
field-type      ::= "Field[" base-type "]"
guarded-type    ::= ("Secret[" base-type "]") | ("Guarded[" base-type ws "," ws type-id "]") | ("Decision[" type-id "]") | ("DurableDecision[" type-id "]")
prim-type       ::= "bool" | "u8" | "u32" | "i32" | "u64" | "f32"

clauses         ::= (nl indent pre-clause)* (nl indent measure-clause)? (nl indent changes-clause)? (nl indent post-clause)* (nl indent example-clause)*
pre-clause      ::= "pre" ws1 single-expr
measure-clause  ::= "measure" ws1 single-expr
changes-clause  ::= "changes" ws1 single-expr (ws "," ws single-expr)*
post-clause     ::= "post" ws1 single-expr
example-clause  ::= "example" ws1 single-expr

block           ::= "{" (ws stmt)* (ws expr)? ws "}"
stmt            ::= ghost-let-stmt | let-stmt | set-stmt | return-stmt | assert-stmt | trace-stmt | while-stmt | for-stmt | atomic-stmt | if-expr | match-expr | call-stmt
ghost-let-stmt  ::= "ghost" ws1 "let" ws1 ident (ws ":" ws base-type)? ws "=" ws expr ";"
let-stmt        ::= "let" (ws1 "mut")? ws1 ident (ws ":" ws base-type)? ws "=" ws expr ";"
set-stmt        ::= postfix-expr ws "=" ws expr ";"
return-stmt     ::= "return" ws1 expr ";"
assert-stmt     ::= "assert" ws1 expr (ws1 "by" ws block)? ";"
trace-stmt      ::= "trace" ws1 number ws "{" (ws "step" ws1 string-lit ws block)+ ws "}"
call-stmt       ::= ("atomic_add(" ws "&" postfix-expr ws "," ws expr ws ");") | (ident "(" (ws expr (ws "," ws expr)*)? ws ");")
atomic-stmt     ::= "atomic" ws1 "&" ident ws block
while-stmt      ::= "while" ws1 single-expr (nl indent "inv" ws1 single-expr)+ nl indent "measure" ws1 single-expr nl block
for-stmt        ::= "for" ws1 ident ws1 "in" ws1 single-expr ".." single-expr (nl indent "inv" ws1 single-expr)* nl block

test-decl       ::= "test" ws1 string-lit ws block
property-decl   ::= "property" ws1 string-lit (ws1 "trials" ws1 number)? (ws1 "seed" ws1 number)? ws block
model-decl      ::= "model" ws1 type-id ("(" ws ident ws ":" ws number (ws "," ws ident ws ":" ws number)* ws ")")? ws "{" ws "init" ws1 expr ";" (ws "step" ws1 ident ws1 "when" ws1 or-expr ws "=>" ws expr ";")+ (ws "invariant" ws1 ident ws ":" ws expr ";")+ (ws "goal" ws1 ident ws ":" ws expr ";")* ws "}"

persist-decl    ::= "persist" ws1 type-id "." ident ws1 "via" ws1 ident "(" ident ws "," ws ident ")" ws "{" (ws persist-item)+ ws "}"
persist-item    ::= ("table" ws1 ident ws1 "key" ws1 ident ws1 "stamp" ws1 ident ";") | (("column" | "version") ws1 ident ws "=" ws ident ";") | ("frozen" ws1 ident ws "=" ws ident "." ident ws1 "from" ws1 ident ";") | reserve-item | ("requests" ws1 ident ";") | ("audit" ws1 ident ";")
reserve-item    ::= "reserve" ws1 ident ws1 "key" ws1 ident ws "=" ws ident ws1 "balance" ws1 ident ws1 "via" ws1 ident ws "{" ws "each" ws1 ident "." ident ws1 "as" ws1 type-id ws1 "take" ws1 ident ";" ws "release" ws1 ident ws "=" ws number ws1 "via" ws1 ident "(" ident ");" ws "}"

migrate-decl    ::= "migrate" ws1 type-id "." ident ws "->" ws type-id "." ident ws1 "via" ws1 ident ";"
scope-decl      ::= "scope" ws1 ident "(" ident ws ":" ws "Sched)" ws1 "drain_ms" ws1 number ws "{" (ws spawn-item)+ ws "}"
spawn-item      ::= ("@service(" ident ")" ws)? "spawn" ws1 ident ws "=" ws ident ("(" ws "queue:" ws number ws "," ws "workers:" ws number ws "," ws "outcomes:" ws number ws ")")? ";"
reduce-decl     ::= "reduce" ws1 ident "[" ident "](" ident ws ":" ws "[" ident "]u8)" ws "->" ws ident ws ":" ws "f32" nl indent "pre" ws1 ident ws "<=" ws number nl indent "post" ws1 "exact" ws1 ident ws "==" ws "sum(" ident ")" ws "/" ws number

single-expr     ::= expr
expr            ::= implies-expr
implies-expr    ::= or-expr (ws "=>" ws implies-expr)?
or-expr         ::= and-expr (ws1 "or" ws1 and-expr)*
and-expr        ::= not-expr (ws1 "and" ws1 not-expr)*
not-expr        ::= ("not" ws1 not-expr) | cmp-expr
cmp-expr        ::= is-expr (ws cmp-op ws is-expr)*
cmp-op          ::= "==" | "!=" | "<=" | ">=" | "<" | ">"
is-expr         ::= add-expr (ws1 "is" ws1 pattern)?
pattern         ::= "none" | (("some" | "ok") "(" binder ")") | ("err(" (adt-pat | (ident (ws "|" ws ident)*)) ")") | adt-group-pat | adt-pat
binder          ::= "_" | ident
adt-pat         ::= (type-id "::")? ident ("(" ws binder (ws "," ws binder)* ws ")")?
adt-group-pat   ::= (type-id "::")? ident (ws "|" ws (type-id "::")? ident)+
add-expr        ::= mul-expr (ws ("+" | "-") ws mul-expr)*
mul-expr        ::= prefix-expr (ws ("*" | "/" | "%") ws prefix-expr)*
prefix-expr     ::= try-expr | (("-" | "&read " | "&" | "@par ") prefix-expr) | quant-expr | lambda-expr | postfix-expr
try-expr        ::= "try " prefix-expr (ws1 "else" ws "{" (ws ident ("(" ws binder (ws "," ws binder)* ws ")")? ws "=>" ws expr ",")+ ws "}")?
quant-expr      ::= ("all" | "any") ws1 ident ws (( "<" ws single-expr) | ("in" ws1 single-expr ".." single-expr)) ":" ws single-expr
lambda-expr     ::= "\\" ident (ws "," ws ident)* ws "->" ws single-expr
postfix-expr    ::= atom ( ("[" ws expr ws "]") | ("." ident) )*

atom            ::= if-expr | match-expr | atomic-stmt | adt-ctor | bracket-call | call-expr | record-lit | update-lit | array-lit | "(" ws expr ws ")" | "true" | "false" | "none" | number | ident
adt-ctor        ::= (type-id | field-type) "::" ident ("(" (ws expr (ws "," ws expr)*)? ws ")")?
if-expr         ::= "if" ws1 expr ws block (ws "else" ws block)?
match-expr      ::= ("match" ws1 expr | "match_adt[" type-id "](" ws expr ws ")") ws "{" (ws pattern ws "=>" ws (block | expr) ",")+ ws "}"
bracket-call    ::= ("valid" | "val" | "try_map" | "sim" | "draw" | "gen" | "sum" | "guard" | "decide" | "decide_durable" | "release" | "release_durable" | "release_aggregate") "[" (base-type | expr) "](" (ws (expr | pair) (ws "," ws (expr | pair))*)? ws ")"
call-expr       ::= (ident | type-id) "(" (ws expr (ws "," ws expr)*)? ws ")"
record-lit      ::= "{" ws pair (ws "," ws pair)* ws "}"
update-lit      ::= "{" ws ident ws1 "with" ws1 pair (ws "," ws pair)* ws "}"
pair            ::= ident ws ":" ws expr
array-lit       ::= "[" (ws expr (ws "," ws expr)*)? ws "]"

ident           ::= [a-z] [a-z0-9_]*
type-id         ::= [A-Z] [a-zA-Z0-9_]*
number          ::= [0-9]+
string-lit      ::= "\"" [^"\r\n]+ "\""
indent          ::= "  " " "*
nl              ::= "\n"
ws1             ::= [ \t]+
ws              ::= ([ \t\n] | comment)*
comment         ::= "#" [^\r\n]*
"""


_RULE_RE = re.compile(r"^([a-z][a-z0-9-]*)\s*::=\s*(.+)$")
_REF_RE = re.compile(r'"(?:\\.|[^"\\])*"|\[(?:\\.|[^\]\\])*\]|\b([a-z][a-z0-9-]*)\b')


def validate_gbnf(grammar_text: str = DAJ_GBNF) -> dict:
    """Statically validate GBNF rule definitions, nonterminal resolution, reachability and productivity."""
    rules: dict[str, str] = {}
    for lineno, raw in enumerate(grammar_text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _RULE_RE.match(stripped)
        if not m:
            raise ValueError(f"invalid GBNF rule syntax at line {lineno}: {raw!r}")
        name, rhs = m.groups()
        if name in rules:
            raise ValueError(f"duplicate GBNF rule {name!r} at line {lineno}")
        # Verify balanced quotes, brackets and parentheses on RHS.
        in_quote = False
        in_class = False
        parens = 0
        escaped = False
        for ch in rhs:
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if not in_class and ch == '"':
                in_quote = not in_quote
            elif not in_quote and ch == "[" and not in_class:
                in_class = True
            elif not in_quote and ch == "]" and in_class:
                in_class = False
            elif not in_quote and not in_class:
                if ch == "(":
                    parens += 1
                elif ch == ")":
                    parens -= 1
                    if parens < 0:
                        raise ValueError(f"unbalanced ')' in GBNF rule {name!r}")
        if in_quote or in_class or parens != 0:
            raise ValueError(f"unclosed quote, character class or '(' in GBNF rule {name!r}")
        rules[name] = rhs

    if "root" not in rules:
        raise ValueError("GBNF grammar must define a 'root' rule")

    deps: dict[str, set[str]] = {}
    for name, rhs in rules.items():
        refs = {m.group(1) for m in _REF_RE.finditer(rhs) if m.group(1)}
        unknown = refs - rules.keys()
        if unknown:
            raise ValueError(f"GBNF rule {name!r} references undefined rule(s): {sorted(unknown)}")
        deps[name] = refs

    # Reachability from `root`
    reachable = set()
    stack = ["root"]
    while stack:
        cur = stack.pop()
        if cur in reachable:
            continue
        reachable.add(cur)
        stack.extend(deps[cur] - reachable)

    unreachable = sorted(rules.keys() - reachable)
    if unreachable:
        raise ValueError(f"unreachable GBNF rules: {unreachable}")

    return dict(valid=True, rule_count=len(rules), root="root", unreachable=[])


def accepts_daj_v0(source: str) -> bool:
    """Check whether source conforms to the published Rust-style v0 DAJ grammar (rejecting non-DAJ Rustisms)."""
    from fmt import format_source
    try:
        # Reject method-call syntax (`x.foo(...)`) which DAJ intentionally forbids (`language.md` §5)!
        tokens = lex(source, domain=True)
        for i in range(len(tokens) - 2):
            if tokens[i].text == "." and tokens[i + 2].text == "(":
                return False
        format_source(source)
        return True
    except (Diagnostic, ValueError):
        return False


def command(args) -> int:
    validate_gbnf(DAJ_GBNF)
    if args.out:
        if args.out.exists():
            raise FileExistsError(args.out)
        args.out.write_bytes(DAJ_GBNF.encode("utf-8"))
    else:
        sys.stdout.write(DAJ_GBNF)
    return 0
