"""Parse the two Stage 0 spellings directly into a common, positioned tree."""
from dataclasses import dataclass
import re

from tree import At, Diagnostic, Node

TOKEN = re.compile(r'"[^"\r\n]*"|_(?![a-zA-Z0-9_])|[a-zA-Z][a-zA-Z0-9_]*|[0-9]+|::|:=|->|=>|==|!=|<=|>=|\.\.|'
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
    tokens = []
    lines = source.replace("\r\n", "\n").split("\n")
    for number, line in enumerate(lines, 1):
        i = 0
        while i < len(line):
            if domain and line[i] == "@":
                annotation = re.match(
                    r"@(guaranteed|atomic|idempotent|transactional|service|concurrent|nonblocking|host|device|shared|notrap|ghost|tier1|derive)\b",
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
        # Index matched parentheses once. Consecutive pairs around the
        # same expression need only one recursive call, even for generated code.
        self.closing = {}
        openings = []
        for i, token in enumerate(self.tokens):
            if token.text == "(":
                openings.append(i)
            elif token.text == ")" and openings:
                self.closing[openings.pop()] = i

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

    def integer(self):
        # Keep mathematical literals as decimal text. The type checker
        # knows whether a particular occurrence is a machine integer.
        return self.take().text.lstrip("0") or "0"

    def base(self):
        at = self.token.at
        if self.accept("?"):
            text = "?" + self.base().value
        elif self.accept("["):
            size = self.integer() if self.text.isdigit() else self.name()
            self.need("]")
            text = "[" + size + "]" + self.base().value
        elif self.text in ("bool", "u8", "u32", "i32") or (
            self.domain and self.text in ("u64", "i32x4", "u8x16", "f32", "ieee32")
        ):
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
            elif self.domain and text == "Field" and self.accept("["):
                inner = self.base().value
                self.need("]")
                text = f"Field[{inner}]"
            elif self.domain and self.accept("["):
                arg = self.integer() if self.text.isdigit() else self.name()
                self.need("]")
                text = f"{text}[{arg}]"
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

    def bundle_decl(self):
        start = self.take()
        name = self.typename()
        self.need("{")
        items = []
        if not self.accept("}"):
            while True:
                items.append(self.named_type("param"))
                if self.accept("}"):
                    break
                self.need(",")
                if self.accept("}"):
                    break
        fields = tuple(items)
        if not fields:
            self.error("capability bundle requires at least one capability loan field", code="CAPABILITY")
        for f_n in fields:
            if not f_n.children[0].value.startswith("&"):
                self.error(f"bundle field {f_n.value} must be a capability loan (&Cap or &read Cap)", code="CAPABILITY")
        return Node("bundle_decl", start.at, name, fields)

    def _adt_field(self):
        at = self.token.at
        if NAME.fullmatch(self.text) and self.text not in KEYWORDS and self.tokens[self.i + 1].text == ":":
            return self.named_type("field")
        return Node("field", at, "val", (self.base(),))

    def grant_decl(self):
        start = self.take()
        cap = self.name()
        if self.accept("."):
            cap = f"{cap}.{self.name()}"
        if cap not in {"fs.read", "fs.write", "net.https", "clock", "gpu"}:
            self.error(f"unknown host grant capability {cap!r}", code="E-GRANT-SYNTAX")
        scope_children = ()
        if self.text.startswith('"') and len(self.text) >= 2:
            tok = self.take()
            scope_val = tok.text[1:-1]
            if cap in {"clock", "gpu"}:
                raise Diagnostic("E-GRANT-SCOPE", tok.at, f"{cap} takes no scope string")
            if not scope_val:
                raise Diagnostic("E-GRANT-SCOPE", tok.at, f"{cap} requires a non-empty quoted scope")
            scope_children = (Node("scope", tok.at, scope_val),)
        elif cap in {"fs.read", "fs.write", "net.https"}:
            self.error(f"{cap} requires an explicit quoted scope", code="E-GRANT-SCOPE")
        self.newline()
        return Node("grant", start.at, cap, scope_children)

    def use_decl(self):
        start = self.take()
        segs = [self.name()]
        while self.accept("::"):
            segs.append(self.name())
        self.need(";")
        return Node("use_decl", start.at, "::".join(segs))

    def refine_decl(self):
        start = self.take()
        name = self.typename()
        parts = []
        if self.accept("["):
            parts.append(Node("size", self.token.at, self.name()))
            self.need("]")
        self.need("=")
        parts.append(self.base())
        val_at = self.token.at
        self.need("valid")
        parts.append(Node("valid", val_at, "", (self.expr(),)))
        return Node("refine", start.at, name, tuple(parts))

    def opaque_decl(self):
        start = self.take()
        if self.text != "type":
            self.error("expected 'type' after 'opaque'")
        decl = self.declaration()
        if decl.tag != "type" or (decl.children and decl.children[0].tag in {"variant", "include_error"}):
            self.error("opaque type requires a scalar or record representation with a valid rule")
        return Node("opaque_type", start.at, decl.value, decl.children)

    def arena_decl(self):
        start = self.take()
        name = self.typename()
        self.need("[")
        cap_at = self.token.at
        if not self.text.isdigit():
            self.error("expected an integer arena capacity")
        cap_tok = self.integer()
        self.need("]")
        self.need("of")
        node_at = self.token.at
        node_type = self.typename()
        self.need("as")
        id_at = self.token.at
        id_type = self.typename()
        return Node("arena", start.at, name, (
            Node("number", cap_at, cap_tok),
            Node("base", node_at, node_type),
            Node("base", id_at, id_type),
        ))

    def buf_decl(self):
        start = self.take()
        name = self.typename()
        self.need("[")
        cap_at = self.token.at
        if not self.text.isdigit():
            self.error("expected an integer buf capacity")
        cap_tok = self.integer()
        self.need("]")
        self.need("of")
        elem_node = self.base()
        return Node("buf_decl", start.at, name, (
            Node("number", cap_at, cap_tok),
            elem_node,
        ))

    def symmap_decl(self):
        start = self.take()
        name = self.typename()
        self.need("[")
        cap_at = self.token.at
        if not self.text.isdigit():
            self.error("expected an integer symmap capacity")
        cap_tok = self.integer()
        self.need("]")
        val_node = self.base() if self.accept("of") else Node("base", start.at, "u32")
        return Node("symmap_decl", start.at, name, (
            Node("number", cap_at, cap_tok),
            val_node,
        ))

    def lemma_decl(self):
        start = self.take()
        name = self.name()
        parts = []
        if self.accept("["):
            for sz_at, sz_name in self.comma_list("]", lambda: (self.token.at, self.name())):
                parts.append(Node("size", sz_at, sz_name))
        self.need("(")
        parts.extend(self.comma_list(")", lambda: self.named_type("param")))
        if self.accept("->"):
            parts.append(self.named_type("result"))
        while self.text == "pre":
            parts.append(self.clause())
        if self.text == "measure":
            parts.append(self.clause())
        while self.text == "post":
            parts.append(self.clause())
        if not any(p.tag == "post" for p in parts):
            self.error("lemma requires at least one post clause")
        parts.append(self.block())
        return Node("lemma", start.at, name, tuple(parts))

    def _is_type_item(self):
        if self.text in {"type", "cap", "@transactional", "@derive", "refine", "arena", "buf", "symmap", "policy", "bundle"}:
            return True
        return self.text == "opaque" and self.tokens[self.i + 1].text == "type"

    def _read_type_item(self):
        if self.text == "@derive":
            marker = self.take()
            self.need("(")
            fmts = self.comma_list(")", lambda: Node("name", self.token.at, self.name()))
            if not fmts:
                self.error("@derive requires at least one format (json, cli, query)")
            for f_n in fmts:
                if f_n.value not in {"json", "cli", "query"}:
                    self.error(f"unknown @derive format {f_n.value!r}; expected json, cli or query")
            if self.text != "type":
                self.error("@derive must immediately precede a 'type' declaration")
            target_t = self.tokens[self.i + 1].text
            return Node("derive_decl", marker.at, target_t, fmts)
        if self.text == "bundle":
            return self.bundle_decl()
        if self.text == "@transactional":
            marker = self.take()
            self.need("spec")
            return Node("provider", marker.at, self.typename())
        if self.text == "cap":
            return self.capability()
        if self.text == "refine":
            return self.refine_decl()
        if self.text == "opaque":
            return self.opaque_decl()
        if self.text == "arena":
            return self.arena_decl()
        if self.text == "buf":
            return self.buf_decl()
        if self.text == "symmap":
            return self.symmap_decl()
        if self.text == "policy":
            return self.policy_decl()
        return self.declaration()

    def policy_decl(self):
        start = self.take()
        pol_name = self.typename()
        self.need("on")
        cap_at = self.token.at
        cap_name = self.typename()
        self.need("!")
        err_at = self.token.at
        err_name = self.typename()
        self.need("{")
        opts = []
        seen = set()
        while not self.accept("}"):
            opt_at = self.token.at
            key = self.name()
            if key not in {"denied", "revoked", "mismatch", "durable", "aggregate"} or key in seen:
                self.error(f"invalid or duplicate policy option {key!r}", code="POLICY")
            seen.add(key)
            self.need("=")
            v_at = self.token.at
            if key in {"durable", "aggregate"}:
                if self.text not in {"true", "false"}:
                    self.error(f"expected true or false for {key}", code="POLICY")
                v_node = Node("bool", v_at, self.take().text)
            else:
                v_node = Node("name", v_at, self.name())
            self.need(";")
            opts.append(Node("policy_opt", opt_at, key, (v_node,)))
        return Node("policy_decl", start.at, pol_name, (
            Node("base", cap_at, cap_name),
            Node("base", err_at, err_name),
            *opts,
        ))

    def persist_decl(self):
        from stock_rules import Reservation
        start = self.take()
        cap = self.typename()
        self.need(".")
        rows = self.name()
        self.need("via")
        via_at = self.token.at
        op = self.name()
        self.need("(")
        cr_at, creating = self.token.at, self.name()
        self.need(",")
        ex_at, expected = self.token.at, self.name()
        self.need(")")
        self.need("{")
        t_at = self.token.at
        self.need("table")
        table = self.name()
        self.need("key")
        k_at, key = self.token.at, self.name()
        self.need("stamp")
        st_at, stamp = self.token.at, self.name()
        self.need(";")
        tbl_node = Node("persist_table", t_at, table, (Node("name", k_at, key), Node("name", st_at, stamp)))
        cols = []
        while self.text in {"column", "version"}:
            role_tok = self.take()
            f_at, field_n = self.token.at, self.name()
            self.need("=")
            c_at, col_n = self.token.at, self.name()
            self.need(";")
            cols.append(Node("persist_col", role_tok.at, role_tok.text,
                             (Node("name", f_at, field_n), Node("name", c_at, col_n))))
        fr_at = self.token.at
        self.need("frozen")
        frozen = self.name()
        self.need("=")
        d_at, doc = self.token.at, self.name()
        self.need(".")
        m_at, member = self.token.at, self.name()
        self.need("from")
        a_at, arg = self.token.at, self.name()
        self.need(";")
        fr_node = Node("persist_frozen", fr_at, frozen, (
            Node("name", d_at, doc), Node("name", m_at, member), Node("name", a_at, arg),
        ))
        res_nodes = ()
        if self.text == "reserve":
            r_at = self.take().at
            res = Reservation.parse(self, doc)
            res_nodes = (Node("persist_reserve", r_at, res.table, (
                Node("name", r_at, res.sku),
                Node("name", r_at, res.key),
                Node("name", r_at, res.balance),
                Node("name", r_at, res.adjust),
                Node("name", r_at, res.lines),
                Node("name", r_at, res.pick),
                Node("name", r_at, res.units),
                Node("name", r_at, res.stage),
                Node("number", r_at, str(res.cancelled)),
                Node("name", r_at, res.workflow),
                Node("name", r_at, res.target),
            )),)
        rq_at = self.token.at
        self.need("requests")
        requests = self.name()
        self.need(";")
        au_at = self.token.at
        self.need("audit")
        audit = self.name()
        self.need(";")
        self.need("}")
        return Node("persist_decl", start.at, f"{cap}.{rows}", (
            Node("persist_via", via_at, op, (Node("name", cr_at, creating), Node("name", ex_at, expected))),
            tbl_node,
            *cols,
            fr_node,
            *res_nodes,
            Node("persist_requests", rq_at, requests),
            Node("persist_audit", au_at, audit),
        ))

    def migrate_decl(self):
        start = self.take()
        old_at = self.token.at
        old_cap = self.typename()
        self.need(".")
        old_rows = self.name()
        self.need("->")
        new_at = self.token.at
        new_cap = self.typename()
        self.need(".")
        new_rows = self.name()
        self.need("via")
        via_fn = self.name()
        self.need(";")
        return Node("migrate_decl", start.at, via_fn, (
            Node("base", old_at, f"{old_cap}.{old_rows}"),
            Node("base", new_at, f"{new_cap}.{new_rows}"),
        ))

    def scope_decl(self):
        start = self.take()
        owner = self.name()
        self.need("(")
        auth_at, auth = self.token.at, self.name()
        self.need(":")
        self.need("Sched")
        self.need(")")
        self.need("drain_ms")
        drain_at = self.token.at
        if not self.text.isdecimal():
            self.error("expected drain_ms integer", code="BOUND")
        drain_tok = self.take().text
        self.need("{")
        spawns = []
        while not self.accept("}"):
            ev_at = self.token.at
            event = ""
            if self.accept("@service"):
                self.need("(")
                event = self.name()
                self.need(")")
            sp_at = self.token.at
            self.need("spawn")
            sp_name = self.name()
            self.need("=")
            tgt_at, target = self.token.at, self.name()
            limits = []
            if self.accept("("):
                for idx, fld in enumerate(("queue", "workers", "outcomes")):
                    if idx:
                        self.need(",")
                    f_at = self.token.at
                    self.need(fld)
                    self.need(":")
                    if not self.text.isdecimal():
                        self.error(f"expected {fld} integer", code="BOUND")
                    v_at = self.token.at
                    limits.append(Node("pair", f_at, fld, (Node("number", v_at, self.integer()),)))
                self.need(")")
            self.need(";")
            spawns.append(Node("scope_spawn", sp_at, sp_name, (
                Node("name", tgt_at, target),
                Node("name", ev_at, event),
                *limits,
            )))
        return Node("scope_decl", start.at, owner, (
            Node("name", auth_at, auth),
            Node("number", drain_at, drain_tok),
            *spawns,
        ))

    def pipeline_decl(self):
        start = self.take()
        pipe_name = self.name()
        self.need("drain_ms")
        drain_at = self.token.at
        if not self.text.isdecimal():
            self.error("expected drain_ms integer", code="BOUND")
        drain_tok = self.take().text
        self.need("{")
        items = []
        while not self.accept("}"):
            it_at = self.token.at
            if self.accept("stage"):
                st_name = self.name()
                self.need("=")
                fn_at, fn_name = self.token.at, self.name()
                self.need("(")
                self.need("queue")
                self.need(":")
                q_at = self.token.at
                if not self.text.isdecimal():
                    self.error("expected queue integer", code="BOUND")
                q_tok = self.take().text
                self.need(",")
                self.need("workers")
                self.need(":")
                w_at = self.token.at
                if not self.text.isdecimal():
                    self.error("expected workers integer", code="BOUND")
                w_tok = self.take().text
                self.need(")")
                self.need(";")
                items.append(Node("pipeline_stage", it_at, st_name, (
                    Node("name", fn_at, fn_name),
                    Node("number", q_at, q_tok),
                    Node("number", w_at, w_tok),
                )))
            elif self.accept("wait"):
                waiter = self.name()
                self.need("->")
                aw_at, awaited = self.token.at, self.name()
                self.need(";")
                items.append(Node("pipeline_wait", it_at, waiter, (Node("name", aw_at, awaited),)))
            else:
                self.error("expected 'stage' or 'wait' inside pipeline block")
        return Node("pipeline_decl", start.at, pipe_name, (
            Node("number", drain_at, drain_tok),
            *items,
        ))

    def model_decl(self):
        start = self.take()
        m_name = self.typename()
        bounds = []
        if self.accept("("):
            def _read_bound():
                b_at, b_key = self.token.at, self.name()
                self.need(":")
                v_at = self.token.at
                if not self.text.isdecimal():
                    self.error(f"expected integer bound for {b_key}", code="BOUND")
                return Node("model_bound", b_at, b_key, (Node("number", v_at, self.integer()),))
            bounds = list(self.comma_list(")", _read_bound))
        self.need("{")
        init_at = self.token.at
        self.need("init")
        init_expr = self.expr()
        self.need(";")
        steps = []
        while self.text == "step":
            st_at = self.take().at
            st_name = self.name()
            self.need("when")
            guard_e = self.expr(2)
            self.need("=>")
            next_e = self.expr()
            self.need(";")
            steps.append(Node("model_step", st_at, st_name, (guard_e, next_e)))
        if not steps:
            self.error("model requires at least one 'step <name> when <guard> => <next>;' transition")
        invs = []
        while self.text == "invariant":
            inv_at = self.take().at
            inv_name = self.name()
            self.need(":")
            inv_e = self.expr()
            self.need(";")
            invs.append(Node("model_inv", inv_at, inv_name, (inv_e,)))
        if not invs:
            self.error("model requires at least one 'invariant <name>: <expr>;' clause")
        goals = []
        while self.text == "goal":
            g_at = self.take().at
            g_name = self.name()
            self.need(":")
            g_e = self.expr()
            self.need(";")
            goals.append(Node("model_goal", g_at, g_name, (g_e,)))
        self.need("}")
        return Node("model_decl", start.at, m_name, (
            *bounds,
            Node("model_init", init_at, "", (init_expr,)),
            *steps,
            *invs,
            *goals,
        ))

    def declaration(self):
        start = self.take()
        name = self.typename()
        self.need("=")
        if self.accept("{"):
            parts = self.comma_list("}", lambda: self.named_type("field"))
        elif not (self.domain and TYPE.fullmatch(self.text) and self.tokens[self.i + 1].text == "|") and (
            self.text in ("u8", "u32", "i32", "bool", "?", "[")
            or TYPE.fullmatch(self.text)
            or (self.domain and self.text == "u64")
        ):
            parts = (self.base(),)
        else:
            if not self.domain:
                parts = [Node("variant", self.token.at, self.name())]
                while self.accept("|"):
                    parts.append(Node("variant", self.token.at, self.name()))
                return Node("type", start.at, name, tuple(parts))
            raw_variants = []
            has_payload = False
            while True:
                v_at = self.token.at
                if TYPE.fullmatch(self.text):
                    raw_variants.append(Node("include_error", v_at, self.typename()))
                else:
                    v_name = self.name()
                    if self.accept("("):
                        has_payload = True
                        v_fields = self.comma_list(")", self._adt_field)
                        raw_variants.append(Node("adt_variant", v_at, v_name, v_fields))
                    else:
                        raw_variants.append(Node("variant", v_at, v_name))
                if not self.accept("|"):
                    break
            if not has_payload and self.text != "valid":
                return Node("type", start.at, name, tuple(raw_variants))
            adt_variants = tuple(
                p if p.tag in {"adt_variant", "include_error"} else Node("adt_variant", p.at, p.value)
                for p in raw_variants
            )
            val_at = self.token.at
            self.need("valid")
            return Node("adt", start.at, name, (*adt_variants, Node("valid", val_at, "", (self.expr(),))))
        val_at = self.token.at
        self.need("valid")
        return Node("type", start.at, name, (*parts, Node("valid", val_at, "", (self.expr(),))))

    def module(self):
        at = self.token.at
        items = []
        if not self.domain:
            while self.text == "type":
                items.append(self.declaration())
            while True:
                fn = self.function()
                items.append(fn)
                if not self.text or fn.children[-1].tag == "block":
                    break
            self.end()
            return Node("module", at, "", tuple(items))
        while self.text in {"grant", "use"}:
            items.append(self.grant_decl() if self.text == "grant" else self.use_decl())
        while self.text:
            if self.text == "grant":
                self.error("grant declarations belong at the top of the module", code="E-GRANT-SYNTAX")
            elif self.text == "use":
                self.error("use declarations belong at the top of the module", code="E-USE-SYNTAX")
            elif self._is_type_item():
                items.append(self._read_type_item())
            elif self.text == "lemma":
                items.append(self.lemma_decl())
            elif self.text == "persist":
                items.append(self.persist_decl())
            elif self.text == "migrate":
                items.append(self.migrate_decl())
            elif self.text == "scope":
                items.append(self.scope_decl())
            elif self.text == "pipeline":
                items.append(self.pipeline_decl())
            elif self.text == "model":
                items.append(self.model_decl())
            else:
                items.append(self.function())
        if not items or not any(n.tag in {
            "fn", "kernel", "lemma", "persist_decl", "migrate_decl", "scope_decl", "pipeline_decl", "model_decl",
            "combinator_decl", "workgroup_decl", "float_fn_decl", "float_reduce_decl", "simd_fn_decl",
            "type", "adt", "opaque_type", "refine", "cap", "bundle_decl", "arena", "buf_decl", "symmap_decl",
        } for n in items):
            self.error("expected at least one type, function, kernel, lemma, platform or device declaration")
        self.end()
        return Node("module", at, "", tuple(items))

    def function(self):
        at = self.token.at
        parts = []
        while self.domain and self.text in {
            "@guaranteed", "@atomic", "@idempotent", "@concurrent", "@nonblocking",
            "@host", "@device", "@shared", "@notrap", "@ghost", "@tier1",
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
        if self.domain and self.text == "combinator":
            return self.combinator_decl(at, parts)
        if self.domain and self.text == "workgroup":
            return self.workgroup_decl(at, parts)
        if self.domain and self.text == "float_fn":
            return self.float_fn_decl(at, parts)
        if self.domain and self.text == "float_reduce":
            return self.float_reduce_decl(at, parts)
        if self.domain and self.text == "simd_fn":
            return self.simd_fn_decl(at, parts)
        kernel = self.accept("kernel")
        if self.rust and not kernel:
            if self.text == "pub":
                err = Diagnostic("SYNTAX", self.token.at, "expected 'fn'")
                err.hint = "Omit 'pub'; DAJ module declarations take no visibility modifier."
                raise err
            self.need("fn")
        name = self.name()
        if self.accept("["):
            if self.domain:
                for sz_at, sz_name in self.comma_list("]", lambda: (self.token.at, self.name())):
                    parts.append(Node("size", sz_at, sz_name))
            else:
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
            if self.domain and clause == "post" and self.text == "measure":
                parts.append(self.clause())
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
            elif self.domain and self.text == "trace" and self.tokens[self.i + 1].text.isdigit():
                self.take()
                max_steps = self.take().text
                self.need("{")
                p_steps = []
                while not self.accept("}"):
                    st_at = self.token.at
                    self.need("step")
                    if self.text.startswith('"') and len(self.text) >= 2:
                        st_lbl = self.take().text[1:-1]
                    else:
                        st_lbl = self.name()
                    p_steps.append(Node("prop_step", st_at, st_lbl, (self.block(),)))
                if not p_steps:
                    self.error("trace requires at least one step block")
                item = Node("trace", pos, max_steps, tuple(p_steps))
            elif self.domain and self.text == "ghost" and self.tokens[self.i + 1].text == "let":
                g_at = self.take().at
                if self.tokens[self.i + 1].text == "mut":
                    self.error("ghost bindings are immutable; omit mut")
                b = self.binding()
                item = Node("ghost_let", g_at, b.value, b.children)
            elif self.rust and self.accept("assert"):
                claim = self.expr()
                if self.domain and self.accept("by"):
                    proof_blk = self.block()
                    self.finish()
                    item = Node("assert_by", pos, "", (claim, proof_blk))
                else:
                    self.finish()
                    item = Node("assert", pos, "", (claim,))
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
                elif value.tag == "call" and (value.value == "atomic_add" or (self.domain and self.text == ";")):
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
            operand = self.expr(4 if start.text == "not" else 9)
            if self.domain and start.text == "try" and self.accept("else"):
                self.need("{")
                arms = []
                while not self.accept("}"):
                    m_at, src_v = self.token.at, self.name()
                    binders = (
                        tuple(Node("binder", b.at, b.value) for b in self.comma_list(")", self._binder_node))
                        if self.accept("(") else ()
                    )
                    self.need("=>")
                    rhs_e = self.expr()
                    self.need(",")
                    arms.append(Node("err_map", m_at, src_v, (*binders, rhs_e)))
                if not arms:
                    self.error("empty try-else error mapping", code="ERROR")
                return Node("try_else", start.at, "", (operand, *arms))
            return Node("unary", start.at, start.text, (operand,))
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

    def _binder_node(self):
        at = self.token.at
        if self.domain and self.accept("_"):
            return Node("name", at, "_")
        return Node("name", at, self.name())

    def _variant_ref_name(self):
        if TYPE.fullmatch(self.text) and self.tokens[self.i + 1].text == "::":
            prefix = self.typename()
            self.take()
            return f"{prefix}::{self.name()}"
        return self.name()

    def pattern(self):
        at = self.token.at
        if self.domain and self.text == "_":
            self.error("wildcard '_' is forbidden in match", code="MATCH")
        if self.accept("none"):
            return Node("pattern", at, "none")
        if self.text in ("some", "ok", "err"):
            variant = self.take()
            self.need("(")
            if self.domain and variant.text == "err":
                inner_at = self.token.at
                v_ref = self._variant_ref_name()
                if self.accept("("):
                    binders = self.comma_list(")", self._binder_node)
                    self.need(")")
                    return Node("pattern", at, "err", (Node("adt_err_pat", inner_at, v_ref, binders),))
                if "::" in v_ref:
                    self.need(")")
                    return Node("pattern", at, "err", (Node("name", inner_at, v_ref),))
                args = [Node("name", inner_at, v_ref)]
                while self.accept("|"):
                    args.append(Node("name", self.token.at, self.name()))
                self.need(")")
                return Node("pattern", at, "err", tuple(args))
            arg_node = self._binder_node() if self.domain else Node("name", self.token.at, self.name())
            self.need(")")
            return Node("pattern", at, variant.text, (arg_node,))
        if not self.domain:
            self.error("expected a variant pattern")
        pat_name = self._variant_ref_name()
        if self.accept("("):
            binders = self.comma_list(")", self._binder_node)
            return Node("pattern", at, pat_name, binders)
        if self.text == "|":
            extras = []
            while self.accept("|"):
                ex_at = self.token.at
                if self.text == "_":
                    self.error("wildcard '_' is forbidden in match", code="MATCH")
                extras.append(Node("name", ex_at, self._variant_ref_name()))
            return Node("adt_group_pattern", at, pat_name, tuple(extras))
        return Node("pattern", at, pat_name, ())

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
        if self.domain and self.text == "draw" and self.tokens[self.i + 1].text == "[":
            self.take()
            self.need("[")
            kind_n = self.base()
            self.need("]")
            self.need("(")
            self.need(")")
            return Node("draw", start.at, kind_n.value)
        if self.accept("("):
            outer = end = self.closing.get(self.i - 1)
            while end is not None and self.closing.get(self.i) == end - 1:
                self.take()
                end -= 1
            value = self.expr()
            self.need(")")
            while outer is not None and self.i <= outer:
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
            return Node("number", start.at, self.integer())
        if self.accept("none"):
            return Node("none", start.at)
        name = self.typename() if TYPE.fullmatch(self.text) else self.name()
        if self.domain and TYPE.fullmatch(name):
            if name == "Field" and self.tokens[self.i].text == "[":
                self.take()
                inner_t = self.base().value
                self.need("]")
                self.need("::")
                vname = self.name()
                args = self.comma_list(")", self.expr) if self.accept("(") else ()
                return Node("adt_construct", start.at, f"Field[{inner_t}]::{vname}", args)
            if self.accept("::"):
                vname = self.name()
                args = self.comma_list(")", self.expr) if self.accept("(") else ()
                return Node("adt_construct", start.at, f"{name}::{vname}", args)
        if self.domain and name == "match_adt" and self.accept("["):
            adt_name = self.typename()
            self.need("]")
            self.need("(")
            subj = self.expr()
            self.need(")")
            self.need("{")
            arms = []
            while self.text != "}":
                pat = self.pattern()
                self.need("=>")
                val = self.block() if self.text == "{" else self.expr()
                self.need(",")
                arms.append(Node("arm", pat.at, "", (pat, val)))
            if not arms:
                self.error("empty selection")
            self.need("}")
            return Node("match", start.at, adt_name, (subj, *arms))
        if self.domain and name == "val" and self.accept("["):
            err_t = self.typename()
            self.need("]")
            self.need("(")
            inner = self.expr()
            self.need(")")
            return Node("val_unwrap", start.at, err_t, (inner,))
        if self.domain and name == "try_map" and self.accept("["):
            err_t = self.typename()
            self.need("]")
            self.need("(")
            inner = self.expr()
            self.need(",")
            pairs = self.comma_list(")", self.pair)
            if not pairs:
                self.error("try_map requires error variant mappings", code="ERROR")
            arms = tuple(Node("err_map", p.at, p.value, p.children) for p in pairs)
            return Node("try_else", start.at, err_t, (inner, *arms))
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
        if (self.domain and name in {"sql", "html", "url", "path", "b"}
                and self.text.startswith('"') and len(self.text) >= 2
                and self.token.at.line == start.at.line
                and self.token.at.column == start.at.column + len(name)):
            tok = self.take()
            raw_lit = tok.text[1:-1]
            if name == "b":
                return Node("bytes_lit", start.at, raw_lit)
            from templates import _split_template
            if name in {"sql", "html", "url"}:
                _, holes = _split_template(raw_lit)
                hole_nodes = tuple(Node("name", tok.at, h) for h in holes)
            else:
                hole_nodes = ()
            return Node("template_lit", start.at, name, (Node("string", tok.at, raw_lit), *hole_nodes))
        if self.accept("("):
            return Node("call", start.at, name, self.comma_list(")", self.expr))
        return Node("name", start.at, name)


    def combinator_decl(self, at, ann_parts):
        self.take()  # combinator
        name = self.name()
        self.need("=")
        op_at = self.token.at
        op_kind = self.name()
        if op_kind not in {"reduce_scan", "scatter", "keep", "window", "map"}:
            self.error(f"unknown parallel combinator {op_kind!r}", code="UNSUPPORTED")
        self.need("(")
        kv_pairs = []
        if not self.accept(")"):
            while True:
                k_at, k_name = self.token.at, self.name()
                self.need(":")
                v_at = self.token.at
                if self.accept("["):
                    arr_items = self.comma_list("]", lambda: Node("name", self.token.at, self.name()))
                    v_node = Node("array", v_at, "", arr_items)
                elif self.text.isdigit():
                    v_node = Node("number", v_at, self.integer())
                else:
                    v_node = Node("name", v_at, self.name())
                kv_pairs.append(Node("pair", k_at, k_name, (v_node,)))
                if self.accept(")"):
                    break
                self.need(",")
        self.need(";")
        return Node("combinator_decl", at, name, (*ann_parts, Node("comb_op", op_at, op_kind, tuple(kv_pairs))))

    def workgroup_decl(self, at, ann_parts):
        self.take()  # workgroup
        name = self.name()
        self.need("[")
        w_at = self.token.at
        if not self.text.isdigit():
            self.error("expected integer workgroup size W")
        w_str = self.integer()
        self.need(",")
        s_at = self.token.at
        if not self.text.isdigit():
            self.error("expected integer shared tile size S")
        s_str = self.integer()
        self.need("]")
        self.need("(")
        params = self.comma_list(")", lambda: self.named_type("param"))
        self.need("->")
        res = self.named_type("result")
        blk = self.block()
        return Node("workgroup_decl", at, name, (
            *ann_parts,
            Node("wg_dims", w_at, f"{w_str},{s_str}", (Node("number", w_at, w_str), Node("number", s_at, s_str))),
            *params,
            res,
            blk,
        ))

    def _read_float_literal(self):
        at = self.token.at
        sign = ""
        if self.accept("-"):
            sign = "-"
        if not self.text.isdigit():
            self.error("expected floating-point literal (e.g. 1.0)")
        whole = self.take().text
        self.need(".")
        if not self.text.isdigit():
            self.error("expected fractional digits after '.' in float literal")
        frac = self.take().text
        return Node("float_lit", at, f"{sign}{whole}.{frac}")

    def _float_expr(self, minimum=1):
        left = self._float_atom()
        while self.text in {"+", "-", "*", "/"} and PRECEDENCE[self.text] >= minimum:
            op_tok = self.take()
            power = PRECEDENCE[op_tok.text]
            right = self._float_expr(power + 1)
            left = Node("binary", op_tok.at, op_tok.text, (left, right))
        return left

    def _float_atom(self):
        at = self.token.at
        if self.accept("("):
            inner = self._float_expr()
            self.need(")")
            return inner
        if self.text == "-" and self.tokens[self.i + 1].text.isdigit() and self.tokens[self.i + 2].text == ".":
            return self._read_float_literal()
        if self.text.isdigit() and self.tokens[self.i + 1].text == ".":
            return self._read_float_literal()
        if self.accept("-"):
            return Node("unary", at, "-", (self._float_atom(),))
        ident = self.name()
        if self.accept("("):
            args = self.comma_list(")", self._float_expr)
            return Node("call", at, ident, args)
        return Node("name", at, ident)

    def float_fn_decl(self, at, ann_parts):
        self.take()  # float_fn
        name = self.name()
        self.need("(")
        f_params = []
        if not self.accept(")"):
            while True:
                p_at, p_name = self.token.at, self.name()
                self.need(":")
                if self.text != "f32":
                    self.error("float_fn parameters must have interval type f32[lo..hi]")
                self.take()
                self.need("[")
                lo_lit = self._read_float_literal()
                self.need("..")
                hi_lit = self._read_float_literal()
                self.need("]")
                f_params.append(Node("float_param", p_at, p_name, (lo_lit, hi_lit)))
                if self.accept(")"):
                    break
                self.need(",")
        self.need("->")
        r_at, r_name = self.token.at, self.name()
        self.need(":")
        if self.text != "f32":
            self.error("float_fn return type must be f32")
        b_at = self.take().at
        res_node = Node("result", r_at, r_name, (Node("base", b_at, "f32"),))
        b_open = self.token.at
        self.need("{")
        body_expr = self._float_expr()
        self.need("}")
        blk = Node("block", b_open, "", (Node("tail", body_expr.at, "", (body_expr,)),))
        return Node("float_fn_decl", at, name, (*ann_parts, *f_params, res_node, blk))

    def float_reduce_decl(self, at, ann_parts):
        self.take()  # float_reduce
        name = self.name()
        self.need("=")
        op_at, op_name = self.token.at, self.name()
        if op_name != "tree_sum_f32":
            self.error("expected tree_sum_f32 for float_reduce")
        self.need(";")
        return Node("float_reduce_decl", at, name, (*ann_parts, Node("name", op_at, op_name)))

    def simd_fn_decl(self, at, ann_parts):
        self.take()  # simd_fn
        name = self.name()
        self.need("(")
        params = self.comma_list(")", lambda: self.named_type("param"))
        self.need("->")
        res = self.named_type("result")
        blk = self.block()
        return Node("simd_fn_decl", at, name, (*ann_parts, *params, res, blk))

    def test_case(self):
        start = self.take()
        if self.text.startswith('"') and len(self.text) >= 2:
            label = self.take().text[1:-1]
            if not label.strip():
                self.error("test label cannot be empty")
        else:
            label = self.name()
        return Node("test", start.at, label, (self.block(),))

    def property_case(self):
        start = self.take()
        if self.text.startswith('"') and len(self.text) >= 2:
            label = self.take().text[1:-1]
            if not label.strip():
                self.error("property label cannot be empty")
        else:
            label = self.name()
        cfg = []
        if self.accept("trials"):
            t_at = self.token.at
            if not self.text.isdecimal():
                self.error("expected integer trial count after 'trials'")
            cfg.append(Node("prop_trials", t_at, self.take().text))
        if self.accept("seed"):
            s_at = self.token.at
            if not self.text.isdecimal():
                self.error("expected integer seed after 'seed'")
            cfg.append(Node("prop_seed", s_at, self.take().text))
        return Node("property", start.at, label, (*cfg, self.block()))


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
            while p.text in {"grant", "use"}:
                declarations.append(p.grant_decl() if p.text == "grant" else p.use_decl())
            while p._is_type_item():
                declarations.append(p._read_type_item())
            root = Node("types", p.token.at, "", tuple(declarations))
        elif fragment == "tests" and domain:
            items = []
            while p.text in {"grant", "use"}:
                items.append(p.grant_decl() if p.text == "grant" else p.use_decl())
            while p.text:
                if p._is_type_item():
                    items.append(p._read_type_item())
                elif p.text == "lemma":
                    items.append(p.lemma_decl())
                elif p.text == "persist":
                    items.append(p.persist_decl())
                elif p.text == "migrate":
                    items.append(p.migrate_decl())
                elif p.text == "scope":
                    items.append(p.scope_decl())
                elif p.text == "pipeline":
                    items.append(p.pipeline_decl())
                elif p.text == "model":
                    items.append(p.model_decl())
                elif p.text == "test":
                    items.append(p.test_case())
                elif p.text == "property":
                    items.append(p.property_case())
                else:
                    items.append(p.function())
            if not any(n.tag in {"test", "property"} for n in items):
                p.error("expected at least one test or property block")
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
        return root
    except RecursionError:
        raise Diagnostic("LIMIT", p.token.at, "parser exhausted the Python call stack") from None
