"""Guarded data, Secret[T], single-use (once) release decisions, and release-time revocation checks."""

from copy import deepcopy
from dataclasses import dataclass, replace
import json
from pathlib import Path
import tomllib

from core_check import validate, validate_rule
from core_ir import RANGES, Domain, type_name
from domain_core import Checker, require, typed_domain
from domain_library import SHARED
from domain_proof import Proof, verify as verify_domain
from domain_run import Machine
from library_io import distinct, read
from one_wasm import Image
from parser import parse
from tree import At, Diagnostic, Node


SECRET_TAINT = "__SECRET__"


@dataclass(frozen=True)
class PolicySpec:
    name: str
    capability: str
    error_type: str
    denied_variant: str
    revoked_variant: str
    mismatch_variant: str
    finish_after_revocation: bool = False
    allow_aggregate: bool = False


def _is_secret_type(kind: str) -> bool:
    base = kind.split("!")[0].removeprefix("?")
    return base.startswith("Secret[") and base.endswith("]")


def _is_guarded_type(kind: str) -> tuple[str, str] | None:
    base = kind.split("!")[0].removeprefix("?")
    if base.startswith("Guarded[") and base.endswith("]"):
        inner, pol = base[8:-1].split(",", 1)
        return inner, pol
    return None


def _is_decision_type(kind: str) -> tuple[str, bool] | None:
    base = kind.split("!")[0].removeprefix("?")
    if base.startswith("Decision[") and base.endswith("]"):
        return base[9:-1], False
    if base.startswith("DurableDecision[") and base.endswith("]"):
        return base[16:-1], True
    return None


def _taint_for_type(kind: str, raw_types: dict[str, dict]) -> set[str]:
    base = kind.split("!")[0].removeprefix("?")
    if base.startswith("["):
        base = base.split("]", 1)[1]
    if _is_secret_type(base):
        return {SECRET_TAINT}
    if g := _is_guarded_type(base):
        return {g[1]}
    if base in raw_types:
        acc = set()
        for _, f_kind in raw_types[base].get("fields", ()):
            acc |= _taint_for_type(f_kind, raw_types)
        return acc
    return set()


def _decision_record_name(policy: str, durable: bool) -> str:
    return f"DurableDecision_{policy}" if durable else f"Decision_{policy}"


def _lower_type_name(kind: str) -> str:
    if "!" in kind:
        left, right = kind.split("!", 1)
        return f"{_lower_type_name(left)}!{right}"
    if kind.startswith("?"):
        return "?" + _lower_type_name(kind[1:])
    if kind.startswith("["):
        sz, _, rest = kind[1:].partition("]")
        return f"[{sz}]{_lower_type_name(rest)}"
    if _is_secret_type(kind):
        return _lower_type_name(kind[7:-1])
    if g := _is_guarded_type(kind):
        return _lower_type_name(g[0])
    if d := _is_decision_type(kind):
        pol, durable = d
        return _decision_record_name(pol, durable)
    return kind


class _GuardAnalyzer:
    """Enforces taint confinement, implicit-flow branch rules, Secret opacity, and once-decision linearity."""

    def __init__(self, policies: dict[str, PolicySpec], raw_types: dict[str, dict], fn_headers: dict[str, dict]):
        self.policies = policies
        self.raw_types = raw_types
        self.fn_headers = fn_headers

    def check_and_lower_function(self, fn_node: Node) -> Node:
        params = {}
        once_vars: dict[str, bool] = {}  # var_name -> consumed
        taints: dict[str, set[str]] = {}
        loan_param = None
        result_kind = None
        result_name = None

        lowered_parts = []
        for part in fn_node.children:
            if part.tag == "param":
                raw_k = part.children[0].value
                params[part.value] = raw_k
                if raw_k.startswith("&"):
                    loan_param = (part.value, raw_k)
                    taints[part.value] = set()
                elif _is_decision_type(raw_k):
                    once_vars[part.value] = False
                    taints[part.value] = set()
                else:
                    # A Guarded[T, P] wrapper itself is safe to pass around opaquely;
                    # inspecting its payload produces taint {P}, while Secret[T] is tainted immediately.
                    taints[part.value] = {SECRET_TAINT} if _is_secret_type(raw_k) else set()
                low_base = replace(part.children[0], value=_lower_type_name(raw_k))
                lowered_parts.append(replace(part, children=(low_base,)))
            elif part.tag == "result":
                result_name = part.value
                result_kind = part.children[0].value
                low_base = replace(part.children[0], value=_lower_type_name(result_kind))
                lowered_parts.append(replace(part, children=(low_base,)))
            elif part.tag in ("pre", "post"):
                clause_env = dict(params)
                if part.tag == "post" and result_name:
                    clause_env[result_name] = result_kind
                lowered_parts.append(replace(part, children=(self._lower_clause_expr(part.children[0], clause_env),)))
            elif part.tag == "block":
                low_block, out_taint, _ = self._check_block(
                    part,
                    types_env=dict(params),
                    taint_env=dict(taints),
                    once_env=once_vars,
                    pc_taint=set(),
                    loan=loan_param,
                    expected_return=result_kind,
                )
                self._require_return_confinement(part, out_taint, result_kind)
                lowered_parts.append(low_block)
            else:
                lowered_parts.append(part)

        return replace(fn_node, children=tuple(lowered_parts))

    def _require_return_confinement(self, site: Node, expr_taint: set[str], target_kind: str):
        if SECRET_TAINT in expr_taint:
            if not _is_secret_type(target_kind):
                raise Diagnostic("SECRET_DISCLOSURE", site.at,
                                 f"Secret data cannot flow to non-Secret result {target_kind}")
            return
        if not expr_taint:
            return
        guarded = _is_guarded_type(target_kind)
        allowed = {guarded[1]} if guarded else set()
        leaked = sorted(expr_taint - allowed)
        if leaked:
            raise Diagnostic(
                "DISCLOSURE",
                site.at,
                f"value tainted by policy {', '.join(leaked)} cannot be returned as {target_kind} without a verified release decision",
            )

    def _consume_once(self, site: Node, var_name: str, once_env: dict[str, bool]):
        if var_name not in once_env:
            raise Diagnostic("ONCE", site.at, f"expected a once decision variable, got {var_name}")
        if once_env[var_name]:
            raise Diagnostic("ONCE", site.at, f"once decision {var_name!r} was already consumed and cannot be reused")
        once_env[var_name] = True

    def _lower_clause_expr(self, node: Node, clause_env: dict[str, str]) -> Node:
        tag, val, ch = node.tag, node.value, node.children
        if tag == "call" and val in ("inspect", "secret") and len(ch) == 1:
            return self._lower_clause_expr(ch[0], clause_env)
        if tag == "policy_call":
            op, pol = val.split(":", 1)
            if op == "guard" and len(ch) == 1:
                return self._lower_clause_expr(ch[0], clause_env)
        return replace(node, children=tuple(self._lower_clause_expr(c, clause_env) for c in ch))

    def _check_block(self, block: Node, *, types_env: dict[str, str], taint_env: dict[str, set[str]],
                     once_env: dict[str, bool], pc_taint: set[str], loan, expected_return: str):
        local_types = dict(types_env)
        local_taints = dict(taint_env)
        new_items = []
        last_taint: set[str] = set()
        last_type = "unit"

        for item in block.children:
            tag = item.tag
            if tag in ("let", "var"):
                has_ann = len(item.children) == 2
                init_node = item.children[1] if has_ann else item.children[0]
                low_init, expr_type, expr_taint = self._check_expr(
                    init_node, local_types, local_taints, once_env, pc_taint, loan, expected_return
                )
                declared_type = item.children[0].value if has_ann else expr_type
                combined_taint = expr_taint | pc_taint
                if _is_secret_type(declared_type):
                    combined_taint = {SECRET_TAINT}
                elif g := _is_guarded_type(declared_type):
                    # Storing into Guarded[T, P] discharges taint P onto the wrapper type.
                    if SECRET_TAINT in combined_taint:
                        raise Diagnostic("SECRET_DISCLOSURE", item.at, "Secret value cannot be downgraded to Guarded")
                    extra = combined_taint - {g[1]}
                    if extra:
                        raise Diagnostic("DISCLOSURE", item.at,
                                         f"cannot wrap value tainted by {sorted(extra)} as {declared_type}")
                    combined_taint = set()
                local_types[item.value] = declared_type
                local_taints[item.value] = combined_taint
                if _is_decision_type(declared_type):
                    if init_node.tag == "name" and init_node.value in once_env:
                        self._consume_once(init_node, init_node.value, once_env)
                    once_env[item.value] = False
                if has_ann:
                    low_ann = replace(item.children[0], value=_lower_type_name(declared_type))
                    new_items.append(replace(item, children=(low_ann, low_init)))
                else:
                    new_items.append(replace(item, children=(low_init,)))
            elif tag == "set":
                lhs, rhs = item.children
                low_rhs, rhs_type, rhs_taint = self._check_expr(
                    rhs, local_types, local_taints, once_env, pc_taint, loan, expected_return
                )
                flow_taint = rhs_taint | pc_taint
                # Writing to a capability cell (`store.rows[i].field = ...`) inside a tainted branch or with tainted data!
                if lhs.tag == "get" and loan is not None:
                    cap_root = lhs
                    while cap_root.tag in ("get", "index"):
                        cap_root = cap_root.children[0]
                    if cap_root.tag == "name" and cap_root.value == loan[0]:
                        cap_type = type_name(loan[1])
                        field_kind = self._capability_field_type(cap_type, lhs.value)
                        if SECRET_TAINT in flow_taint and not _is_secret_type(field_kind):
                            raise Diagnostic("SECRET_DISCLOSURE", item.at,
                                             f"Secret data or branch cannot write to {cap_type}.{lhs.value}")
                        g_field = _is_guarded_type(field_kind)
                        allowed = {g_field[1]} if g_field else set()
                        leaked = sorted((flow_taint - {SECRET_TAINT}) - allowed)
                        if leaked:
                            raise Diagnostic(
                                "DISCLOSURE",
                                item.at,
                                f"guarded data or branch ({', '.join(leaked)}) cannot write to unguarded {cap_type}.{lhs.value}",
                            )
                elif lhs.tag == "name" and lhs.value in local_taints:
                    local_taints[lhs.value] = local_taints[lhs.value] | flow_taint
                low_lhs, _, _ = self._check_expr(lhs, local_types, local_taints, once_env, pc_taint, loan, expected_return)
                new_items.append(replace(item, children=(low_lhs, low_rhs)))
            elif tag == "return":
                low_e, e_type, e_taint = self._check_expr(
                    item.children[0], local_types, local_taints, once_env, pc_taint, loan, expected_return
                )
                self._require_return_confinement(item, e_taint | pc_taint, expected_return)
                new_items.append(replace(item, children=(low_e,)))
                last_taint = e_taint | pc_taint
                last_type = e_type
            elif tag == "while":
                guard_node = item.children[0]
                clauses = item.children[1:-1]
                body_block = item.children[-1]
                low_guard, _, g_taint = self._check_expr(
                    guard_node, local_types, local_taints, once_env, pc_taint, loan, expected_return
                )
                if SECRET_TAINT in g_taint:
                    raise Diagnostic("SECRET_DISCLOSURE", guard_node.at, "cannot branch or loop on Secret data")
                low_clauses = [replace(c, children=(self._lower_clause_expr(c.children[0], local_types),))
                               for c in clauses]
                before_once = dict(once_env)
                low_body, _, _ = self._check_block(
                    body_block,
                    types_env=local_types,
                    taint_env=local_taints,
                    once_env=once_env,
                    pc_taint=pc_taint | g_taint,
                    loan=loan,
                    expected_return=expected_return,
                )
                for k, was_used in before_once.items():
                    if not was_used and once_env.get(k):
                        raise Diagnostic("ONCE", body_block.at,
                                         f"outer once decision {k!r} cannot be consumed inside a loop")
                for k in taint_env:
                    if k in local_taints:
                        taint_env[k] = taint_env[k] | local_taints[k]
                new_items.append(replace(item, children=(low_guard, *low_clauses, low_body)))
            elif tag in ("do", "tail"):
                low_e, last_type, e_taint = self._check_expr(
                    item.children[0], local_types, local_taints, once_env, pc_taint, loan, expected_return
                )
                last_taint = e_taint | pc_taint
                new_items.append(replace(item, children=(low_e,)))
            else:
                new_items.append(item)

        for k in taint_env:
            if k in local_taints:
                taint_env[k] = local_taints[k]
        return replace(block, children=tuple(new_items)), last_taint, last_type

    def _capability_field_type(self, cap_type: str, field_name: str) -> str:
        cap_info = self.raw_types.get(cap_type, {})
        row_type = cap_info.get("row_type", "")
        row_fields = dict(self.raw_types.get(row_type, {}).get("fields", ()))
        return row_fields.get(field_name, "u32")

    def _check_expr(self, node: Node, types_env: dict[str, str], taint_env: dict[str, set[str]],
                    once_env: dict[str, bool], pc_taint: set[str], loan, expected_return: str) -> tuple[Node, str, set[str]]:
        tag, val, ch = node.tag, node.value, node.children
        if tag in ("number", "bool", "none"):
            k = "bool" if tag == "bool" else "u32"
            return node, k, set()
        if tag == "name":
            v_type = types_env.get(val, "u32")
            v_taint = set(taint_env.get(val, set()))
            if _is_secret_type(v_type):
                v_taint.add(SECRET_TAINT)
            return node, v_type, v_taint
        if tag == "atomic_block":
            low_b, b_taint, b_type = self._check_block(
                ch[0], types_env=types_env, taint_env=taint_env, once_env=once_env,
                pc_taint=pc_taint, loan=loan, expected_return=expected_return,
            )
            return replace(node, children=(low_b,)), b_type, b_taint
        if tag == "if":
            low_cond, _, c_taint = self._check_expr(
                ch[0], types_env, taint_env, once_env, pc_taint, loan, expected_return
            )
            if SECRET_TAINT in c_taint:
                raise Diagnostic("SECRET_DISCLOSURE", ch[0].at,
                                 "Secret values cannot control branch conditions")
            branch_pc = pc_taint | c_taint
            yes_once = dict(once_env)
            yes_taints = dict(taint_env)
            low_yes, y_taint, y_type = self._check_block(
                ch[1], types_env=types_env, taint_env=yes_taints, once_env=yes_once,
                pc_taint=branch_pc, loan=loan, expected_return=expected_return,
            )
            if len(ch) == 3:
                no_once = dict(once_env)
                no_taints = dict(taint_env)
                low_no, n_taint, _ = self._check_block(
                    ch[2], types_env=types_env, taint_env=no_once and no_taints, once_env=no_once,
                    pc_taint=branch_pc, loan=loan, expected_return=expected_return,
                )
                for k in once_env:
                    once_env[k] = yes_once.get(k, False) or no_once.get(k, False)
                for k in taint_env:
                    taint_env[k] = yes_taints.get(k, set()) | no_taints.get(k, set())
                return replace(node, children=(low_cond, low_yes, low_no)), y_type, (y_taint | n_taint | branch_pc)
            for k in once_env:
                once_env[k] = yes_once.get(k, False)
            for k in taint_env:
                taint_env[k] = taint_env[k] | yes_taints.get(k, set())
            return replace(node, children=(low_cond, low_yes)), y_type, (y_taint | branch_pc)

        if tag == "match":
            low_subj, s_type, s_taint = self._check_expr(
                ch[0], types_env, taint_env, once_env, pc_taint, loan, expected_return
            )
            if SECRET_TAINT in s_taint:
                raise Diagnostic("SECRET_DISCLOSURE", ch[0].at, "Secret values cannot be matched")
            branch_pc = pc_taint | s_taint
            arm_nodes = []
            merged_once = dict(once_env)
            merged_taint = set(branch_pc)
            arm_type = "u32"
            for arm in ch[1:]:
                pat, rhs = arm.children
                arm_types = dict(types_env)
                arm_taints = dict(taint_env)
                arm_once = dict(once_env)
                if pat.children:
                    bind_name = pat.children[0].value
                    payload_t = s_type.split("!")[0] if pat.value == "ok" else s_type.removeprefix("?")
                    arm_types[bind_name] = payload_t
                    arm_taints[bind_name] = set(s_taint)
                    if _is_decision_type(payload_t):
                        arm_once[bind_name] = False
                if rhs.tag == "block":
                    low_rhs, r_taint, arm_type = self._check_block(
                        rhs, types_env=arm_types, taint_env=arm_taints, once_env=arm_once,
                        pc_taint=branch_pc, loan=loan, expected_return=expected_return,
                    )
                else:
                    low_rhs, arm_type, r_taint = self._check_expr(
                        rhs, arm_types, arm_taints, arm_once, branch_pc, loan, expected_return
                    )
                merged_taint |= r_taint
                for k in once_env:
                    merged_once[k] = merged_once[k] or arm_once.get(k, False)
                arm_nodes.append(replace(arm, children=(pat, low_rhs)))
            once_env.update(merged_once)
            return replace(node, children=(low_subj, *arm_nodes)), arm_type, merged_taint

        if tag == "get":
            low_base, b_type, b_taint = self._check_expr(
                ch[0], types_env, taint_env, once_env, pc_taint, loan, expected_return
            )
            clean_b = b_type.removeprefix("&read ").removeprefix("&")
            field_type = "u32"
            if clean_b in self.raw_types:
                info = self.raw_types[clean_b]
                if "row_type" in info:
                    field_type = f"[{info['size']}]{info['row_type']}"
                else:
                    field_type = dict(info.get("fields", ())).get(val, "u32")
            f_taint = set(b_taint)
            if _is_secret_type(field_type):
                f_taint.add(SECRET_TAINT)
            return replace(node, children=(low_base,)), field_type, f_taint

        if tag == "index":
            low_a, a_type, a_taint = self._check_expr(
                ch[0], types_env, taint_env, once_env, pc_taint, loan, expected_return
            )
            low_i, _, i_taint = self._check_expr(
                ch[1], types_env, taint_env, once_env, pc_taint, loan, expected_return
            )
            elem_t = a_type.split("]", 1)[1] if "]" in a_type else "u32"
            return replace(node, children=(low_a, low_i)), elem_t, (a_taint | i_taint)

        if tag == "call" and val == "inspect":
            require(node, len(ch) == 1, "inspect(x) takes one Guarded[T, P] argument")
            low_arg, a_type, a_taint = self._check_expr(
                ch[0], types_env, taint_env, once_env, pc_taint, loan, expected_return
            )
            if _is_secret_type(a_type) or SECRET_TAINT in a_taint:
                raise Diagnostic("SECRET_DISCLOSURE", node.at,
                                 "Secret[T] values can never be inspected or unwrapped")
            g = _is_guarded_type(a_type)
            require(node, g is not None, f"inspect expects Guarded[T, Policy], got {a_type}")
            return low_arg, g[0], (a_taint | {g[1]})

        if tag == "call" and val == "secret":
            require(node, len(ch) == 1, "secret(x) takes one argument")
            low_arg, a_type, _ = self._check_expr(
                ch[0], types_env, taint_env, once_env, pc_taint, loan, expected_return
            )
            return low_arg, f"Secret[{a_type}]", {SECRET_TAINT}

        if tag == "policy_call":
            op, pol = val.split(":", 1)
            require(node, pol in self.policies, f"unknown access policy {pol}", "POLICY")
            pspec = self.policies[pol]
            low_args = []
            arg_types = []
            arg_taints = []
            for a in ch:
                la, at_k, at_t = self._check_expr(a, types_env, taint_env, once_env, pc_taint, loan, expected_return)
                low_args.append(la)
                arg_types.append(at_k)
                arg_taints.append(at_t)

            if op == "guard":
                require(node, len(ch) == 1, f"guard[{pol}](value) takes one argument")
                if SECRET_TAINT in arg_taints[0]:
                    raise Diagnostic("SECRET_DISCLOSURE", node.at, "Secret value cannot be downgraded to Guarded")
                extra = arg_taints[0] - {pol}
                if extra:
                    raise Diagnostic("DISCLOSURE", node.at,
                                     f"cannot wrap value tainted by {sorted(extra)} under {pol}")
                return low_args[0], f"Guarded[{arg_types[0]},{pol}]", set()

            if op == "decide":
                require(node, len(ch) == 3, f"decide[{pol}](&read gate, viewer, doc_id) takes 3 arguments")
                return (Node("call", node.at, f"decide_{pol.lower()}", tuple(low_args)),
                        f"Decision[{pol}]!{pspec.error_type}", set())

            if op == "decide_durable":
                require(node, pspec.finish_after_revocation,
                        f"policy {pol} forbids finish-after-revocation durable decisions", "POLICY")
                require(node, len(ch) == 3, f"decide_durable[{pol}](&read gate, viewer, doc_id) takes 3 arguments")
                return (Node("call", node.at, f"decide_durable_{pol.lower()}", tuple(low_args)),
                        f"DurableDecision[{pol}]!{pspec.error_type}", set())

            if op == "release":
                require(node, len(ch) == 5,
                        f"release[{pol}](&read gate, viewer, doc_id, guarded_val, decision) takes 5 arguments")
                g_arg = _is_guarded_type(arg_types[3])
                if _is_secret_type(arg_types[3]) or SECRET_TAINT in arg_taints[3]:
                    raise Diagnostic("SECRET_DISCLOSURE", ch[3].at, "Secret[T] values can never be released")
                require(ch[3], g_arg is not None and g_arg[1] == pol,
                        f"release[{pol}] requires a Guarded[T, {pol}] value, got {arg_types[3]}", "POLICY")
                dec_info = _is_decision_type(arg_types[4])
                require(ch[4], dec_info == (pol, False) and ch[4].tag == "name",
                        f"release[{pol}] requires a Decision[{pol}] variable", "ONCE")
                self._consume_once(ch[4], ch[4].value, once_env)
                return (Node("call", node.at, f"release_{pol.lower()}", tuple(low_args)),
                        f"{g_arg[0]}!{pspec.error_type}", set())

            if op == "release_durable":
                require(node, pspec.finish_after_revocation,
                        f"policy {pol} does not permit finish-after-revocation release", "POLICY")
                require(node, len(ch) == 5,
                        f"release_durable[{pol}](viewer, doc_id, version, guarded_val, durable_dec) takes 5 arguments")
                g_arg = _is_guarded_type(arg_types[3])
                if _is_secret_type(arg_types[3]) or SECRET_TAINT in arg_taints[3]:
                    raise Diagnostic("SECRET_DISCLOSURE", ch[3].at, "Secret[T] values can never be released")
                require(ch[3], g_arg is not None and g_arg[1] == pol,
                        f"release_durable[{pol}] requires Guarded[T, {pol}]", "POLICY")
                dec_info = _is_decision_type(arg_types[4])
                require(ch[4], dec_info == (pol, True) and ch[4].tag == "name",
                        f"release_durable[{pol}] requires a DurableDecision[{pol}] variable", "ONCE")
                self._consume_once(ch[4], ch[4].value, once_env)
                return (Node("call", node.at, f"release_durable_{pol.lower()}", tuple(low_args)),
                        f"{g_arg[0]}!{pspec.error_type}", set())

            if op == "release_aggregate":
                require(node, pspec.allow_aggregate,
                        f"policy {pol} forbids releasing aggregate/derived counts", "DISCLOSURE")
                require(node, len(ch) == 3,
                        f"release_aggregate[{pol}](&read gate, viewer, count_val) takes 3 arguments")
                if SECRET_TAINT in arg_taints[2]:
                    raise Diagnostic("SECRET_DISCLOSURE", ch[2].at, "Secret values cannot be aggregated")
                extra = arg_taints[2] - {pol}
                if extra:
                    raise Diagnostic("DISCLOSURE", ch[2].at,
                                     f"aggregate value carries unauthorized guard(s) {sorted(extra)}")
                return (Node("call", node.at, f"release_aggregate_{pol.lower()}", tuple(low_args)),
                        f"{arg_types[2]}!{pspec.error_type}", set())

        # Generic recursion for remaining nodes (unary, binary, compare, record, call, etc.)
        low_children = []
        acc_taint: set[str] = set()
        child_types = []
        for idx, sub in enumerate(ch):
            if tag == "call" and val in self.fn_headers and idx < len(self.fn_headers[val]["params"]):
                p_kind = self.fn_headers[val]["params"][idx][1]
                if _is_decision_type(p_kind) and sub.tag == "name":
                    self._consume_once(sub, sub.value, once_env)
            l_sub, s_type, s_taint = self._check_expr(
                sub, types_env, taint_env, once_env, pc_taint, loan, expected_return
            )
            if tag in ("binary", "compare") and SECRET_TAINT in s_taint:
                raise Diagnostic("SECRET_DISCLOSURE", sub.at,
                                 "Secret[T] values cannot participate in arithmetic or non-constant-time comparisons")
            low_children.append(l_sub)
            child_types.append(s_type)
            acc_taint |= s_taint

        inferred_type = "u32"
        if tag in ("compare", "is") or (tag == "binary" and val in ("and", "or", "=>")) or (tag == "unary" and val == "not"):
            inferred_type = "bool"
        elif tag == "unary" and val == "try" and child_types:
            inferred_type = child_types[0].split("!")[0]
        elif tag == "call":
            if val == "ok":
                inferred_type = expected_return
            elif val == "err":
                inferred_type = expected_return
            elif val == "some" and child_types:
                inferred_type = f"?{child_types[0]}"
            elif val in RANGES:
                inferred_type = val
            elif val in self.raw_types:
                inferred_type = val
            elif val in self.fn_headers:
                inferred_type = self.fn_headers[val]["result"]
        elif child_types:
            inferred_type = child_types[0]

        return replace(node, children=tuple(low_children)), inferred_type, acc_taint


class GuardedCatalogue:
    """Compiles and proves a policy-guarded DAJ access module into One Core and Wasm."""

    def __init__(self, policies: dict[str, PolicySpec], types_source: str, components: list[tuple[str, str]],
                 *, timeout_ms: int = 5000):
        self.policies = policies
        self.timeout_ms = timeout_ms

        raw_types: dict[str, dict] = {}
        types: dict[str, Domain] = {}
        for shared_src in (read(SHARED),):
            for node in parse(shared_src, fragment="types", domain=True).children:
                t = typed_domain(node, types)
                validate_rule(t, types)
                types[t.name] = t

        type_nodes = parse(types_source, fragment="types", domain=True).children
        lowered_type_nodes = []
        for node in type_nodes:
            if node.tag == "cap":
                model_node = node.children[0]
                m_val = model_node.children[0].value
                sz = int(m_val[1:m_val.index("]")])
                r_type = m_val.split("]", 1)[1]
                raw_types[node.value] = {"size": sz, "row_type": r_type}
                lowered_type_nodes.append(node)
            elif node.tag == "type" and node.children and node.children[0].tag == "field":
                fields = [(f.value, f.children[0].value) for f in node.children[:-1]]
                raw_types[node.value] = {"fields": fields}
                low_fields = [
                    replace(f, children=(replace(f.children[0], value=_lower_type_name(f.children[0].value)),))
                    for f in node.children[:-1]
                ]
                lowered_type_nodes.append(replace(node, children=(*low_fields, node.children[-1])))
            else:
                raw_types[node.value] = {}
                lowered_type_nodes.append(node)

        for node in lowered_type_nodes:
            if node.tag == "provider":
                types[node.value] = replace(types[node.value], transactional=True)
            else:
                t = typed_domain(node, types)
                validate_rule(t, types)
                Proof(types, timeout_ms).check_type(t)
                types[t.name] = t

        # Synthesize concrete verified decision record types for each policy.
        for pol, pspec in policies.items():
            for durable in (False, True):
                if durable and not pspec.finish_after_revocation:
                    continue
                d_name = _decision_record_name(pol, durable)
                d_fields = (("viewer", "u32"), ("doc_id", "u32")) + ((("version", "u32"),) if durable else ())
                d_node = parse(
                    f"type {d_name} = {{" + ", ".join(f"{k}: {v}" for k, v in d_fields) + "} valid true",
                    fragment="types",
                    domain=True,
                ).children[0]
                t = typed_domain(d_node, types)
                validate_rule(t, types)
                types[t.name] = t

        self.types = types
        self.raw_types = raw_types
        self.functions = {}
        self.records = {}
        self.headers = {}

        # Synthesize and prove policy gate primitives (`decide`, `release`, optional `decide_durable`/`release_durable`/`release_aggregate`).
        for pol, pspec in policies.items():
            self._register_policy_primitives(pol, pspec)

        fn_raw_headers: dict[str, dict] = {}
        parsed_Bodies = []
        for spec_src, body_src in components:
            s_ast = parse(spec_src, "rust", fragment="module", domain=True)
            b_ast = parse(body_src, "rust", fragment="module", domain=True)
            s_fn = s_ast.children[0]
            b_fn = b_ast.children[0]
            require(b_fn, replace(b_fn, children=b_fn.children[:-1]) == s_fn,
                    f"{b_fn.value} changed its approved declaration", "FIXED")
            p_list = [(p.value, p.children[0].value) for p in s_fn.children if p.tag == "param"]
            res_k = next(p.children[0].value for p in s_fn.children if p.tag == "result")
            fn_raw_headers[s_fn.value] = {"params": p_list, "result": res_k}
            parsed_Bodies.append(b_fn)

        analyzer = _GuardAnalyzer(policies, raw_types, fn_raw_headers)
        for b_fn in parsed_Bodies:
            low_node = analyzer.check_and_lower_function(b_fn)
            chk = Checker(self.types, self.headers)
            fn = chk.function(low_node)
            used = {k: self.headers[k] for k in chk.calls}
            validate(fn, self.types, used)
            proof = verify_domain(fn, self.types, used, timeout_ms, implementations=self.functions)
            self.functions[fn.name] = fn
            self.headers[fn.name] = replace(fn, body=None)
            self.records[fn.name] = dict(replacement=None, **proof)

        from discovery import digest, revision
        self.snapshot = digest({k: revision(f) for k, f in self.functions.items()})

    def _register_core_fn(self, source: str):
        node = parse(source, "rust", fragment="module", domain=True).children[0]
        chk = Checker(self.types, self.headers)
        fn = chk.function(node)
        used = {k: self.headers[k] for k in chk.calls}
        validate(fn, self.types, used)
        proof = verify_domain(fn, self.types, used, self.timeout_ms, implementations=self.functions)
        self.functions[fn.name] = fn
        self.headers[fn.name] = replace(fn, body=None)
        self.records[fn.name] = dict(replacement=None, **proof)

    def _register_policy_primitives(self, pol: str, pspec: PolicySpec):
        low = pol.lower()
        cap = pspec.capability
        cap_dom = self.types[cap]
        (table, _), = cap_dom.fields
        limit = cap_dom.size
        err = pspec.error_type
        denied = pspec.denied_variant
        revoked = pspec.revoked_variant
        mismatch = pspec.mismatch_variant
        dec_t = _decision_record_name(pol, False)

        # 1. decide_<policy>: checks doc_id < limit, active (not revoked), and viewer is owner or grantee
        self._register_core_fn(f"""
fn decide_{low}(gate: &read {cap}, viewer: u32, doc_id: u32) -> r: {dec_t} ! {err}
  pre doc_id < {limit}
  post r is err({denied}) == (not gate.{table}[doc_id].active or (gate.{table}[doc_id].owner != viewer and gate.{table}[doc_id].grantee != viewer))
  post not (r is err({revoked})) and not (r is err({mismatch}))
  post r is ok(d) => d.viewer == viewer and d.doc_id == doc_id
{{
  if gate.{table}[doc_id].active and (gate.{table}[doc_id].owner == viewer or gate.{table}[doc_id].grantee == viewer) {{
    ok({{viewer: viewer, doc_id: doc_id}})
  }} else {{
    err({denied})
  }}
}}
""")

        # 2. release_<policy>: verifies decision matches (viewer, doc_id) AND rechecks gate at disclosure time!
        self._register_core_fn(f"""
fn release_{low}(gate: &read {cap}, viewer: u32, doc_id: u32, payload: u32, dec: {dec_t}) -> r: u32 ! {err}
  pre doc_id < {limit}
  post r is err({mismatch}) == (dec.viewer != viewer or dec.doc_id != doc_id)
  post not (r is err({mismatch})) => (r is err({revoked}) == (not gate.{table}[doc_id].active or (gate.{table}[doc_id].owner != viewer and gate.{table}[doc_id].grantee != viewer)))
  post not (r is err({denied}))
  post r is ok(v) => v == payload
{{
  if dec.viewer != viewer or dec.doc_id != doc_id {{
    err({mismatch})
  }} else {{
    if not gate.{table}[doc_id].active or (gate.{table}[doc_id].owner != viewer and gate.{table}[doc_id].grantee != viewer) {{
      err({revoked})
    }} else {{
      ok(payload)
    }}
  }}
}}
""")

        if pspec.finish_after_revocation:
            ddec_t = _decision_record_name(pol, True)
            self._register_core_fn(f"""
fn decide_durable_{low}(gate: &read {cap}, viewer: u32, doc_id: u32) -> r: {ddec_t} ! {err}
  pre doc_id < {limit}
  post r is err({denied}) == (not gate.{table}[doc_id].active or (gate.{table}[doc_id].owner != viewer and gate.{table}[doc_id].grantee != viewer))
  post not (r is err({revoked})) and not (r is err({mismatch}))
  post r is ok(d) => d.viewer == viewer and d.doc_id == doc_id and d.version == gate.{table}[doc_id].version
{{
  if gate.{table}[doc_id].active and (gate.{table}[doc_id].owner == viewer or gate.{table}[doc_id].grantee == viewer) {{
    ok({{viewer: viewer, doc_id: doc_id, version: gate.{table}[doc_id].version}})
  }} else {{
    err({denied})
  }}
}}
""")
            self._register_core_fn(f"""
fn release_durable_{low}(viewer: u32, doc_id: u32, doc_version: u32, payload: u32, dec: {ddec_t}) -> r: u32 ! {err}
  post r is err({mismatch}) == (dec.viewer != viewer or dec.doc_id != doc_id or dec.version != doc_version)
  post not (r is err({denied})) and not (r is err({revoked}))
  post r is ok(v) => v == payload
{{
  if dec.viewer != viewer or dec.doc_id != doc_id or dec.version != doc_version {{
    err({mismatch})
  }} else {{
    ok(payload)
  }}
}}
""")

        if pspec.allow_aggregate:
            self._register_core_fn(f"""
fn release_aggregate_{low}(gate: &read {cap}, viewer: u32, total: u32) -> r: u32 ! {err}
  post r is err({denied}) == (not gate.{table}[0].auditor_enabled or gate.{table}[0].auditor != viewer)
  post not (r is err({revoked})) and not (r is err({mismatch}))
  post r is ok(v) => v == total
{{
  if gate.{table}[0].auditor_enabled and gate.{table}[0].auditor == viewer {{
    ok(total)
  }} else {{
    err({denied})
  }}
}}
""")

    @classmethod
    def load(cls, manifest_path: Path, *, timeout_ms: int = 5000) -> "GuardedCatalogue":
        manifest_path = manifest_path.resolve()
        data = tomllib.loads(read(manifest_path))
        types_src = read(manifest_path.parent / data["types"])
        policies = {}
        for name, cfg in data.get("policy", {}).items():
            policies[name] = PolicySpec(
                name=name,
                capability=cfg["capability"],
                error_type=cfg["error"],
                denied_variant=cfg.get("denied", "denied"),
                revoked_variant=cfg.get("revoked", "revoked"),
                mismatch_variant=cfg.get("mismatch", "mismatch"),
                finish_after_revocation=bool(cfg.get("finish_after_revocation", False)),
                allow_aggregate=bool(cfg.get("allow_aggregate", False)),
            )
        components = [
            (read(manifest_path.parent / row["spec"]), read(manifest_path.parent / row["body"]))
            for row in data.get("component", [])
        ]
        return cls(policies, types_src, components, timeout_ms=timeout_ms)

    def run(self, name: str, inputs: dict, *, wasm: bool = False):
        fn = self.functions[name]
        if wasm:
            grant = type_name(fn.loan[1]) if fn.loan else None
            return Image(self, name, grant=grant).run(deepcopy(inputs))
        machine = Machine(self.types, self.functions)
        res = machine.run(fn, deepcopy(inputs))
        if fn.loan and not fn.loan[1].startswith("&read "):
            return dict(result=res, state={fn.loan[0]: machine.state})
        return res


def command(args) -> int:
    cat = GuardedCatalogue.load(args.path)
    if args.run:
        if not args.inputs:
            raise ValueError("--run requires --inputs")
        inputs = json.loads(read(args.inputs), object_pairs_hook=distinct)
        print(json.dumps(cat.run(args.run, inputs, wasm=args.wasm), indent=2))
        return 0
    report = dict(
        snapshot=cat.snapshot,
        policies=sorted(cat.policies),
        verified_functions=sorted(cat.functions),
    )
    print(json.dumps(report, indent=2))
    return 0
