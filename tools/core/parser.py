"""Parse the two Stage 0 spellings directly into a common, positioned tree."""
from dataclasses import dataclass
import re

from tree import At, Diagnostic, Node

TOKEN = re.compile(r'"[^"\r\n]*"|[a-zA-Z][a-zA-Z0-9_]*|[0-9]+|:=|->|=>|==|!=|<=|>=|\.\.|'
                   r"@par\b|[!&?\\.,:;{}\[\]()+*/%=<>|-]|[ \t]+|#.*")
NAME = re.compile("[a-z][a-z0-9_]*")
TYPE = re.compile("[A-Z][a-zA-Z0-9_]*")
KEYWORDS = set("""fn let mut var match case ret return while if else inv measure each
                   all any in and or not is true false try none type valid pre post
                   example test assert kernel unsafe""".split())
COMPARE = {"==", "!=", "<", ">", "<=", ">="}
PRECEDENCE = {"=>": 1, "or": 2, "and": 3, "is": 6, **dict.fromkeys(COMPARE, 5),
              "+": 7, "-": 7, "*": 8, "/": 8, "%": 8}


@dataclass(frozen=True)
class Token:
    text: str
    at: At


def lex(source, *, domain=False):
    if len(source) > 65536:
        raise Diagnostic("LIMIT", At(1, 1), "source exceeds 65536 characters")
    tokens = []
    lines = source.replace("\r\n", "\n").split("\n")
    for number, line in enumerate(lines, 1):
        i = 0
        while i < len(line):
            if domain and line[i] == "@":
                annotation = re.match(
                    r"@(guaranteed|atomic|idempotent|transactional|service|concurrent|nonblocking|host|device|shared|notrap|ghost)\b",
                    line[i:],
                )
                if annotation:
                    tokens.append(Token(annotation[0], At(number, i + 1)))
                    i += len(annotation[0])
                    continue
            match = TOKEN.match(line, i)
            at = At(number, i + 1)
            if not match:
                raise Diagnostic("TOKEN", at, "unrecognised character")
            text = match[0]
            if not text.startswith("#") and not text.isspace():
                if len(text) > 128:
                    raise Diagnostic("LIMIT", at, "token exceeds 128 characters")
                tokens.append(Token(text, at))
            i = match.end()
    return tokens + [Token("", At(len(lines), len(lines[-1]) + 1))]


class Parser:
    def __init__(self, source, style, *, domain=False):
        if style not in ("rust", "original"):
            raise ValueError("unknown syntax")
        self.rust = style == "rust"
        self.domain = domain
        self.tokens = lex(source, domain=domain)
        self.i = 0

    @property
    def token(self):
        return self.tokens[self.i]

    @property
    def text(self):
        return self.token.text

    def error(self, message, code="SYNTAX"):
        raise Diagnostic(code, self.token.at, message)

    def take(self):
        if not self.text:
            self.error("unexpected end of source")
        tok = self.token
        self.i += 1
        return tok

    def accept(self, value):
        if self.text == value:
            self.take()
            return True
        return False

    def need(self, value):
        if not self.accept(value):
            self.error(f"expected {value!r}")

    def end(self):
        if self.text:
            self.error("unexpected text after fragment")

    def newline(self):
        if self.text and self.i and self.token.at.line == self.tokens[self.i - 1].at.line:
            self.error("expected a line break")

    def name(self):
        if not NAME.fullmatch(self.text) or self.text in KEYWORDS:
            self.error("expected a lowercase name")
        return self.take().text

    def typename(self):
        if not TYPE.fullmatch(self.text):
            self.error("expected a named type")
        return self.take().text

    def base(self):
        at = self.token.at
        if self.accept("?"):
            text = "?" + self.base().value
        elif self.accept("["):
            size = self.take().text if self.text.isdigit() else self.name()
            self.need("]")
            text = "[" + size + "]" + self.base().value
        elif self.text in ("bool", "u8", "u32", "i32") or (self.domain and self.text == "u64"):
            text = self.take().text
        else:
            text = self.typename()
            if self.domain and text == "Secret" and self.accept("["):
                inner = self.base().value
                self.need("]")
                text = f"Secret[{inner}]"
            elif self.domain and text == "Guarded" and self.accept("["):
                inner = self.base().value
                self.need(",")
                pol = self.typename()
                self.need("]")
                text = f"Guarded[{inner},{pol}]"
            elif self.domain and text in ("Decision", "DurableDecision") and self.accept("["):
                pol = self.typename()
                self.need("]")
                text = f"{text}[{pol}]"
        if self.accept("!"):
            text += "!" + self.typename()
            if self.domain and text.endswith("!Invalid") and self.accept("["):
                text += "[" + self.typename() + "]"
                self.need("]")
        return Node("base", at, text)

    def comma_list(self, close, read):
        items = []
        if not self.accept(close):
            while True:
                items.append(read())
                if self.accept(close):
                    break
                self.need(",")
        return tuple(items)

    def named_type(self, tag):
        at, name = self.token.at, self.name()
        self.need(":")
        if self.domain and tag == "param" and self.accept("&"):
            mode = "&read " if self.accept("read") else "&"
            return Node(tag, at, name, (Node("base", at, mode + self.typename()),))
        return Node(tag, at, name, (self.base(),))

    def capability(self):
        start = self.take()
        name = self.typename()
        self.need("model")
        return Node("cap", start.at, name, (self.named_type("model"),))

    def declaration(self):
        start = self.take()
        name = self.typename()
        self.need("=")
        if self.accept("{"):
            parts = self.comma_list("}", lambda: self.named_type("field"))
        elif (self.text in ("u8", "u32", "i32", "bool", "?", "[") or TYPE.fullmatch(self.text)
              or (self.domain and self.text == "u64")):
            parts = (self.base(),)
        else:
            parts = [Node("variant", self.token.at, self.name())]
            while self.accept("|"):
                parts.append(Node("variant", self.token.at, self.name()))
            return Node("type", start.at, name, tuple(parts))
        self.need("valid")
        return Node("type", start.at, name, (*parts, Node("valid", self.token.at, "", (self.expr(),))))

    def module(self):
        at = self.token.at
        items = []
        while self.text == "type":
            items.append(self.declaration())
        while True:
            fn = self.function()
            items.append(fn)
            if not self.text or fn.children[-1].tag == "block":
                break
        self.end()
        return Node("module", at, "", tuple(items))

    def function(self):
        at = self.token.at
        parts = []
        while self.domain and self.text in {
            "@guaranteed", "@atomic", "@idempotent", "@concurrent", "@nonblocking",
            "@host", "@device", "@shared", "@notrap", "@ghost",
        }:
            start = self.take()
            tag = start.text[1:]
            if any(p.tag == tag for p in parts):
                self.error(f"duplicate {start.text}")
            argument = ""
            if tag in {"atomic", "idempotent"} and self.accept("("):
                argument = self.name()
                self.need(")")
            parts.append(Node(tag, start.at, argument))
        kernel = self.accept("kernel")
        if self.rust and not kernel:
            self.need("fn")
        name = self.name()
        if self.accept("["):
            parts.append(Node("size", self.token.at, self.name()))
            self.need("]")
        self.need("(")
        parts.extend(self.comma_list(")", lambda: self.named_type("param")))
        self.need("->")
        parts.append(self.named_type("result"))
        if kernel:
            self.newline()
            self.need("each")
            start, index = self.token.at, self.name()
            self.need("in")
            lower = self.expr()
            self.need("..")
            parts.append(Node("each", start, index, (lower, self.expr())))
        for clause in ("pre", "post", "example"):
            if self.domain and clause == "post" and self.text == "changes":
                self.newline()
                start = self.take()
                targets = [self.expr()]
                while self.accept(","):
                    targets.append(self.expr())
                self.newline()
                parts.append(Node("changes", start.at, "", tuple(targets)))
            while self.text == clause:
                parts.append(self.clause())
        if self.domain and self.text == "atomic" and self.tokens[self.i + 1].text == "&":
            self.error("missing function braces. After the last clause write { atomic &store { ... } } "
                       "using the name of your store parameter")
        if self.domain and self.text in {"let", "if", "match", "try"}:
            self.error("missing function braces. Put the implementation inside { ... } after the last clause")
        if self.text == "{":
            parts.append(self.block())
        return Node("kernel" if kernel else "fn", at, name, tuple(parts))

    def clause(self):
        self.newline()
        start = self.take()
        value = self.expr()
        if self.tokens[self.i - 1].at.line != start.at.line:
            self.error("a clause must occupy one line")
        self.newline()
        return Node(start.text, start.at, "", (value,))

    def invariants(self):
        if self.text != "inv":
            self.error("expected at least one inv clause")
        items = []
        while self.text == "inv":
            items.append(self.clause())
        if self.text != "measure":
            self.error("expected a measure clause")
        return (*items, self.clause())

    def finish(self):
        if self.rust:
            self.need(";")
        elif self.text != "}":
            self.newline()

    def binding(self):
        at = self.token.at
        if self.rust:
            self.need("let")
            mutable = self.accept("mut")
        else:
            mutable = self.accept("var")
        name = self.name()
        annotation = (self.base(),) if self.accept(":") else ()
        self.need("=" if self.rust else ":=")
        init = self.expr()
        self.finish()
        return Node("var" if mutable else "let", at, name, (*annotation, init))

    def block(self):
        at = self.token.at
        self.need("{")
        children = []
        while not self.accept("}"):
            pos = self.token.at
            if self.accept("while"):
                guard = self.expr()
                clauses = self.invariants()
                item = Node("while", pos, "", (guard, *clauses, self.block()))
            elif (self.rust and self.text == "for"
                  and NAME.fullmatch(self.tokens[self.i + 1].text)
                  and self.tokens[self.i + 2].text == "in"):
                self.take()
                idx_name = self.name()
                self.need("in")
                lo_expr = self.expr()
                self.need("..")
                hi_expr = self.expr()
                invs = []
                while self.text == "inv":
                    invs.append(self.clause())
                item = Node("for", pos, idx_name, (lo_expr, hi_expr, *invs, self.block()))
            elif self.accept("return" if self.rust else "ret"):
                item = Node("return", pos, "", (self.expr(),))
                self.finish()
            elif self.rust and self.accept("assert"):
                item = Node("assert", pos, "", (self.expr(),))
                self.finish()
            elif (self.text == ("let" if self.rust else "var") or
                  (not self.rust and NAME.fullmatch(self.text) and
                   self.tokens[self.i + 1].text in (":", ":="))):
                item = self.binding()
            else:
                value = self.expr()
                if self.accept("="):
                    if value.tag not in ("name", "index") and not (self.domain and value.tag == "get"):
                        self.error("expected a variable or an element on the left of =")
                    item = Node("set", pos, "", (value, self.expr()))
                    self.finish()
                elif value.tag == "call" and value.value == "atomic_add":
                    self.finish()
                    item = Node("do", pos, "", (value,))
                elif value.tag == "if" and len(value.children) == 2:
                    item = Node("do", pos, "", (value,))
                elif self.text == "}":
                    item = Node("tail", pos, "", (value,))
                elif value.tag in ("if", "match"):
                    item = Node("do", pos, "", (value,))
                else:
                    self.error("expected a final value or an assignment")
            children.append(item)
        return Node("block", at, "", tuple(children))

    def expr(self, minimum=1):
        left = self.prefix()
        while (power := PRECEDENCE.get(self.text, 0)) >= minimum:
            op = self.take()
            if op.text in COMPARE:
                operators, operands = [op.text], [left, self.expr(power + 1)]
                while self.text in COMPARE:
                    operators.append(self.take().text)
                    operands.append(self.expr(power + 1))
                left = Node("compare", op.at, " ".join(operators), tuple(operands))
            elif op.text == "is":
                left = Node("is", op.at, "", (left, self.pattern()))
            else:
                right = self.expr(power if op.text == "=>" else power + 1)
                left = Node("binary", op.at, op.text, (left, right))
        return left

    def prefix(self):
        start = self.token
        if self.text in ("not", "-", "try", "&", "@par"):
            self.take()
            if (self.domain and start.text == "&" and self.text == "read"
                    and NAME.fullmatch(self.tokens[self.i + 1].text)):
                self.take()
                return Node("unary", start.at, "&read", (self.expr(9),))
            return Node("unary", start.at, start.text, (self.expr(4 if start.text == "not" else 9),))
        if self.text in ("all", "any"):
            self.take()
            name = self.name()
            if self.accept("<"):
                lower = Node("number", start.at, "0")
            else:
                self.need("in")
                lower = self.expr()
                self.need("..")
            upper = self.expr()
            self.need(":")
            return Node(start.text, start.at, name, (lower, upper, self.expr()))
        if self.accept("\\"):
            params = [Node("name", self.token.at, self.name())]
            while self.accept(","):
                params.append(Node("name", self.token.at, self.name()))
            self.need("->")
            return Node("lambda", start.at, "", (*params, self.expr()))
        value = self.atom()
        while self.text in ("[", "."):
            at = self.token.at
            if self.accept("["):
                value = Node("index", at, "", (value, self.expr()))
                self.need("]")
            else:
                self.need(".")
                value = Node("get", at, self.name(), (value,))
        return value

    def pattern(self):
        at = self.token.at
        if self.accept("none"):
            return Node("pattern", at, "none")
        if self.text not in ("some", "ok", "err"):
            self.error("expected a variant pattern")
        variant = self.take()
        self.need("(")
        arg = Node("name", self.token.at, self.name())
        self.need(")")
        return Node("pattern", at, variant.text, (arg,))

    def selection(self):
        at = self.take().at
        subject = self.expr()
        self.need("{")
        arms = []
        while self.text != "}":
            pat = self.pattern()
            self.need("=>" if self.rust else ":")
            value = self.block() if self.text == "{" else self.expr()
            if self.rust:
                self.need(",")
            else:
                self.newline()
            arms.append(Node("arm", pat.at, "", (pat, value)))
        if not arms:
            self.error("empty selection")
        self.need("}")
        return Node("match", at, "", (subject, *arms))

    def pair(self):
        at, field = self.token.at, self.name()
        self.need(":")
        return Node("pair", at, field, (self.expr(),))

    def atom(self):
        start = self.token
        if self.domain and self.text == "atomic" and self.tokens[self.i + 1].text == "&":
            self.take()
            self.need("&")
            return Node("atomic_block", start.at, self.name(), (self.block(),))
        if self.domain and self.accept("valid"):
            self.need("[")
            kind = self.typename()
            self.need("]")
            self.need("(")
            arg = self.expr()
            self.need(")")
            return Node("validate", start.at, kind, (arg,))
        if self.domain and self.text == "sim" and self.tokens[self.i + 1].text == "[":
            self.take()
            self.need("[")
            kind = self.typename()
            self.need("]")
            self.need("(")
            arg = self.expr()
            self.need(")")
            return Node("sim", start.at, kind, (arg,))
        if self.accept("("):
            value = self.expr()
            self.need(")")
            return value
        if self.accept("["):
            return Node("array", start.at, "", self.comma_list("]", self.expr))
        if self.accept("{"):
            if self.domain and self.text and self.tokens[self.i + 1].text == "with":
                name = self.name()
                self.need("with")
                return Node("update", start.at, name, self.comma_list("}", self.pair))
            return Node("record", start.at, "", self.comma_list("}", self.pair))
        if self.accept("if"):
            condition = self.expr()
            yes = self.block()
            no = (self.block(),) if self.accept("else") else ()
            return Node("if", start.at, "", (condition, yes, *no))
        if self.text == ("match" if self.rust else "case"):
            return self.selection()
        if self.text in ("true", "false"):
            return Node("bool", start.at, self.take().text)
        if self.text.isdigit():
            return Node("number", start.at, self.take().text)
        if self.accept("none"):
            return Node("none", start.at)
        name = self.typename() if TYPE.fullmatch(self.text) else self.name()
        if (self.domain and name in {"guard", "decide", "decide_durable",
                                     "release", "release_durable", "release_aggregate"}
                and self.accept("[")):
            policy = self.typename()
            self.need("]")
            self.need("(")
            return Node("policy_call", start.at, f"{name}:{policy}", self.comma_list(")", self.expr))
        if (name == "gen" or self.domain and name == "sum") and self.accept("["):
            size = self.expr()
            self.need("]")
            self.need("(")
            value = Node(name, start.at, "", (size, self.expr()))
            self.need(")")
            return value
        if self.accept("("):
            return Node("call", start.at, name, self.comma_list(")", self.expr))
        return Node("name", start.at, name)


    def test_case(self):
        start = self.take()
        if self.text.startswith('"') and len(self.text) >= 2:
            label = self.take().text[1:-1]
            if not label.strip():
                self.error("test label cannot be empty")
        else:
            label = self.name()
        return Node("test", start.at, label, (self.block(),))


def parse(source, style="rust", *, fragment="module", domain=False):
    """No guesses about which spelling or which fragment was requested."""
    if domain and style != "rust":
        raise Diagnostic("SYNTAX", At(1, 1), "the domain language uses Rust-style DAJ")
    p = Parser(source, style, domain=domain)
    try:
        if fragment == "module":
            root = p.module()
        elif fragment == "types" and domain:
            declarations = []
            while p.text in {"type", "cap", "@transactional"}:
                if p.text == "@transactional":
                    marker = p.take()
                    p.need("spec")
                    declarations.append(Node("provider", marker.at, p.typename()))
                else:
                    declarations.append(p.capability() if p.text == "cap" else p.declaration())
            root = Node("types", p.token.at, "", tuple(declarations))
        elif fragment == "tests" and domain:
            items = []
            while p.text in {"type", "cap", "@transactional"}:
                if p.text == "@transactional":
                    marker = p.take()
                    p.need("spec")
                    items.append(Node("provider", marker.at, p.typename()))
                else:
                    items.append(p.capability() if p.text == "cap" else p.declaration())
            while p.text in {"fn", "@guaranteed", "@atomic", "@idempotent", "@concurrent", "@nonblocking"}:
                items.append(p.function())
            while p.text == "test":
                items.append(p.test_case())
            if not any(n.tag == "test" for n in items):
                p.error("expected at least one test block")
            root = Node("tests", p.token.at, "", tuple(items))
        elif fragment == "block":
            root = p.block()
        elif fragment == "proof":
            root = Node("proof", p.token.at, "", p.invariants())
        elif fragment == "spec":
            clauses = []
            while p.text == "post":
                clauses.append(p.clause())
            if not clauses:
                p.error("expected a postcondition")
            root = Node("spec", clauses[0].at, "", tuple(clauses))
        else:
            raise ValueError("unknown fragment")
        p.end()
        pending = [(root, 1)]
        while pending:
            node, depth = pending.pop()
            if depth > 96:
                raise Diagnostic("LIMIT", node.at, "expression nested too deeply")
            pending.extend((child, depth + 1) for child in node.children)
        return root
    except RecursionError:
        raise Diagnostic("LIMIT", p.token.at, "source nested too deeply") from None
