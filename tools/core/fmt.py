"""Canonical, AST-preserving formatter for Rust-style DAJ sources."""

from dataclasses import dataclass
from pathlib import Path
import sys

from parser import COMPARE, PRECEDENCE, Parser, lex, parse
from stock_rules import Reservation
from tree import At, Diagnostic, Node


def _extract_comments(source: str):
    comments = []
    for lineno, raw in enumerate(source.replace("\r\n", "\n").split("\n"), 1):
        idx = -1
        in_str = False
        for pos, ch in enumerate(raw):
            if ch == '"':
                in_str = not in_str
            elif ch == "#" and not in_str:
                idx = pos
                break
        if idx < 0:
            continue
        body = raw[idx:].rstrip()
        if body.startswith("##"):
            rest = body[2:].lstrip()
            text = f"## {rest}" if rest else "##"
        else:
            rest = body[1:].lstrip()
            text = f"# {rest}" if rest else "#"
        kind = "inline" if raw[:idx].strip() else "line"
        comments.append((lineno, kind, text))
    return comments


def _brace_map(tokens):
    stack = []
    closing = {}
    for tok in tokens:
        if tok.text == "{":
            stack.append(tok.at.line)
        elif tok.text == "}" and stack:
            closing[stack.pop()] = tok.at.line
    return closing


def _max_line(node: Node, closing: dict[int, int]) -> int:
    hi = closing.get(node.at.line, node.at.line)
    for child in node.children:
        hi = max(hi, _max_line(child, closing))
    return hi


def _format_base(text: str) -> str:
    if "!" in text:
        left, right = text.split("!", 1)
        return f"{_format_base(left)} ! {right}"
    if text.startswith("Guarded[") and "," in text:
        return text.replace(",", ", ", 1)
    return text


def _expr_prec(node: Node) -> int:
    if node.tag in ("all", "any", "lambda"):
        return 0
    if node.tag == "binary":
        return PRECEDENCE[node.value]
    if node.tag == "compare":
        return 5
    if node.tag == "is":
        return 6
    if node.tag == "unary":
        return 4 if node.value == "not" else 9
    if node.tag in ("index", "get"):
        return 10
    return 11


def _needs_parens(child: Node, min_prec: int, *, embedded: bool = True) -> bool:
    if embedded and child.tag in ("all", "any", "lambda"):
        return True
    return _expr_prec(child) < min_prec


def _format_pattern(node: Node) -> str:
    if node.tag == "adt_group_pattern":
        return " | ".join([node.value, *(c.value for c in node.children)])
    if not node.children:
        return node.value
    if node.value == "err" and len(node.children) == 1 and node.children[0].tag == "adt_err_pat":
        inner = node.children[0]
        return f"err({inner.value}(" + ", ".join(c.value for c in inner.children) + "))"
    sep = " | " if node.value == "err" and len(node.children) > 1 else ", "
    return f"{node.value}(" + sep.join(c.value for c in node.children) + ")"


def _simple_inline_block(block: Node) -> str | None:
    if block.tag != "block" or len(block.children) != 1:
        return None
    item = block.children[0]
    if item.tag == "tail":
        if item.children[0].tag in ("if", "match", "atomic_block", "while"):
            return None
        return _format_expr(item.children[0], single_line=True)
    if item.tag == "return":
        return f"return {_format_expr(item.children[0], single_line=True)};"
    if item.tag == "set":
        lhs = _format_expr(item.children[0], single_line=True)
        rhs = _format_expr(item.children[1], single_line=True)
        return f"{lhs} = {rhs};"
    return None


def _format_inline_block(block: Node) -> str:
    parts = []
    for item in block.children:
        if item.tag in ("let", "var", "ghost_let"):
            kw = "ghost let" if item.tag == "ghost_let" else ("let mut" if item.tag == "var" else "let")
            if len(item.children) == 2:
                ann = f": {_format_base(item.children[0].value)}"
                init = _format_expr(item.children[1], single_line=True)
            else:
                ann = ""
                init = _format_expr(item.children[0], single_line=True)
            parts.append(f"{kw} {item.value}{ann} = {init};")
        elif item.tag == "return":
            parts.append(f"return {_format_expr(item.children[0], single_line=True)};")
        elif item.tag == "assert":
            parts.append(f"assert {_format_expr(item.children[0], single_line=True)};")
        elif item.tag == "assert_by":
            parts.append(f"assert {_format_expr(item.children[0], single_line=True)} by "
                         f"{_format_inline_block(item.children[1])};")
        elif item.tag == "set":
            parts.append(f"{_format_expr(item.children[0], single_line=True)} = "
                         f"{_format_expr(item.children[1], single_line=True)};")
        elif item.tag == "do":
            expr = item.children[0]
            rendered = _format_expr(expr, single_line=True)
            parts.append(rendered + (";" if expr.tag == "call" else ""))
        elif item.tag == "tail":
            parts.append(_format_expr(item.children[0], single_line=True))
        elif item.tag == "while":
            guard = _format_expr(item.children[0], single_line=True)
            clauses = " ".join(f"{c.tag} {_format_expr(c.children[0], single_line=True)}"
                               for c in item.children[1:-1])
            body = _format_inline_block(item.children[-1])
            parts.append(f"while {guard}\n{clauses}\n{body}")
    return "{ " + " ".join(parts) + " }" if parts else "{}"


def _format_expr(node: Node, *, single_line: bool = False) -> str:
    tag, val, ch = node.tag, node.value, node.children
    if tag in ("number", "bool", "name", "float_lit"):
        return val
    if tag == "bytes_lit":
        return f'b"{val}"'
    if tag == "template_lit":
        return f'{val}"{ch[0].value}"'
    if tag == "none":
        return "none"
    if tag == "array":
        return "[" + ", ".join(_format_expr(c, single_line=single_line) for c in ch) + "]"
    if tag == "record":
        pairs = [f"{p.value}: {_format_expr(p.children[0], single_line=single_line)}" for p in ch]
        return "{" + ", ".join(pairs) + "}"
    if tag == "update":
        pairs = [f"{p.value}: {_format_expr(p.children[0], single_line=single_line)}" for p in ch]
        return "{" + val + " with " + ", ".join(pairs) + "}"
    if tag == "validate":
        return f"valid[{val}]({_format_expr(ch[0], single_line=single_line)})"
    if tag == "sim":
        return f"sim[{val}]({_format_expr(ch[0], single_line=single_line)})"
    if tag == "draw":
        return f"draw[{_format_base(val)}]()"
    if tag == "policy_call":
        op, pol = val.split(":", 1)
        args_s = ", ".join(_format_expr(c, single_line=single_line) for c in ch)
        return f"{op}[{pol}]({args_s})"
    if tag == "adt_construct":
        if not ch:
            return val
        return f"{val}(" + ", ".join(_format_expr(c, single_line=single_line) for c in ch) + ")"
    if tag == "val_unwrap":
        return f"val[{val}]({_format_expr(ch[0], single_line=single_line)})"
    if tag == "try_else":
        inner_s = _format_expr(ch[0], single_line=single_line)
        if val:
            maps = ", ".join(f"{m.value}: {_format_expr(m.children[-1], single_line=True)}" for m in ch[1:])
            return f"try_map[{val}]({inner_s}, {maps})"
        arm_strs = []
        for m in ch[1:]:
            binders = [c.value for c in m.children[:-1]]
            lhs_m = f"{m.value}({', '.join(binders)})" if binders else m.value
            rhs_m = _format_expr(m.children[-1], single_line=True)
            arm_strs.append(f"{lhs_m} => {rhs_m},")
        return f"try {inner_s} else {{ {' '.join(arm_strs)} }}"
    if tag in ("gen", "sum"):
        return f"{tag}[{_format_expr(ch[0], single_line=single_line)}]({_format_expr(ch[1], single_line=single_line)})"
    if tag == "call":
        return f"{val}(" + ", ".join(_format_expr(c, single_line=single_line) for c in ch) + ")"
    if tag == "index":
        target = _format_expr(ch[0], single_line=single_line)
        if _needs_parens(ch[0], 10):
            target = f"({target})"
        return f"{target}[{_format_expr(ch[1], single_line=single_line)}]"
    if tag == "get":
        target = _format_expr(ch[0], single_line=single_line)
        if _needs_parens(ch[0], 10):
            target = f"({target})"
        return f"{target}.{val}"
    if tag == "unary":
        operand = ch[0]
        inner = _format_expr(operand, single_line=single_line)
        min_p = 4 if val == "not" else 9
        if (_needs_parens(operand, min_p)
                or (val == "not" and operand.tag == "is")
                or (val == "-" and operand.tag == "unary" and operand.value == "-")):
            inner = f"({inner})"
        sep = "" if val in ("-", "&") else " "
        return f"{val}{sep}{inner}"
    if tag == "is":
        left = _format_expr(ch[0], single_line=single_line)
        if _needs_parens(ch[0], 6):
            left = f"({left})"
        return f"{left} is {_format_pattern(ch[1])}"
    if tag == "compare":
        ops = val.split(" ")
        parts = []
        for operand in ch:
            rendered = _format_expr(operand, single_line=single_line)
            if _needs_parens(operand, 6):
                rendered = f"({rendered})"
            parts.append(rendered)
        out = [parts[0]]
        for op, rhs in zip(ops, parts[1:]):
            out.append(op)
            out.append(rhs)
        return " ".join(out)
    if tag == "binary":
        prec = PRECEDENCE[val]
        left_s = _format_expr(ch[0], single_line=single_line)
        right_s = _format_expr(ch[1], single_line=single_line)
        if val == "=>":
            if _needs_parens(ch[0], 2):
                left_s = f"({left_s})"
            if ch[1].tag in ("all", "any", "lambda") or (ch[1].tag == "compare" and len(ch[1].children) == 2
                                                         and ch[1].value in ("==", "!=")):
                # Keep `a => (b == c)` parenthesised when nested equivalences appear, e.g. confirm.daj.
                if ch[1].tag in ("all", "any", "lambda") or any(
                        sub.tag in ("all", "any", "is", "binary") for sub in ch[1].children):
                    right_s = f"({right_s})"
        else:
            if _needs_parens(ch[0], prec):
                left_s = f"({left_s})"
            if _needs_parens(ch[1], prec + 1):
                right_s = f"({right_s})"
        return f"{left_s} {val} {right_s}"
    if tag in ("all", "any"):
        lo, hi, body = ch
        hi_s = _format_expr(hi, single_line=single_line)
        if hi.tag in ("all", "any", "lambda"):
            hi_s = f"({hi_s})"
        body_s = _format_expr(body, single_line=single_line)
        if lo.tag == "number" and lo.value == "0":
            return f"{tag} {val} < {hi_s}: {body_s}"
        lo_s = _format_expr(lo, single_line=single_line)
        if lo.tag in ("all", "any", "lambda"):
            lo_s = f"({lo_s})"
        return f"{tag} {val} in {lo_s}..{hi_s}: {body_s}"
    if tag == "lambda":
        params = ", ".join(p.value for p in ch[:-1])
        return f"\\{params} -> {_format_expr(ch[-1], single_line=single_line)}"
    if tag == "if":
        cond = _format_expr(ch[0], single_line=True)
        yes = _simple_inline_block(ch[1])
        if len(ch) == 2:
            if yes is not None:
                candidate = f"if {cond} {{ {yes} }}"
                if single_line or len(candidate) <= 84:
                    return candidate
            return f"if {cond} {_format_inline_block(ch[1])}"
        no = _simple_inline_block(ch[2])
        if yes is not None and no is not None:
            candidate = f"if {cond} {{ {yes} }} else {{ {no} }}"
            if single_line or len(candidate) <= 88:
                return candidate
        return f"if {cond} {_format_inline_block(ch[1])} else {_format_inline_block(ch[2])}"
    if tag == "match":
        subj = _format_expr(ch[0], single_line=True)
        arms = []
        for arm in ch[1:]:
            pat = _format_pattern(arm.children[0])
            rhs = (_format_inline_block(arm.children[1])
                   if arm.children[1].tag == "block"
                   else _format_expr(arm.children[1], single_line=True))
            arms.append(f"{pat} => {rhs},")
        head = f"match_adt[{val}]({subj})" if val else f"match {subj}"
        return f"{head} {{ " + " ".join(arms) + " }"
    if tag == "atomic_block":
        return f"atomic &{val} {_format_inline_block(ch[0])}"
    raise ValueError(f"unsupported expression tag {tag!r}")


@dataclass
class _Line:
    indent: int
    text: str
    start: int
    end: int
    close_brace: bool = False


class _Emitter:
    def __init__(self, closing: dict[int, int]):
        self.closing = closing
        self.lines: list[_Line] = []

    def add(self, indent: int, text: str, start: int, end: int | None = None, *, close_brace: bool = False):
        self.lines.append(_Line(indent, text, start, start if end is None else end, close_brace))

    def emit_named_type(self, node: Node) -> str:
        return f"{node.value}: {_format_base(node.children[0].value)}"

    def emit_type_decl(self, node: Node, indent: int = 0):
        end = _max_line(node, self.closing)
        if node.tag == "grant":
            if node.children:
                self.add(indent, f'grant {node.value} "{node.children[0].value}"', node.at.line, end)
            else:
                self.add(indent, f"grant {node.value}", node.at.line, end)
            return
        if node.tag == "use_decl":
            self.add(indent, f"use {node.value};", node.at.line, end)
            return
        if node.tag == "provider":
            self.add(indent, f"@transactional spec {node.value}", node.at.line, end)
            return
        if node.tag == "derive_decl":
            fmts_s = ", ".join(c.value for c in node.children)
            self.add(indent, f"@derive({fmts_s})", node.at.line, end)
            return
        if node.tag == "bundle_decl":
            fields_s = ", ".join(self.emit_named_type(f) for f in node.children)
            self.add(indent, f"bundle {node.value} {{{fields_s}}}", node.at.line, end)
            return
        if node.tag == "cap":
            model = node.children[0]
            self.add(indent, f"cap {node.value} model {self.emit_named_type(model)}", node.at.line, end)
            return
        if node.tag == "arena":
            cap_n, node_t, id_t = node.children
            self.add(indent, f"arena {node.value}[{cap_n.value}] of {node_t.value} as {id_t.value}",
                     node.at.line, end)
            return
        if node.tag == "buf_decl":
            cap_n, elem_t = node.children
            self.add(indent, f"buf {node.value}[{cap_n.value}] of {_format_base(elem_t.value)}",
                     node.at.line, end)
            return
        if node.tag == "symmap_decl":
            cap_n, val_t = node.children
            suffix = "" if val_t.value == "u32" else f" of {_format_base(val_t.value)}"
            self.add(indent, f"symmap {node.value}[{cap_n.value}]{suffix}",
                     node.at.line, end)
            return
        if node.tag == "policy_decl":
            cap_n, err_n, *opts = node.children
            if not opts:
                self.add(indent, f"policy {node.value} on {cap_n.value} ! {err_n.value} {{}}", node.at.line, end)
            else:
                self.add(indent, f"policy {node.value} on {cap_n.value} ! {err_n.value} {{", node.at.line, node.at.line)
                for opt in opts:
                    self.add(indent + 1, f"{opt.value} = {opt.children[0].value};", opt.at.line, opt.at.line)
                self.add(indent, "}", end, end, close_brace=True)
            return
        if node.tag == "refine":
            parts = list(node.children)
            valid = parts.pop()
            size_s = f"[{parts.pop(0).value}]" if parts and parts[0].tag == "size" else ""
            rep = _format_base(parts[0].value)
            rule = _format_expr(valid.children[0], single_line=True)
            self.add(indent, f"refine {node.value}{size_s} = {rep} valid {rule}", node.at.line, end)
            return
        if node.tag == "adt":
            valid = node.children[-1]
            rule = _format_expr(valid.children[0], single_line=True)
            var_strs = []
            for v in node.children[:-1]:
                if v.tag == "include_error":
                    var_strs.append(v.value)
                elif v.children:
                    fs = ", ".join(self.emit_named_type(f) for f in v.children)
                    var_strs.append(f"{v.value}({fs})")
                else:
                    var_strs.append(v.value)
            self.add(indent, f"type {node.value} = {' | '.join(var_strs)} valid {rule}", node.at.line, end)
            return
        kw_prefix = "opaque type" if node.tag == "opaque_type" else "type"
        children = node.children
        if children and children[0].tag in {"variant", "include_error"}:
            variants = " | ".join(v.value for v in children)
            self.add(indent, f"{kw_prefix} {node.value} = {variants}", node.at.line, end)
            return
        valid = children[-1]
        rule = _format_expr(valid.children[0], single_line=True)
        body_parts = children[:-1]
        if len(body_parts) == 1 and body_parts[0].tag == "base":
            rep = _format_base(body_parts[0].value)
        else:
            fields = ", ".join(self.emit_named_type(f) for f in body_parts)
            rep = "{" + fields + "}"
        self.add(indent, f"{kw_prefix} {node.value} = {rep} valid {rule}", node.at.line, end)

    def emit_lemma(self, node: Node, indent: int = 0):
        parts = list(node.children)
        block = parts.pop()
        sizes = [p for p in parts if p.tag == "size"]
        params = [p for p in parts if p.tag == "param"]
        result = next((p for p in parts if p.tag == "result"), None)
        size_s = f"[{', '.join(s.value for s in sizes)}]" if sizes else ""
        params_s = ", ".join(self.emit_named_type(p) for p in params)
        ret_s = f" -> {self.emit_named_type(result)}" if result else ""
        end_sig = result.at.line if result else (params[-1].at.line if params else node.at.line)
        self.add(indent, f"lemma {node.value}{size_s}({params_s}){ret_s}", node.at.line, end_sig)
        for p in parts:
            if p.tag in ("pre", "measure", "post"):
                self.add(indent + 1, f"{p.tag} {_format_expr(p.children[0], single_line=True)}",
                         p.at.line, _max_line(p, self.closing))
        self.emit_block(block, indent, standalone_open=True)

    def emit_function(self, node: Node, indent: int = 0):
        parts = list(node.children)
        block = parts.pop() if parts and parts[-1].tag == "block" else None
        annotations = [p for p in parts if p.tag in {
            "guaranteed", "atomic", "idempotent", "concurrent", "nonblocking",
            "host", "device", "shared", "notrap", "ghost", "tier1",
        }]
        for ann in annotations:
            arg = f"({ann.value})" if ann.value else ""
            self.add(indent, f"@{ann.tag}{arg}", ann.at.line)
        sizes = [p for p in parts if p.tag == "size"]
        params = [p for p in parts if p.tag == "param"]
        result = next(p for p in parts if p.tag == "result")
        kw = "kernel" if node.tag == "kernel" else "fn"
        size_s = f"[{', '.join(s.value for s in sizes)}]" if sizes else ""
        params_s = ", ".join(self.emit_named_type(p) for p in params)
        sig = f"{kw} {node.value}{size_s}({params_s}) -> {self.emit_named_type(result)}"
        sig_start = params[0].at.line if (annotations and params) else node.at.line
        if annotations:
            sig_start = max(node.at.line, annotations[-1].at.line)
        self.add(indent, sig, sig_start, result.at.line)
        for p in parts:
            if p.tag == "each":
                lo = _format_expr(p.children[0], single_line=True)
                hi = _format_expr(p.children[1], single_line=True)
                self.add(indent + 1, f"each {p.value} in {lo}..{hi}", p.at.line, _max_line(p, self.closing))
            elif p.tag == "changes":
                targets = ", ".join(_format_expr(t, single_line=True) for t in p.children)
                self.add(indent + 1, f"changes {targets}", p.at.line, _max_line(p, self.closing))
            elif p.tag in ("pre", "measure", "post", "example"):
                self.add(indent + 1, f"{p.tag} {_format_expr(p.children[0], single_line=True)}",
                         p.at.line, _max_line(p, self.closing))
        if block is not None:
            self.emit_block(block, indent, standalone_open=True)

    DEVICE_TAGS = {"combinator_decl", "workgroup_decl", "float_fn_decl", "float_reduce_decl", "simd_fn_decl"}

    def emit_device_decl(self, node: Node, indent: int = 0):
        end = _max_line(node, self.closing)
        ann_tags = {
            "guaranteed", "atomic", "idempotent", "concurrent", "nonblocking",
            "host", "device", "shared", "notrap", "ghost",
        }
        anns = [c for c in node.children if c.tag in ann_tags]
        for ann in anns:
            arg = f"({ann.value})" if ann.value else ""
            self.add(indent, f"@{ann.tag}{arg}", ann.at.line)
        rest = [c for c in node.children if c.tag not in ann_tags]
        sig_line = max(node.at.line, anns[-1].at.line) if anns else node.at.line

        if node.tag == "combinator_decl":
            op_n = rest[0]
            kvs = []
            for p in op_n.children:
                v_s = _format_expr(p.children[0], single_line=True)
                kvs.append(f"{p.value}: {v_s}")
            self.add(indent, f"combinator {node.value} = {op_n.value}({', '.join(kvs)});", sig_line, end)
            return
        if node.tag == "float_reduce_decl":
            op_n = rest[0]
            self.add(indent, f"float_reduce {node.value} = {op_n.value};", sig_line, end)
            return
        if node.tag == "workgroup_decl":
            dims_n = rest[0]
            w_n, s_n = dims_n.children
            params = [c for c in rest if c.tag == "param"]
            res = next(c for c in rest if c.tag == "result")
            blk = rest[-1]
            params_s = ", ".join(self.emit_named_type(p) for p in params)
            self.add(
                indent,
                f"workgroup {node.value}[{w_n.value}, {s_n.value}]({params_s}) -> {self.emit_named_type(res)}",
                sig_line,
                res.at.line,
            )
            self.emit_block(blk, indent, standalone_open=True)
            return
        if node.tag == "float_fn_decl":
            f_params = [c for c in rest if c.tag == "float_param"]
            res = next(c for c in rest if c.tag == "result")
            blk = rest[-1]
            p_strs = [f"{fp.value}: f32[{fp.children[0].value}..{fp.children[1].value}]" for fp in f_params]
            self.add(
                indent,
                f"float_fn {node.value}({', '.join(p_strs)}) -> {self.emit_named_type(res)}",
                sig_line,
                res.at.line,
            )
            self.emit_block(blk, indent, standalone_open=True)
            return
        if node.tag == "simd_fn_decl":
            params = [c for c in rest if c.tag == "param"]
            res = next(c for c in rest if c.tag == "result")
            blk = rest[-1]
            params_s = ", ".join(self.emit_named_type(p) for p in params)
            self.add(
                indent,
                f"simd_fn {node.value}({params_s}) -> {self.emit_named_type(res)}",
                sig_line,
                res.at.line,
            )
            self.emit_block(blk, indent, standalone_open=True)
            return
        raise ValueError(f"unknown device declaration {node.tag}")

    def emit_test(self, node: Node, indent: int = 0):
        block = node.children[0]
        label = f'"{node.value}"' if not node.value.isidentifier() or " " in node.value else f'"{node.value}"'
        self.add(indent, f"test {label}", node.at.line, node.at.line)
        self.emit_block(block, indent, standalone_open=True)

    def emit_property(self, node: Node, indent: int = 0):
        *cfg, block = node.children
        head_parts = [f'property "{node.value}"']
        for c in cfg:
            if c.tag == "prop_trials":
                head_parts.append(f"trials {c.value}")
            elif c.tag == "prop_seed":
                head_parts.append(f"seed {c.value}")
        self.add(indent, " ".join(head_parts), node.at.line, node.at.line)
        self.emit_block(block, indent, standalone_open=True)

    def emit_platform_decl(self, node: Node, indent: int = 0):
        end = _max_line(node, self.closing)
        if node.tag == "migrate_decl":
            old_n, new_n = node.children
            self.add(indent, f"migrate {old_n.value} -> {new_n.value} via {node.value};", node.at.line, end)
            return
        if node.tag == "persist_decl":
            via_n, tbl_n, *rest = node.children
            creating, expected = (c.value for c in via_n.children)
            self.add(indent, f"persist {node.value} via {via_n.value}({creating}, {expected}) {{",
                     node.at.line, via_n.at.line)
            k_n, st_n = tbl_n.children
            self.add(indent + 1, f"table {tbl_n.value} key {k_n.value} stamp {st_n.value};", tbl_n.at.line)
            for item in rest:
                if item.tag == "persist_col":
                    f_n, c_n = item.children
                    self.add(indent + 1, f"{item.value} {f_n.value} = {c_n.value};", item.at.line)
                elif item.tag == "persist_frozen":
                    d_n, m_n, a_n = item.children
                    self.add(indent + 1, f"frozen {item.value} = {d_n.value}.{m_n.value} from {a_n.value};", item.at.line)
                elif item.tag == "persist_reserve":
                    sku, key, bal, adj, lines, pick, units, stage, canc, wf, tgt = (c.value for c in item.children)
                    self.add(indent + 1,
                             f"reserve {item.value} key {sku} = {key} balance {bal} via {adj} {{",
                             item.at.line)
                    self.add(indent + 2, f"each {d_n.value}.{lines} as {pick} take {units};", item.at.line)
                    self.add(indent + 2, f"release {stage} = {canc} via {wf}({tgt});", item.at.line)
                    self.add(indent + 1, "}", item.at.line, close_brace=True)
                elif item.tag == "persist_requests":
                    self.add(indent + 1, f"requests {item.value};", item.at.line)
                elif item.tag == "persist_audit":
                    self.add(indent + 1, f"audit {item.value};", item.at.line)
            self.add(indent, "}", end, end, close_brace=True)
            return
        if node.tag == "scope_decl":
            auth_n, drain_n, *spawns = node.children
            self.add(indent, f"scope {node.value}({auth_n.value}: Sched) drain_ms {drain_n.value} {{",
                     node.at.line, drain_n.at.line)
            for sp in spawns:
                tgt_n, ev_n, *limits = sp.children
                if ev_n.value:
                    self.add(indent + 1, f"@service({ev_n.value})", ev_n.at.line)
                if limits:
                    cfg = ", ".join(f"{lm.value}: {lm.children[0].value}" for lm in limits)
                    self.add(indent + 1, f"spawn {sp.value} = {tgt_n.value}({cfg});", sp.at.line)
                else:
                    self.add(indent + 1, f"spawn {sp.value} = {tgt_n.value};", sp.at.line)
            self.add(indent, "}", end, end, close_brace=True)
            return
        if node.tag == "model_decl":
            bounds = [c for c in node.children if c.tag == "model_bound"]
            init_n = next(c for c in node.children if c.tag == "model_init")
            steps = [c for c in node.children if c.tag == "model_step"]
            invs = [c for c in node.children if c.tag == "model_inv"]
            goals = [c for c in node.children if c.tag == "model_goal"]
            b_str = (
                "(" + ", ".join(f"{b.value}: {b.children[0].value}" for b in bounds) + ")"
                if bounds else ""
            )
            self.add(indent, f"model {node.value}{b_str} {{", node.at.line, node.at.line)
            self.add(indent + 1, f"init {_format_expr(init_n.children[0], single_line=True)};", init_n.at.line)
            for st in steps:
                g_s = _format_expr(st.children[0], single_line=True)
                n_s = _format_expr(st.children[1], single_line=True)
                self.add(indent + 1, f"step {st.value} when {g_s} => {n_s};", st.at.line)
            for iv in invs:
                self.add(indent + 1, f"invariant {iv.value}: {_format_expr(iv.children[0], single_line=True)};", iv.at.line)
            for gl in goals:
                self.add(indent + 1, f"goal {gl.value}: {_format_expr(gl.children[0], single_line=True)};", gl.at.line)
            self.add(indent, "}", end, end, close_brace=True)
            return
        if node.tag == "pipeline_decl":
            drain_n, *items = node.children
            self.add(indent, f"pipeline {node.value} drain_ms {drain_n.value} {{", node.at.line, drain_n.at.line)
            for it in items:
                if it.tag == "pipeline_stage":
                    fn_n, q_n, w_n = it.children
                    self.add(indent + 1,
                             f"stage {it.value} = {fn_n.value}(queue: {q_n.value}, workers: {w_n.value});",
                             it.at.line)
                elif it.tag == "pipeline_wait":
                    self.add(indent + 1, f"wait {it.value} -> {it.children[0].value};", it.at.line)
            self.add(indent, "}", end, end, close_brace=True)
            return
        raise ValueError(f"unknown platform declaration {node.tag}")

    def emit_block(self, block: Node, indent: int, *, standalone_open: bool, prefix: str = "", suffix: str = ""):
        close_line = self.closing.get(block.at.line, _max_line(block, self.closing))
        if standalone_open:
            self.add(indent, prefix + "{", block.at.line)
        for item in block.children:
            self.emit_stmt(item, indent + 1)
        self.add(indent, "}" + suffix, close_line, close_line, close_brace=True)

    def emit_if_lines(self, node: Node, indent: int, *, prefix: str = "", suffix: str = ""):
        cond = _format_expr(node.children[0], single_line=True)
        yes_block = node.children[1]
        no_block = node.children[2] if len(node.children) == 3 else None
        yes_inline = _simple_inline_block(yes_block)
        if no_block is None and yes_inline is not None:
            one = f"{prefix}if {cond} {{ {yes_inline} }}{suffix}"
            if len(one) + 2 * indent <= 88:
                self.add(indent, one, node.at.line, _max_line(node, self.closing))
                return
        if no_block is not None and prefix:
            no_inline = _simple_inline_block(no_block)
            if yes_inline is not None and no_inline is not None:
                one = f"{prefix}if {cond} {{ {yes_inline} }} else {{ {no_inline} }}{suffix}"
                if len(one) + 2 * indent <= 92:
                    self.add(indent, one, node.at.line, _max_line(node, self.closing))
                    return
        self.add(indent, f"{prefix}if {cond} {{", node.at.line, yes_block.at.line)
        for sub in yes_block.children:
            self.emit_stmt(sub, indent + 1)
        yes_close = self.closing.get(yes_block.at.line, _max_line(yes_block, self.closing))
        if no_block is None:
            self.add(indent, "}" + suffix, yes_close, yes_close, close_brace=True)
            return
        if (len(no_block.children) == 1 and no_block.children[0].tag in ("tail", "do")
                and no_block.children[0].children[0].tag == "if"):
            # Keep explicit `{ if ... }` blocks valid since Stage 0 forbids bare `else if` without braces!
            pass
        self.add(indent, "} else {", yes_close, no_block.at.line, close_brace=True)
        for sub in no_block.children:
            self.emit_stmt(sub, indent + 1)
        no_close = self.closing.get(no_block.at.line, _max_line(no_block, self.closing))
        self.add(indent, "}" + suffix, no_close, no_close, close_brace=True)

    def emit_match_lines(self, node: Node, indent: int, *, prefix: str = "", suffix: str = ""):
        subj = _format_expr(node.children[0], single_line=True)
        head = f"match_adt[{node.value}]({subj})" if node.value else f"match {subj}"
        self.add(indent, f"{prefix}{head} {{", node.at.line, node.children[0].at.line)
        for arm in node.children[1:]:
            pat = _format_pattern(arm.children[0])
            rhs = arm.children[1]
            if rhs.tag == "block":
                inline = _simple_inline_block(rhs)
                if inline is not None and len(f"{pat} => {{ {inline} }},") + 2 * (indent + 1) <= 88:
                    self.add(indent + 1, f"{pat} => {{ {inline} }},", arm.at.line, _max_line(arm, self.closing))
                else:
                    self.add(indent + 1, f"{pat} => {{", arm.at.line, rhs.at.line)
                    for sub in rhs.children:
                        self.emit_stmt(sub, indent + 2)
                    close = self.closing.get(rhs.at.line, _max_line(rhs, self.closing))
                    self.add(indent + 1, "},", close, close, close_brace=True)
            elif rhs.tag == "if":
                self.emit_if_lines(rhs, indent + 1, prefix=f"{pat} => ", suffix=",")
            elif rhs.tag == "match":
                self.emit_match_lines(rhs, indent + 1, prefix=f"{pat} => ", suffix=",")
            else:
                self.add(indent + 1, f"{pat} => {_format_expr(rhs, single_line=True)},",
                         arm.at.line, _max_line(arm, self.closing))
        end = _max_line(node, self.closing)
        self.add(indent, "}" + suffix, end, end, close_brace=True)

    def emit_stmt(self, item: Node, indent: int):
        tag = item.tag
        if tag in ("let", "var", "ghost_let"):
            kw = "ghost let" if tag == "ghost_let" else ("let mut" if tag == "var" else "let")
            if len(item.children) == 2:
                ann = f": {_format_base(item.children[0].value)}"
                init = item.children[1]
            else:
                ann = ""
                init = item.children[0]
            prefix = f"{kw} {item.value}{ann} = "
            if init.tag == "if":
                self.emit_if_lines(init, indent, prefix=prefix, suffix=";")
            elif init.tag == "match":
                self.emit_match_lines(init, indent, prefix=prefix, suffix=";")
            else:
                self.add(indent, f"{prefix}{_format_expr(init, single_line=True)};",
                         item.at.line, _max_line(item, self.closing))
            return
        if tag == "set":
            lhs = _format_expr(item.children[0], single_line=True)
            rhs = item.children[1]
            if rhs.tag == "if":
                self.emit_if_lines(rhs, indent, prefix=f"{lhs} = ", suffix=";")
            elif rhs.tag == "match":
                self.emit_match_lines(rhs, indent, prefix=f"{lhs} = ", suffix=";")
            else:
                self.add(indent, f"{lhs} = {_format_expr(rhs, single_line=True)};",
                         item.at.line, _max_line(item, self.closing))
            return
        if tag == "return":
            expr = item.children[0]
            if expr.tag == "if":
                self.emit_if_lines(expr, indent, prefix="return ", suffix=";")
            elif expr.tag == "match":
                self.emit_match_lines(expr, indent, prefix="return ", suffix=";")
            else:
                self.add(indent, f"return {_format_expr(expr, single_line=True)};",
                         item.at.line, _max_line(item, self.closing))
            return
        if tag == "assert":
            self.add(indent, f"assert {_format_expr(item.children[0], single_line=True)};",
                     item.at.line, _max_line(item, self.closing))
            return
        if tag == "assert_by":
            claim_s = _format_expr(item.children[0], single_line=True)
            proof_blk = item.children[1]
            if not proof_blk.children:
                self.add(indent, f"assert {claim_s} by {{}};", item.at.line, _max_line(item, self.closing))
            else:
                self.add(indent, f"assert {claim_s} by {{", item.at.line, proof_blk.at.line)
                for sub in proof_blk.children:
                    self.emit_stmt(sub, indent + 1)
                close = self.closing.get(proof_blk.at.line, _max_line(proof_blk, self.closing))
                self.add(indent, "};", close, close, close_brace=True)
            return
        if tag == "trace":
            self.add(indent, f"trace {item.value} {{", item.at.line, item.at.line)
            for st in item.children:
                self.add(indent + 1, f'step "{st.value}"', st.at.line, st.at.line)
                self.emit_block(st.children[0], indent + 1, standalone_open=True)
            close = self.closing.get(item.at.line, _max_line(item, self.closing))
            self.add(indent, "}", close, close, close_brace=True)
            return
        if tag == "while":
            guard = _format_expr(item.children[0], single_line=True)
            self.add(indent, f"while {guard}", item.at.line, _max_line(item.children[0], self.closing))
            for clause in item.children[1:-1]:
                self.add(indent + 1, f"{clause.tag} {_format_expr(clause.children[0], single_line=True)}",
                         clause.at.line, _max_line(clause, self.closing))
            self.emit_block(item.children[-1], indent, standalone_open=True)
            return
        if tag == "for":
            lo = _format_expr(item.children[0], single_line=True)
            hi = _format_expr(item.children[1], single_line=True)
            self.add(indent, f"for {item.value} in {lo}..{hi}", item.at.line,
                     _max_line(item.children[1], self.closing))
            for clause in item.children[2:-1]:
                self.add(indent + 1, f"{clause.tag} {_format_expr(clause.children[0], single_line=True)}",
                         clause.at.line, _max_line(clause, self.closing))
            self.emit_block(item.children[-1], indent, standalone_open=True)
            return
        if tag in ("do", "tail"):
            expr = item.children[0]
            if expr.tag == "if":
                self.emit_if_lines(expr, indent)
            elif expr.tag == "match":
                self.emit_match_lines(expr, indent)
            elif expr.tag == "atomic_block":
                inner = expr.children[0]
                self.add(indent, f"atomic &{expr.value} {{", expr.at.line, inner.at.line)
                for sub in inner.children:
                    self.emit_stmt(sub, indent + 1)
                close = self.closing.get(inner.at.line, _max_line(inner, self.closing))
                self.add(indent, "}", close, close, close_brace=True)
            else:
                semi = ";" if (tag == "do" and expr.tag == "call") else ""
                self.add(indent, _format_expr(expr, single_line=True) + semi,
                         item.at.line, _max_line(item, self.closing))
            return
        raise ValueError(f"unsupported statement tag {tag!r}")


def _merge_comments(lines: list[_Line], comments: list[tuple[int, str, str]]) -> str:
    if not lines:
        return "\n".join(text for _, _, text in comments) + ("\n" if comments else "")
    inline_by_line: dict[int, list[str]] = {}
    standalone: list[tuple[int, str]] = []
    for lineno, kind, text in comments:
        if kind == "inline":
            inline_by_line.setdefault(lineno, []).append(text)
        else:
            standalone.append((lineno, text))

    # Attach each inline comment to the last emitted code line covering its source line.
    attached_inline: dict[int, list[str]] = {}
    for lineno, texts in inline_by_line.items():
        target = None
        for idx, line in enumerate(lines):
            if line.start <= lineno <= line.end:
                target = idx
        if target is None:
            for idx, line in enumerate(lines):
                if line.start <= lineno:
                    target = idx
        if target is None:
            target = 0
        attached_inline.setdefault(target, []).extend(texts)

    out: list[str] = []
    c_idx = 0
    for idx, line in enumerate(lines):
        while c_idx < len(standalone) and standalone[c_idx][0] <= line.start:
            c_indent = line.indent + 1 if line.close_brace else line.indent
            out.append("  " * c_indent + standalone[c_idx][1])
            c_idx += 1
        rendered = "  " * line.indent + line.text
        if idx in attached_inline:
            rendered += "  " + " ".join(attached_inline[idx])
        out.append(rendered)
    while c_idx < len(standalone):
        out.append(standalone[c_idx][1])
        c_idx += 1
    return "\n".join(out) + "\n"


def _parse_persist_lines(source: str, closing: dict[int, int]):
    p = Parser(source, "rust", domain=True)
    start = p.token.at.line
    p.need("persist")
    cap = p.typename()
    p.need(".")
    rows = p.name()
    p.need("via")
    op = p.name()
    p.need("(")
    creating = p.name()
    p.need(",")
    expected = p.name()
    p.need(")")
    brace_line = p.token.at.line
    p.need("{")
    em = _Emitter(closing)
    em.add(0, f"persist {cap}.{rows} via {op}({creating}, {expected}) {{", start, brace_line)
    t_line = p.token.at.line
    p.need("table")
    table = p.name()
    p.need("key")
    key = p.name()
    p.need("stamp")
    stamp = p.name()
    end_t = p.token.at.line
    p.need(";")
    em.add(1, f"table {table} key {key} stamp {stamp};", t_line, end_t)
    while p.text in {"column", "version"}:
        c_start = p.token.at.line
        role = p.take().text
        field = p.name()
        p.need("=")
        col = p.name()
        c_end = p.token.at.line
        p.need(";")
        em.add(1, f"{role} {field} = {col};", c_start, c_end)
    f_start = p.token.at.line
    p.need("frozen")
    frozen = p.name()
    p.need("=")
    doc = p.name()
    p.need(".")
    member = p.name()
    p.need("from")
    arg = p.name()
    f_end = p.token.at.line
    p.need(";")
    em.add(1, f"frozen {frozen} = {doc}.{member} from {arg};", f_start, f_end)
    if p.text == "reserve":
        r_start = p.token.at.line
        p.take()
        res = Reservation.parse(p, doc)
        r_close = p.tokens[p.i - 1].at.line
        em.add(1, (f"reserve {res.table} key {res.sku} = {res.key} "
                   f"balance {res.balance} via {res.adjust} {{"), r_start, r_start)
        em.add(2, f"each {doc}.{res.lines} as {res.pick} take {res.units};", r_start, r_close)
        em.add(2, f"release {res.stage} = {res.cancelled} via {res.workflow}({res.target});", r_start, r_close)
        em.add(1, "}", r_close, r_close, close_brace=True)
    req_start = p.token.at.line
    p.need("requests")
    requests = p.name()
    req_end = p.token.at.line
    p.need(";")
    em.add(1, f"requests {requests};", req_start, req_end)
    aud_start = p.token.at.line
    p.need("audit")
    audit = p.name()
    aud_end = p.token.at.line
    p.need(";")
    em.add(1, f"audit {audit};", aud_start, aud_end)
    close_l = p.token.at.line
    p.need("}")
    p.end()
    em.add(0, "}", close_l, close_l, close_brace=True)
    snapshot = (cap, rows, op, creating, expected, table, key, stamp, frozen, doc, member, arg, requests, audit)
    return em.lines, snapshot


def _parse_scope_lines(source: str, closing: dict[int, int]):
    p = Parser(source, "rust", domain=True)
    start = p.token.at.line
    p.need("scope")
    owner = p.name()
    p.need("(")
    auth = p.name()
    p.need(":")
    p.need("Sched")
    p.need(")")
    p.need("drain_ms")
    if not p.text.isdecimal():
        p.error("expected drain_ms integer")
    drain = int(p.take().text)
    brace_l = p.token.at.line
    p.need("{")
    em = _Emitter(closing)
    em.add(0, f"scope {owner}({auth}: Sched) drain_ms {drain} {{", start, brace_l)
    items = []
    while not p.accept("}"):
        event = ""
        if p.text == "@service":
            s_line = p.take().at.line
            p.need("(")
            event = p.name()
            s_end = p.token.at.line
            p.need(")")
            em.add(1, f"@service({event})", s_line, s_end)
        sp_start = p.token.at.line
        p.need("spawn")
        name = p.name()
        p.need("=")
        target = p.name()
        if event:
            p.need("(")
            limits = []
            for idx, field in enumerate(("queue", "workers", "outcomes")):
                if idx:
                    p.need(",")
                p.need(field)
                p.need(":")
                if not p.text.isdecimal():
                    p.error(f"expected {field} integer")
                limits.append((field, int(p.take().text)))
            p.need(")")
            sp_end = p.token.at.line
            p.need(";")
            cfg = ", ".join(f"{k}: {v}" for k, v in limits)
            em.add(1, f"spawn {name} = {target}({cfg});", sp_start, sp_end)
            items.append((event, name, target, tuple(limits)))
        else:
            sp_end = p.token.at.line
            p.need(";")
            em.add(1, f"spawn {name} = {target};", sp_start, sp_end)
            items.append(("", name, target, ()))
    close_l = p.tokens[p.i - 1].at.line
    p.end()
    em.add(0, "}", close_l, close_l, close_brace=True)
    return em.lines, (owner, auth, drain, tuple(items))


def _parse_reduce_lines(source: str, closing: dict[int, int]):
    p = Parser(source, "rust")
    start = p.token.at.line
    p.need("reduce")
    name = p.name()
    p.need("[")
    n = p.name()
    p.need("]")
    p.need("(")
    xs = p.name()
    for tok in [":", "[", n, "]", "u8", ")", "->"]:
        p.need(tok)
    r = p.name()
    p.need(":")
    sig_end = p.token.at.line
    p.need("f32")
    pre_start = p.token.at.line
    for tok in ["pre", n, "<="]:
        p.need(tok)
    if not p.text.isdecimal():
        p.error("expected an unsigned literal")
    limit_end = p.token.at.line
    limit = int(p.take().text)
    post_start = p.token.at.line
    for tok in ["post", "exact", r, "==", "sum", "(", xs, ")", "/"]:
        p.need(tok)
    if not p.text.isdecimal():
        p.error("expected an unsigned literal")
    post_end = p.token.at.line
    divisor = int(p.take().text)
    p.end()
    em = _Emitter(closing)
    em.add(0, f"reduce {name}[{n}]({xs}: [{n}]u8) -> {r}: f32", start, sig_end)
    em.add(1, f"pre {n} <= {limit}", pre_start, limit_end)
    em.add(1, f"post exact {r} == sum({xs}) / {divisor}", post_start, post_end)
    return em.lines, (name, n, xs, r, limit, divisor)


def _parse_migrate_lines(source: str, closing: dict[int, int]):
    p = Parser(source, "rust", domain=True)
    start = p.token.at.line
    p.need("migrate")
    old_cap = p.typename()
    p.need(".")
    old_rows = p.name()
    p.need("->")
    new_cap = p.typename()
    p.need(".")
    new_rows = p.name()
    p.need("via")
    via_fn = p.name()
    end_l = p.token.at.line
    p.need(";")
    p.end()
    em = _Emitter(closing)
    em.add(0, f"migrate {old_cap}.{old_rows} -> {new_cap}.{new_rows} via {via_fn};", start, end_l)
    return em.lines, (old_cap, old_rows, new_cap, new_rows, via_fn)


def detect_kind(source: str, fragment: str = "auto"):
    tokens = lex(source, domain=True)
    first = tokens[0].text
    if fragment != "auto":
        return fragment, tokens
    if first == "persist":
        try:
            _parse_persist_lines(source, _brace_map(tokens))
            return "persist", tokens
        except Diagnostic:
            return "module", tokens
    if first == "migrate":
        try:
            _parse_migrate_lines(source, _brace_map(tokens))
            return "migrate", tokens
        except Diagnostic:
            return "module", tokens
    if first == "scope":
        try:
            _parse_scope_lines(source, _brace_map(tokens))
            return "scope", tokens
        except Diagnostic:
            return "module", tokens
    if first in {"pipeline", "model", "combinator", "workgroup", "float_fn", "float_reduce", "simd_fn"}:
        return "module", tokens
    if first == "reduce":
        return "reduce", tokens
    if first == "{":
        return "block", tokens
    if first == "inv":
        return "proof", tokens
    if first == "post":
        return "spec", tokens
    if first == "use":
        return ("tests" if any(tok.text == "test" for tok in tokens) else "module"), tokens
    if first in {"test", "property"} or any(tok.text in {"test", "property"} for tok in tokens):
        return "tests", tokens
    if first in {"", "cap", "bundle", "@transactional", "@derive", "type", "refine", "opaque", "arena", "buf", "symmap", "grant", "policy"}:
        if first == "":
            return "types", tokens
        try:
            parse(source, "rust", fragment="types", domain=True)
            return "types", tokens
        except Diagnostic:
            return "module", tokens
    return "module", tokens


def format_declaration(node: Node, *, signature_only: bool = False) -> str:
    """Render one parsed type or function for a separate compilation unit."""
    emitter = _Emitter({})
    if node.tag == "fn":
        if signature_only:
            node = Node("fn", node.at, node.value, tuple(c for c in node.children if c.tag != "block"))
        emitter.emit_function(node)
    else:
        emitter.emit_type_decl(node)
    text = _merge_comments(emitter.lines, [])
    # The signature scanner locates bodies by their braces. In an interface
    # the empty block is only a delimiter and is never emitted or executed.
    return text + ("{\n}\n" if signature_only else "")


def format_source(source: str, *, fragment: str = "auto") -> str:
    """Format Rust-style DAJ source and verify syntax-tree preservation."""
    kind, tokens = detect_kind(source, fragment)
    closing = _brace_map(tokens)
    comments = _extract_comments(source)

    if kind == "persist":
        lines, snap = _parse_persist_lines(source, closing)
        out = _merge_comments(lines, comments)
        _, check_snap = _parse_persist_lines(out, _brace_map(lex(out, domain=True)))
        if check_snap != snap:
            raise Diagnostic("FORMAT", At(1, 1), "formatter altered persist declaration")
        return out

    if kind == "migrate":
        lines, snap = _parse_migrate_lines(source, closing)
        out = _merge_comments(lines, comments)
        _, check_snap = _parse_migrate_lines(out, _brace_map(lex(out, domain=True)))
        if check_snap != snap:
            raise Diagnostic("FORMAT", At(1, 1), "formatter altered migrate declaration")
        return out

    if kind == "scope":
        lines, snap = _parse_scope_lines(source, closing)
        out = _merge_comments(lines, comments)
        _, check_snap = _parse_scope_lines(out, _brace_map(lex(out, domain=True)))
        if check_snap != snap:
            raise Diagnostic("FORMAT", At(1, 1), "formatter altered scope declaration")
        return out

    if kind == "reduce":
        lines, snap = _parse_reduce_lines(source, closing)
        out = _merge_comments(lines, comments)
        _, check_snap = _parse_reduce_lines(out, _brace_map(lex(out, domain=True)))
        if check_snap != snap:
            raise Diagnostic("FORMAT", At(1, 1), "formatter altered reduce declaration")
        return out

    domain = True
    if kind == "tests":
        ast = parse(source, "rust", fragment="tests", domain=True)
    elif kind in {"module", "block", "proof", "spec"}:
        try:
            ast = parse(source, "rust", fragment=kind, domain=False)
            domain = False
        except Diagnostic:
            ast = parse(source, "rust", fragment=kind, domain=True)
    else:
        ast = parse(source, "rust", fragment="types", domain=True)

    _TYPE_TAGS = {"grant", "use_decl", "derive_decl", "type", "adt", "refine", "opaque_type", "cap", "bundle_decl", "provider", "arena", "buf_decl", "symmap_decl", "policy_decl"}
    _PLATFORM_TAGS = {"persist_decl", "migrate_decl", "scope_decl", "pipeline_decl", "model_decl"}
    _DEVICE_TAGS = _Emitter.DEVICE_TAGS
    em = _Emitter(closing)
    if kind == "tests":
        for child in ast.children:
            if child.tag in _TYPE_TAGS:
                em.emit_type_decl(child)
            elif child.tag in _PLATFORM_TAGS:
                em.emit_platform_decl(child)
            elif child.tag in _DEVICE_TAGS:
                em.emit_device_decl(child)
            elif child.tag == "lemma":
                em.emit_lemma(child)
            elif child.tag == "test":
                em.emit_test(child)
            elif child.tag == "property":
                em.emit_property(child)
            else:
                em.emit_function(child)
    elif kind == "module":
        for child in ast.children:
            if child.tag in _TYPE_TAGS:
                em.emit_type_decl(child)
            elif child.tag in _PLATFORM_TAGS:
                em.emit_platform_decl(child)
            elif child.tag in _DEVICE_TAGS:
                em.emit_device_decl(child)
            elif child.tag == "lemma":
                em.emit_lemma(child)
            else:
                em.emit_function(child)
    elif kind == "types":
        for child in ast.children:
            em.emit_type_decl(child)
    elif kind == "block":
        em.emit_block(ast, 0, standalone_open=True)
    elif kind in {"proof", "spec"}:
        for clause in ast.children:
            em.add(0, f"{clause.tag} {_format_expr(clause.children[0], single_line=True)}",
                   clause.at.line, _max_line(clause, closing))

    out = _merge_comments(em.lines, comments)
    reparsed = parse(out, "rust", fragment=kind, domain=domain)
    if reparsed != ast:
        raise Diagnostic("FORMAT", At(1, 1), "formatter altered syntax tree")
    return out


def command(args) -> int:
    from library_io import read
    raw = args.path.read_bytes()
    has_crlf = b"\r\n" in raw
    text = read(args.path)
    formatted = format_source(text, fragment=args.fragment)
    canonical = (not has_crlf) and (text if text.endswith("\n") else text + "\n") == formatted and text == formatted
    if args.check:
        if not canonical:
            print(f"{args.path}: needs formatting", file=sys.stderr)
            return 1
        return 0
    if args.write:
        if not canonical:
            args.path.write_bytes(formatted.encode("utf-8"))
        return 0
    sys.stdout.write(formatted)
    return 0
