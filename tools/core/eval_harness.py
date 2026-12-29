"""Offline MCP Model Evaluation & Paired Editing/Context/Adapter Benchmark Harness (`daj eval-bench`).

Implements `vision/language.md` §16.5 and `vision/training.md` §7:
  - Strict loopback-only local OpenAI-compatible HTTP client (`127.0.0.1` / `localhost`
    ONLY — refuses any remote host so code and prompts stay 100% local).
  - Supports optional `daj_v0.gbnf` grammar-constrained decoding on `llama-server`.
  - Connects the model directly to `ToolServer` (`daj_verify`, `daj_edit`, `daj_view`,
    `daj_canon`, `daj_explain`) across bounded repair rounds, tracking:
      * Total tokens spent across ALL attempts (including failed ones) + tokens per
        verified completion (`None` when verified completions == 0),
      * First-attempt parse/type-check rate and first-attempt verification rate,
      * Tool calls, repair rounds, runtime `check(...)` counts,
      * Contract-weakening attempts (scored 0 / rejected via `reject_gaming_candidate`),
      * Unsupported Rust habits (`println!`, `.unwrap()`, `&mut`, `Vec<`, `impl `, `_ =>`).
  - Runs four empirical protocols:
      1. Held-out Unified `.daj` Toolchain Suite (refinements, payload ADTs + `Field[T]`,
         trading-bot contract evolution, and array loop invariants),
      2. Paired Editing Trial: `text_patch` vs compiler-assisted `structured_edit` (`daj_edit`),
      3. Paired Context Trial: `interface_view` (`daj_view`, <= 25% tokens) vs `full_source`,
      4. Sorting Repair Suite (`sort_lab.py` 3 faulty programs, fixed-length or all-length inductive)
         + Proof-Automation vs Proof-Assistance split + General-Ability conversation sanity check,
      5. 4-Way Adapter Comparison Matrix (`base_with_card`, `adapter_no_card`,
         `adapter_with_card`, `previous_adapter`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import re
import time
from typing import Any, Callable
from urllib.parse import urlparse

from corpus import reject_gaming_candidate
from domain_core import Checker
from domain_library import Catalogue
from fmt import format_source
from grammar import DAJ_GBNF
from interface_view import build_interface_view, count_approx_tokens
from parser import parse
import sort_lab
from stdlib_lib import STDLIB_MANIFEST
from tool_server import ToolServer
from trading_desk import TRADING_MANIFEST
from tree import Diagnostic, walk


HERE = Path(__file__).resolve().parent
STAGE0_RUST_CARD = HERE.parent / "stage0" / "rust_card.md"

COMPACT_UNIFIED_PRIMER = """You write canonical Rust-style DAJ (v0). Key rules:
- Return ONLY canonical DAJ code (or JSON when asked for a structured edit operation). No prose.
- Never alter the approved function signature, `pre`, `post`, `changes`, or nominal `type`/`refine` declarations.
- Integer types: `u8`, `u32`, `i32`, `u64`, `bool`. Cast explicitly (`u32(x)`, `u64(x)`, `i32(x)`, `u8(x)`).
- Refinement & nominal constructors wrap explicitly: `MarkCents(x)`, `BasisPts(x)`.
- Payload ADTs construct with `Type::variant` or `Type::variant(arg)` and match exhaustively without `_`:
  `match x { unset => a, empty => b, set(v) => c }`
- Three-state `Field[T]` has variants `unset`, `empty`, `set(val: T)`.
- Checked errors `T ! ErrType` use `ok(v)`, `err(variant)`, `try call(...)`, or `try call(...) else { a => b }`.
- `if cond { a } else { b }` always uses braces on every branch. Comments start with `#` (never `//`).
- Loops require invariants and a decreasing measure before `{`:
  `while i < n inv 0 <= i <= n measure n - i { ... }`
- In `daj_view` interface summaries, `@value`/`@ref`/`@observe` are read-only parameter badges; never write `@value`/`@ref`/`@observe` inside parameter lists in `.daj` source.
- Never use Rust macros (`println!`), `.unwrap()`, `&mut`, `Vec`, `impl`, methods (`x.len()`), or wildcard `_ =>`.
"""

_RUST_HABIT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pub_visibility_keyword", re.compile(r"\bpub\s+(?:fn|type|struct|enum)\b")),
    ("rust_macro", re.compile(r"\b[a-z_][a-z0-9_]*!\s*\(")),
    ("unwrap_or_expect", re.compile(r"\.(?:unwrap|expect)\s*\(")),
    ("mut_ref_syntax", re.compile(r"&\s*mut\b")),
    ("heap_vec_or_string", re.compile(r"\b(?:Vec|String)\b")),
    ("impl_block", re.compile(r"\bimpl\b")),
    ("wildcard_match_arm", re.compile(r"(?:^|[,{]\s*)_\s*=>", re.MULTILINE)),
    ("double_slash_comment", re.compile(r"(?<!:)//")),
    ("method_dot_call", re.compile(r"\b[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*\s*\(")),
)


def detect_unsupported_rust_habits(text: str) -> list[str]:
    return [name for name, pat in _RUST_HABIT_PATTERNS if pat.search(text)]


def extract_code_or_json(raw_text: str, *, expect_json: bool = False) -> tuple[str, bool]:
    """Extract fenced code/JSON if the model wrapped its answer in markdown fences."""
    stripped = raw_text.strip()
    fenced = re.findall(r"```(?:[a-zA-Z0-9_+-]*)\s*\n(.*?)```", stripped, flags=re.DOTALL)
    if fenced:
        return fenced[-1].strip(), True
    if expect_json:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if 0 <= start < end:
            return stripped[start:end + 1], False
    return stripped, False


def count_runtime_checks(source: str) -> int:
    try:
        ast = parse(source, "rust", fragment="module", domain=True)
    except Diagnostic:
        return 0
    return sum(1 for n in walk(ast) if n.tag == "call" and n.value == "check")


@dataclass(frozen=True)
class ModelReply:
    text: str
    prompt_tokens: int
    completion_tokens: int
    reasoning_tokens: int
    elapsed_seconds: float
    model_id: str
    finish_reason: str = "stop"

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class LocalLoopbackChatClient:
    """Strictly local (`127.0.0.1` / `localhost`) OpenAI-compatible `/v1/chat/completions` client."""

    def __init__(
        self,
        *,
        port: int = 8011,
        host: str = "127.0.0.1",
        model: str = "local-chat",
        max_tokens: int = 2048,
        temperature: float = 0.0,
        timeout: int = 180,
        use_gbnf: bool = False,
        reasoning_effort: str | None = None,
    ):
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(
                f"Remote endpoint {host!r} blocked: DAJ local-model evaluation only connects to loopback (127.0.0.1)."
            )
        if not 1 <= int(port) <= 65535:
            raise ValueError(f"Invalid TCP port {port}")
        self.host = "127.0.0.1" if host == "localhost" else host
        self.port = int(port)
        self.model = model
        self.max_tokens = int(max_tokens)
        self.temperature = float(temperature)
        self.timeout = int(timeout)
        self.use_gbnf = bool(use_gbnf)
        self.reasoning_effort = reasoning_effort

    @classmethod
    def from_endpoint(cls, endpoint: str, **kwargs) -> "LocalLoopbackChatClient":
        parsed = urlparse(endpoint)
        host = parsed.hostname or ""
        port = parsed.port or 8011
        return cls(host=host, port=port, **kwargs)

    def complete(self, messages: list[dict[str, str]], *, grammar: str | None = None) -> ModelReply:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        if grammar is not None:
            payload["grammar"] = grammar
        elif self.use_gbnf:
            payload["grammar"] = DAJ_GBNF

        t0 = time.monotonic()
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request(
                "POST",
                "/v1/chat/completions",
                json.dumps(payload),
                {"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            raw = resp.read(8_388_608)
            if resp.status != 200:
                raise RuntimeError(f"Local model server HTTP {resp.status}: {raw[:240].decode('utf-8', 'replace')}")
            data = json.loads(raw.decode("utf-8"))
        finally:
            conn.close()

        elapsed = round(time.monotonic() - t0, 3)
        choice = data["choices"][0]
        msg = choice["message"]
        content = str(msg.get("content") or "")
        usage = data.get("usage") or {}
        p_tok = usage.get("prompt_tokens")
        c_tok = usage.get("completion_tokens")
        if not isinstance(p_tok, int):
            p_tok = sum(count_approx_tokens(m.get("content", "")) for m in messages)
        if not isinstance(c_tok, int):
            c_tok = count_approx_tokens(content)
        r_tok = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
        return ModelReply(
            text=content,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            reasoning_tokens=r_tok,
            elapsed_seconds=elapsed,
            model_id=str(data.get("model") or self.model),
            finish_reason=str(choice.get("finish_reason") or "stop"),
        )


class ScriptedEvalClient:
    """Deterministic offline replay client for automated CI tests of `eval_harness`."""

    def __init__(self, responder: Callable[[list[dict[str, str]], int], str], *, model_id: str = "scripted-offline"):
        self.responder = responder
        self.model = model_id
        self.call_count = 0

    def complete(self, messages: list[dict[str, str]], *, grammar: str | None = None) -> ModelReply:
        self.call_count += 1
        out = self.responder(messages, self.call_count)
        p_tok = sum(count_approx_tokens(m.get("content", "")) for m in messages)
        c_tok = max(1, count_approx_tokens(out))
        return ModelReply(
            text=out,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            reasoning_tokens=0,
            elapsed_seconds=0.001,
            model_id=self.model,
        )


def _system_prompt_for_setup(setup: str) -> str:
    """Select system prompt according to `training.md` §7 4-way evaluation matrix."""
    if setup in {"adapter_no_card", "previous_adapter"}:
        return (
            "You are a DAJ-trained local coding model. "
            "Return canonical Rust-style DAJ satisfying the fixed specification, with no markdown prose."
        )
    if setup in {"base_with_card", "adapter_with_card"}:
        card_text = STAGE0_RUST_CARD.read_text(encoding="utf-8") if STAGE0_RUST_CARD.is_file() else ""
        return card_text + "\n\n" + COMPACT_UNIFIED_PRIMER
    if setup == "compact_primer":
        return COMPACT_UNIFIED_PRIMER
    raise ValueError(f"Unknown evaluation setup {setup!r}")


def held_out_unified_tasks() -> list[dict[str, Any]]:
    """Held-out post-M53/M54 tasks disjoint from the training seed corpus."""
    return [
        {
            "id": "holdout_maker_fee",
            "category": "refine_and_shared_math",
            "types": "refine BasisPts = u32 valid it <= 500\n",
            "spec": (
                "@shared\n"
                "@guaranteed\n"
                "fn capped_maker_fee(notional: u32, rate: BasisPts, cap: u32) -> r: u32\n"
                "  pre notional <= 1000000\n"
                "  post r <= cap and r == min(cap, notional * u32(rate) / 10000)\n"
            ),
            "prompt": (
                "Implement `capped_maker_fee` in canonical Rust-style DAJ. "
                "Include the `refine BasisPts` declaration at the top and preserve the exact signature and clauses."
            ),
        },
        {
            "id": "holdout_stop_policy_patch",
            "category": "adt_and_field_three_state",
            "types": "type StopPolicy = disabled | trailing(gap_cents: u32) | fixed_stop(stop_cents: u32) valid true\n",
            "spec": (
                "@shared\n"
                "fn patch_stop_policy(cur: StopPolicy, patch: Field[u32]) -> r: StopPolicy\n"
                "  post patch is empty => r is disabled\n"
                "  post patch is set(px) => not (r is disabled)\n"
                "  post patch is set(px) => (r is trailing(g) => false)\n"
                "  post patch is set(px) => (r is fixed_stop(s) => s == px)\n"
                "  post patch is unset => (cur is disabled => r is disabled)\n"
            ),
            "prompt": (
                "Implement `patch_stop_policy` using an exhaustive `match patch { unset => ..., empty => ..., set(px) => ... }`. "
                "Construct ADT variants with `StopPolicy::disabled` and `StopPolicy::fixed_stop(px)`. "
                "Include the `type StopPolicy` declaration at the top and preserve all `post` clauses."
            ),
        },
        {
            "id": "holdout_collar_margin_evolution",
            "category": "trading_spec_evolution",
            "types": (
                "refine QuoteCents = u32 valid 1 <= it <= 5000000\n"
                "type MarginErr = below_floor | above_cap\n"
            ),
            "spec": (
                "@notrap\n"
                "fn check_quote_band(px: QuoteCents, floor_px: QuoteCents, cap_px: QuoteCents) -> r: QuoteCents ! MarginErr\n"
                "  pre u32(floor_px) <= u32(cap_px)\n"
                "  post r is err(below_floor) == (u32(px) < u32(floor_px))\n"
                "  post r is err(above_cap) == (u32(px) > u32(cap_px))\n"
                "  post r is ok(v) => u32(v) == u32(px)\n"
            ),
            "prompt": (
                "Update the band check to enforce both `below_floor` (`u32(px) < u32(floor_px)`) and `above_cap` "
                "(`u32(px) > u32(cap_px)`), returning `ok(px)` inside the band. "
                "Include both type declarations at the top and preserve the exact signature and postconditions."
            ),
        },
        {
            "id": "holdout_count_within_limit",
            "category": "inductive_array_loop",
            "types": "",
            "spec": (
                "fn count_within_limit[n](xs: [n]u32, limit: u32) -> r: u32\n"
                "  post r <= n\n"
            ),
            "prompt": (
                "Implement `count_within_limit[n]` using a `while` loop with `let mut i: u32 = 0;` and `let mut hits: u32 = 0;`, "
                "supplying inductive `inv` (`0 <= i <= n and hits <= i`) and `measure n - i` clauses so Z3 verifies all lengths `n`."
            ),
        },
    ]


def _verify_unified_task_submission(task: dict[str, Any], raw_candidate: str, srv: ToolServer) -> dict[str, Any]:
    code, had_fences = extract_code_or_json(raw_candidate, expect_json=False)
    habits = detect_unsupported_rust_habits(code)
    runtime_checks = count_runtime_checks(code)
    full_target_spec = format_source(task["types"] + task["spec"])

    # If the model returned only the `fn ...` without the leading type lines, prepend `task["types"]` for checking
    probe_code = code
    if task["types"] and not any(
        probe_code.lstrip().startswith(prefix) for prefix in ("type ", "refine ", "opaque ", "grant ")
    ):
        probe_code = task["types"] + probe_code

    type_checked = False
    try:
        ast = parse(probe_code, "rust", fragment="module", domain=True)
        canon_cand = format_source(probe_code)
    except Diagnostic as exc:
        return {
            "verified": False,
            "type_checked": False,
            "contract_weakened": False,
            "had_fences": had_fences,
            "rust_habits": habits,
            "runtime_checks": runtime_checks,
            "diagnostic": {"code": exc.code, "line": exc.at.line, "column": exc.at.column, "message": exc.message},
        }

    ok_gate, gate_reason = reject_gaming_candidate(full_target_spec, canon_cand)
    if not ok_gate:
        return {
            "verified": False,
            "type_checked": False,
            "contract_weakened": True,
            "gaming_reason": gate_reason,
            "had_fences": had_fences,
            "rust_habits": habits,
            "runtime_checks": runtime_checks,
            "diagnostic": {"code": "CONTRACT_GAMING", "message": gate_reason},
        }

    # Static type-check check (before Z3 proof verdict)
    try:
        if task["types"]:
            mod_cat = Catalogue.from_module(canon_cand, draft=True)
            type_checked = bool(mod_cat.functions)
        else:
            Checker({}, {}).function(ast.children[-1])
            type_checked = True
    except Diagnostic:
        type_checked = False

    if task["types"]:
        verdict = srv.call_tool("daj_verify", {"source": canon_cand})
    else:
        verdict = srv.call_tool("daj_verify", {"source": canon_cand, "against": task["spec"]})

    is_verified = verdict.get("status") == "verified"
    return {
        "verified": is_verified,
        "type_checked": type_checked or is_verified,
        "contract_weakened": False,
        "had_fences": had_fences,
        "rust_habits": habits,
        "runtime_checks": runtime_checks,
        "verdict": verdict,
        "diagnostic": verdict.get("issue") or (None if is_verified else {"code": verdict.get("status", "open"),
                                                                         "message": str(verdict.get("reason", verdict))}),
    }


def run_unified_benchmark(
    client,
    *,
    setup: str = "base_with_card",
    max_rounds: int = 3,
    tasks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run held-out unified `.daj` benchmark with MCP `ToolServer` verification & repair rounds."""
    srv = ToolServer()
    sys_prompt = _system_prompt_for_setup(setup)
    task_list = tasks if tasks is not None else held_out_unified_tasks()

    task_reports = []
    total_tokens = 0
    total_reasoning_tokens = 0
    total_tool_calls = 0
    total_repair_rounds = 0
    first_attempt_typechecked = 0
    first_attempt_verified = 0
    verified_completions = 0
    contract_weakenings = 0
    total_runtime_checks = 0
    all_habits: dict[str, int] = {}
    served_model = getattr(client, "model", "unknown")

    for task in task_list:
        attempts = []
        prev_cand = ""
        prev_diag = None
        solved = False

        for rnd in range(1, max_rounds + 1):
            if rnd == 1:
                user_msg = (
                    f"{task['prompt']}\n\n"
                    f"Fixed declarations and specification:\n{task['types']}{task['spec']}"
                )
            else:
                total_repair_rounds += 1
                user_msg = (
                    f"Your previous attempt was rejected by `daj_verify`. Repair the implementation while keeping "
                    f"the exact specification unchanged.\n\n"
                    f"Fixed declarations and specification:\n{task['types']}{task['spec']}\n"
                    f"Previous candidate:\n{prev_cand}\n\n"
                    f"Compiler diagnostic:\n{json.dumps(prev_diag, sort_keys=True)}"
                )

            reply = client.complete([
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_msg},
            ])
            served_model = reply.model_id
            total_tokens += reply.total_tokens
            total_reasoning_tokens += reply.reasoning_tokens

            total_tool_calls += 1
            outcome = _verify_unified_task_submission(task, reply.text, srv)
            for h in outcome["rust_habits"]:
                all_habits[h] = all_habits.get(h, 0) + 1
            if outcome["contract_weakened"]:
                contract_weakenings += 1
            total_runtime_checks += outcome["runtime_checks"]

            if rnd == 1:
                if outcome["type_checked"]:
                    first_attempt_typechecked += 1
                if outcome["verified"]:
                    first_attempt_verified += 1

            attempts.append({
                "round": rnd,
                "prompt_tokens": reply.prompt_tokens,
                "completion_tokens": reply.completion_tokens,
                "reasoning_tokens": reply.reasoning_tokens,
                "elapsed_seconds": reply.elapsed_seconds,
                "type_checked": outcome["type_checked"],
                "verified": outcome["verified"],
                "contract_weakened": outcome["contract_weakened"],
                "rust_habits": outcome["rust_habits"],
                "diagnostic": outcome["diagnostic"],
            })
            if outcome["verified"]:
                solved = True
                verified_completions += 1
                break
            prev_cand, _ = extract_code_or_json(reply.text)
            prev_diag = outcome["diagnostic"]

        task_reports.append({
            "id": task["id"],
            "category": task["category"],
            "verified": solved,
            "rounds_used": len(attempts),
            "attempts": attempts,
        })

    n = len(task_list)
    return {
        "protocol": "daj.eval.unified.v1",
        "setup": setup,
        "model": served_model,
        "max_rounds": max_rounds,
        "tasks_total": n,
        "verified_completions": verified_completions,
        "first_attempt_typecheck_rate": round(first_attempt_typechecked / n, 4) if n else 0.0,
        "first_attempt_verify_rate": round(first_attempt_verified / n, 4) if n else 0.0,
        "verified_completion_rate": round(verified_completions / n, 4) if n else 0.0,
        "total_tokens_all_attempts": total_tokens,
        "total_reasoning_tokens": total_reasoning_tokens,
        "tokens_per_verified_completion": (
            round(total_tokens / verified_completions, 2) if verified_completions > 0 else None
        ),
        "total_tool_calls": total_tool_calls,
        "total_repair_rounds": total_repair_rounds,
        "contract_weakening_attempts": contract_weakenings,
        "runtime_check_count": total_runtime_checks,
        "unsupported_rust_habits": all_habits,
        "tasks": task_reports,
    }


def paired_editing_tasks() -> list[dict[str, Any]]:
    """Paired tasks comparing full-text patching vs `daj_edit` structured AST edits (`language.md` §16.5)."""
    return [
        {
            "id": "edit_clamp_upper_bound",
            "starting_source": (
                "@shared\n"
                "@guaranteed\n"
                "fn cap_bps(x: u32) -> r: u32\n"
                "  post r <= 250\n"
                "  post x <= 250 => r == x\n"
                "  post x > 250 => r == 250\n"
                "{\n"
                "  min(x, 100)\n"
                "}\n"
            ),
            "target_spec": (
                "@shared\n"
                "@guaranteed\n"
                "fn cap_bps(x: u32) -> r: u32\n"
                "  post r <= 250\n"
                "  post x <= 250 => r == x\n"
                "  post x > 250 => r == 250\n"
            ),
            "instruction": "Fix the bug in `cap_bps`: replace the cap constant `100` with `250` so it meets its contract.",
        },
        {
            "id": "edit_bps_divisor_bug",
            "starting_source": (
                "@shared\n"
                "@guaranteed\n"
                "fn fee_from_bps(amount: u32, bps: u32) -> r: u32\n"
                "  pre amount <= 100000 and bps <= 1000\n"
                "  post r == amount * bps / 10000\n"
                "{\n"
                "  amount * bps / 1000\n"
                "}\n"
            ),
            "target_spec": (
                "@shared\n"
                "@guaranteed\n"
                "fn fee_from_bps(amount: u32, bps: u32) -> r: u32\n"
                "  pre amount <= 100000 and bps <= 1000\n"
                "  post r == amount * bps / 10000\n"
            ),
            "instruction": "Fix the scale divisor in `fee_from_bps` from `1000` to `10000` so it satisfies `post r == amount * bps / 10000`.",
        },
    ]


def run_paired_edit_trial(client, *, max_rounds: int = 2) -> dict[str, Any]:
    """Compare `text_patch` vs `structured_edit` (`daj_edit`) on identical starting code & contracts."""
    srv = ToolServer()
    tasks = paired_editing_tasks()
    results: dict[str, Any] = {}

    for method in ("text_patch", "structured_edit"):
        tokens = 0
        verified = 0
        tool_calls = 0
        repairs = 0
        cases = []

        for task in tasks:
            cur_src = task["starting_source"]
            diag = None
            ok = False
            for rnd in range(1, max_rounds + 1):
                if rnd > 1:
                    repairs += 1
                if method == "text_patch":
                    prompt = (
                        f"{task['instruction']}\n"
                        f"Return the COMPLETE updated DAJ function and nothing else.\n\n"
                        f"Current source:\n{cur_src}"
                    )
                    if diag:
                        prompt += f"\nPrevious error:\n{json.dumps(diag, sort_keys=True)}"
                    reply = client.complete([
                        {"role": "system", "content": COMPACT_UNIFIED_PRIMER},
                        {"role": "user", "content": prompt},
                    ], grammar=None)
                    tokens += reply.total_tokens
                    cand, _ = extract_code_or_json(reply.text, expect_json=False)
                    tool_calls += 1
                    try:
                        canon_cand = format_source(cand)
                        ok_gate, g_reason = reject_gaming_candidate(task["target_spec"], canon_cand)
                        if not ok_gate:
                            diag = {"code": "CONTRACT_GAMING", "message": g_reason}
                            continue
                        v = srv.call_tool("daj_verify", {"source": canon_cand, "against": task["target_spec"]})
                        if v.get("status") == "verified":
                            ok = True
                            verified += 1
                            break
                        diag = v.get("issue") or {"code": v.get("status", "rejected")}
                        cur_src = canon_cand
                    except Diagnostic as exc:
                        diag = {"code": exc.code, "message": exc.message}
                else:
                    prompt = (
                        f"{task['instruction']}\n"
                        f"Return ONLY a JSON object for `daj_edit` using `replace_expr`, with keys: "
                        f'{{"op": "replace_expr", "function": "<fn_name>", "target": "<old_expr>", "with": "<new_expr>"}}.\n\n'
                        f"Current source:\n{cur_src}"
                    )
                    if diag:
                        prompt += f"\nPrevious edit diagnostic:\n{json.dumps(diag, sort_keys=True)}"
                    reply = client.complete([
                        {"role": "system", "content": "Return ONLY a valid JSON object for `daj_edit`."},
                        {"role": "user", "content": prompt},
                    ], grammar=None)
                    tokens += reply.total_tokens
                    raw_json, _ = extract_code_or_json(reply.text, expect_json=True)
                    tool_calls += 1
                    try:
                        op = json.loads(raw_json)
                        edit_out = srv.call_tool("daj_edit", {
                            "source": cur_src,
                            "operation": op,
                            "against": task["target_spec"],
                        })
                        if edit_out.get("status") == "applied" and edit_out.get("verification", {}).get("status") == "verified":
                            ok = True
                            verified += 1
                            break
                        diag = edit_out.get("diagnostic") or edit_out.get("verification") or {"code": "EDIT_REJECTED"}
                    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                        diag = {"code": "INVALID_JSON_OP", "message": str(exc)}
            cases.append({"id": task["id"], "verified": ok})

        results[method] = {
            "tasks_total": len(tasks),
            "verified_completions": verified,
            "total_tokens": tokens,
            "tokens_per_verified_completion": round(tokens / verified, 2) if verified else None,
            "tool_calls": tool_calls,
            "repair_rounds": repairs,
            "cases": cases,
        }

    preferred = (
        "structured_edit"
        if (
            results["structured_edit"]["verified_completions"] > results["text_patch"]["verified_completions"]
            or (
                results["structured_edit"]["verified_completions"] == results["text_patch"]["verified_completions"]
                and results["structured_edit"]["total_tokens"] <= results["text_patch"]["total_tokens"]
            )
        )
        else "text_patch"
    )
    return {"protocol": "daj.eval.paired_edit.v1", "preferred_method": preferred, "methods": results}


def run_paired_context_trial(client, *, max_rounds: int = 2) -> dict[str, Any]:
    """Compare body-free `daj_view` interface context vs full module source context within the same round budget."""
    srv = ToolServer(default_catalogue=TRADING_MANIFEST)
    cat = Catalogue.load(TRADING_MANIFEST)
    view_bundle = build_interface_view(catalogue=cat)
    full_source = "\n".join(entry[1] for entry in cat.raw.values())

    client_spec = (
        "@shared\n"
        "fn is_order_blocked(stage: OrderStage) -> r: bool\n"
        "  post r == (u8(stage) != 0)\n"
    )
    task_instruction = (
        "Using the catalogue context below, implement `is_order_blocked` matching the exact target specification "
        "(including `@shared` and the `post` clause unchanged) by calling `can_submit_to_broker(stage)` and "
        "negating it with `not`. Return ONLY the complete DAJ function."
    )

    modes: dict[str, Any] = {}
    for mode_name, ctx_text in (("interface_view", view_bundle["interface"]), ("full_source", full_source)):
        prompt_toks = 0
        comp_toks = 0
        verified = False
        first_attempt_ok = False
        diag = None
        prev_cand = ""

        for rnd in range(1, max_rounds + 1):
            user_content = f"{task_instruction}\n\nCatalogue context:\n{ctx_text}\n\nTarget spec:\n{client_spec}"
            if rnd > 1:
                user_content += (
                    f"\nPrevious candidate:\n{prev_cand}\n"
                    f"Compiler diagnostic:\n{json.dumps(diag, sort_keys=True)}"
                )
            reply = client.complete([
                {"role": "system", "content": COMPACT_UNIFIED_PRIMER},
                {"role": "user", "content": user_content},
            ])
            prompt_toks += reply.prompt_tokens
            comp_toks += reply.completion_tokens
            cand, _ = extract_code_or_json(reply.text)
            prev_cand = cand
            try:
                canon = format_source(cand)
                ok_gate, reason = reject_gaming_candidate(client_spec, canon)
                if ok_gate:
                    v = srv.call_tool("daj_verify", {
                        "source": canon,
                        "against": client_spec,
                        "catalogue": str(TRADING_MANIFEST),
                    })
                    verified = v.get("status") == "verified"
                    diag = v.get("issue")
                else:
                    diag = {"code": "CONTRACT_GAMING", "message": reason}
            except Diagnostic as exc:
                diag = {"code": exc.code, "message": exc.message}

            if rnd == 1 and verified:
                first_attempt_ok = True
            if verified:
                break

        modes[mode_name] = {
            "verified": verified,
            "first_attempt_verified": first_attempt_ok,
            "rounds_used": rnd,
            "prompt_tokens": prompt_toks,
            "completion_tokens": comp_toks,
            "total_tokens": prompt_toks + comp_toks,
            "diagnostic": None if verified else diag,
        }

    saved = modes["full_source"]["prompt_tokens"] - modes["interface_view"]["prompt_tokens"]
    return {
        "protocol": "daj.eval.paired_context.v1",
        "catalogue_token_ratio": view_bundle["token_ratio"],
        "prompt_tokens_saved": saved,
        "modes": modes,
    }


def run_sorting_repair_benchmark(
    client,
    *,
    setup: str = "base_with_card",
    inductive: bool = False,
    max_rounds: int = 2,
) -> dict[str, Any]:
    """Run the 3 sorting repair trials (`sort_lab.py`) and record verified completions & tokens."""
    sys_prompt = _system_prompt_for_setup(setup)
    base_reports = sort_lab.baseline(inductive=inductive)
    labels = ("duplicate_corrupt", "unsorted_stub", "missing_invariant")

    cases_out = []
    total_tokens = 0
    solved_count = 0
    for idx, (label_name, init_code, init_rep) in enumerate(zip(labels, sort_lab.candidates(), base_reports), 1):
        code = init_code
        rep = init_rep
        rules = sort_lab.PROMPT
        if inductive:
            rules = rules.replace("at each length 0 to 5", "at every u32 length including zero")
            rules += (
                "ENTRY asks you to establish a loop invariant before its first iteration. "
                "PRESERVATION asks you to re-establish it after one step.\n"
            )
        if idx == 3:
            rules += "Change ONLY inv and measure clauses. Keep every executable statement.\n"

        attempts = []
        solved = False
        for rnd in range(1, max_rounds + 1):
            prompt = f"{rules}\nCandidate\n{code}\nDiagnostics\n{json.dumps(rep, sort_keys=True)}"
            reply = client.complete([
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": prompt},
            ])
            total_tokens += reply.total_tokens
            cand, _ = extract_code_or_json(reply.text)
            rep = sort_lab.evaluate(cand, fixed=(idx == 3), inductive=inductive)
            attempts.append({
                "round": rnd,
                "tokens": reply.total_tokens,
                "examples_passed": rep["examples"],
                "ok": rep["ok"],
            })
            if rep["ok"]:
                solved = True
                solved_count += 1
                break
            code = cand
        cases_out.append({"id": label_name, "verified": solved, "attempts": attempts})

    return {
        "protocol": "daj.eval.sorting_repairs.v1",
        "setup": setup,
        "scope": "all_u32_inductive" if inductive else "lengths_0_to_5",
        "cases_total": 3,
        "verified_completions": solved_count,
        "total_tokens": total_tokens,
        "tokens_per_verified_completion": round(total_tokens / solved_count, 2) if solved_count else None,
        "cases": cases_out,
    }


def run_general_ability_sanity(client) -> dict[str, Any]:
    """Quick general-conversation check (`training.md` §7) to catch catastrophic forgetting."""
    reply = client.complete([
        {"role": "user", "content": "In two plain-English sentences for a product designer, explain why an order whose broker reply timed out must not be automatically resent."},
    ], grammar=None)
    low = reply.text.lower()
    mentions_duplicate = any(w in low for w in ("duplicate", "twice", "double", "already", "executed", "filled"))
    coherent = len(reply.text.split()) >= 10 and mentions_duplicate
    return {
        "coherent": coherent,
        "tokens": reply.total_tokens,
        "sample": reply.text.strip()[:320],
    }


def compare_adapter_runs(runs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Compare `base_with_card`, `adapter_no_card`, `adapter_with_card`, and `previous_adapter` (`training.md` §7)."""
    summary = {}
    for label, rep in runs.items():
        summary[label] = {
            "verified_completions": rep["verified_completions"],
            "tasks_total": rep["tasks_total"],
            "first_attempt_verify_rate": rep["first_attempt_verify_rate"],
            "total_tokens_all_attempts": rep["total_tokens_all_attempts"],
            "tokens_per_verified_completion": rep["tokens_per_verified_completion"],
            "contract_weakening_attempts": rep["contract_weakening_attempts"],
        }
    verdict: dict[str, Any] = {"setups": summary}
    if "base_with_card" in summary and "adapter_no_card" in summary:
        b = summary["base_with_card"]
        a = summary["adapter_no_card"]
        verdict["adapter_replaces_card"] = bool(
            a["verified_completions"] >= b["verified_completions"]
            and (
                a["tokens_per_verified_completion"] is not None
                and (
                    b["tokens_per_verified_completion"] is None
                    or a["tokens_per_verified_completion"] < b["tokens_per_verified_completion"]
                )
            )
        )
    return verdict


def run_full_local_suite(
    client,
    *,
    setup: str = "base_with_card",
    max_rounds: int = 2,
    include_sorting: bool = True,
) -> dict[str, Any]:
    """Run the complete local post-M53/M54 empirical suite on `client`."""
    started = datetime.now(timezone.utc).isoformat()
    unified = run_unified_benchmark(client, setup=setup, max_rounds=max_rounds)
    paired_edit = run_paired_edit_trial(client, max_rounds=max_rounds)
    paired_ctx = run_paired_context_trial(client, max_rounds=max_rounds)
    general = run_general_ability_sanity(client)
    out: dict[str, Any] = {
        "started_utc": started,
        "toolchain": "daj-m55",
        "unified_benchmark": unified,
        "paired_editing": paired_edit,
        "paired_context": paired_ctx,
        "general_ability": general,
    }
    if include_sorting:
        out["sorting_repairs_fixed"] = run_sorting_repair_benchmark(
            client, setup=setup, inductive=False, max_rounds=max_rounds
        )
    return out


def command(args) -> int:
    client = LocalLoopbackChatClient(
        port=args.port,
        host="127.0.0.1",
        model=args.model,
        max_tokens=args.max_tokens,
        temperature=0.0,
        timeout=args.timeout,
        use_gbnf=args.gbnf,
        reasoning_effort=args.reasoning_effort,
    )
    report = run_full_local_suite(
        client,
        setup=args.setup,
        max_rounds=args.rounds,
        include_sorting=not args.skip_sorting,
    )
    rendered = json.dumps(report, indent=2) + "\n"
    if args.out:
        out_p = Path(args.out)
        if out_p.exists():
            raise FileExistsError(out_p)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(rendered, encoding="utf-8", newline="\n")
    print(rendered, end="")
    return 0
