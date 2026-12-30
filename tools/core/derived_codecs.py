"""Milestone 67: Verified derived JSON, CLI-argument, and HTTP-query codecs (`@derive`, `daj codec`).

Generates ordinary, canonical `.daj` encoders and decoders for validated scalar and
record types (`vision/language.md` §6.4, `vision/vision.md` Milestone 67):
  - `encode_json_<t>` / `decode_json_<t>` (RFC 8259 JSON objects/values, whitespace-tolerant,
    arbitrary key order, rejecting unknown keys, duplicate keys, missing keys, leading zeros,
    primitive overflow, domain validation failures, and trailing garbage).
  - `encode_cli_<t>` / `decode_cli_<t>` (`--field=value` flags in arbitrary order).
  - `encode_query_<t>` / `decode_query_<t>` (`field=value&...` HTTP query parameters in arbitrary order).

Proves two theorems in Z3 for every derived codec:
  1. **Decoder soundness**: `decode_<fmt>_<t>` returns `T ! CodecError` at full Tier-2
     verification, proving every admitted `ok(v)` satisfies all field and record `valid` rules.
  2. **Round-trip**: `prove_codec_roundtrip` proves in Z3 across the unbounded domain of `T`
     that `decode_<fmt>_<t>(encode_<fmt>_<t>(val)) == ok(val)` with zero errors.
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from typing import Any
import z3

from core_check import validate, validate_rule
from core_ir import RANGES, Domain, Function
from discovery import digest, revision
from domain_core import Checker, require, typed_domain
from domain_proof import Proof, verify as verify_domain_fn
from domain_run import Machine
from fmt import format_source
from library_io import distinct, read
from parser import parse
from property_blocks import SplitMix64
from tree import At, Diagnostic, Node
from unified_frontend import UnifiedContext, register_buf_node, sample_inhabitant


CODEC_BUF_CAP = 256
SUPPORTED_FORMATS = ("json", "cli", "query")
CODEC_ERRORS = (
    "buf_full",
    "syntax_error",
    "trailing_garbage",
    "unknown_field",
    "duplicate_field",
    "missing_field",
    "numeric_overflow",
    "domain_invalid",
)
_NO_ERR_CLAUSE = " and ".join(f"not (r is err({e}))" for e in CODEC_ERRORS)


def _underlying_prim(kind: str, types: dict[str, Domain], site: Node) -> tuple[str, bool]:
    """Return `(primitive_base, is_nominal)` for a supported scalar field/type."""
    if kind in {"u8", "u32", "i32", "bool"}:
        return kind, False
    dom = types.get(kind)
    require(
        site,
        dom is not None and dom.base in {"u8", "u32", "i32", "bool"} and not dom.errors and not dom.size,
        f"@derive currently supports bool, u8, u32, i32 and validated records/scalars over them (got {kind})",
        "UNSUPPORTED",
    )
    return dom.base, True


def _max_encoded_val_bytes(prim: str) -> int:
    return {"u8": 3, "u32": 10, "i32": 11, "bool": 5}[prim]


def _default_daj_literal(kind: str, prim: str, is_nom: bool, types: dict[str, Domain]) -> str:
    sample = sample_inhabitant(kind, types)
    if prim == "bool":
        lit = "true" if sample else "false"
    elif prim == "i32" and int(sample) < 0:
        lit = f"i32({int(sample)})"
    else:
        lit = str(int(sample))
    return f"{kind}({lit})" if is_nom else (lit if prim == "bool" else f"{prim}({lit})")


def _horner_u64(var: str, n: int) -> str:
    acc = f"u64({var}.d0 - 48)"
    for i in range(1, n):
        acc = f"({acc}) * 10 + u64({var}.d{i} - 48)"
    return acc


def _shared_codec_preamble_daj(
    *,
    need_buf: bool,
    need_err: bool,
    need_helpers: bool,
    need_bool: bool,
    need_i32: bool,
) -> str:
    chunks: list[str] = []
    if need_buf:
        chunks.append(f"buf CodecBuf[{CODEC_BUF_CAP}] of u8")
    if need_err:
        chunks.append(
            "type CodecError = BufError | syntax_error | trailing_garbage | unknown_field "
            "| duplicate_field | missing_field | numeric_overflow | domain_invalid"
        )
    if not need_helpers:
        return "\n".join(chunks) + ("\n" if chunks else "")

    dec_posts = " and ".join(f"(d.ndig == {n} => r == {_horner_u64('d', n)})" for n in range(1, 11))
    enc_posts = " and ".join(f"(r.ndig == {n} => u64(x) == {_horner_u64('r', n)})" for n in range(1, 11))
    peek_posts = " and ".join(
        f"(pos + {i} < b.used => r.b{i} == b.data[pos + {i}]) and (pos + {i} >= b.used => r.b{i} == 0)"
        for i in range(11)
    )
    peek_lets = "\n".join(
        f"  let b{i}: u8 = if pos + {i} < b.used {{ b.data[pos + {i}] }} else {{ 0 }};"
        for i in range(11)
    )
    ok_conds: list[str] = []
    ok_imps: list[str] = []
    for k in range(1, 11):
        digs = " and ".join(f"48 <= s.b{j} <= 57" for j in range(k))
        lead = " and s.b0 >= 49" if k > 1 else ""
        delim = f"(s.avail == {k} or s.b{k} < 48 or s.b{k} > 57)"
        c_k = f"(s.avail >= {k} and {delim}{lead} and {digs})"
        eqs = " and ".join(f"sp.dec.d{j} == s.b{j}" for j in range(k))
        ok_conds.append(c_k)
        ok_imps.append(f"({c_k} => (sp.next == s.pos + {k} and sp.dec.ndig == {k} and {eqs}))")
    parse_dec_posts = (
        f"  post ({' or '.join(ok_conds)}) => ({_NO_ERR_CLAUSE})\n"
        f"  post r is ok(sp) => (s.pos < sp.next and sp.next <= s.pos + s.avail and {' and '.join(ok_imps)})"
    )

    chunks.append(
        "type CodecDec10 = {ndig: u32, d0: u8, d1: u8, d2: u8, d3: u8, d4: u8, d5: u8, d6: u8, d7: u8, d8: u8, d9: u8} "
        "valid 1 <= ndig <= 10 and 48 <= d0 <= 57 and 48 <= d1 <= 57 and 48 <= d2 <= 57 and 48 <= d3 <= 57 "
        "and 48 <= d4 <= 57 and 48 <= d5 <= 57 and 48 <= d6 <= 57 and 48 <= d7 <= 57 and 48 <= d8 <= 57 "
        "and 48 <= d9 <= 57 and (ndig > 1 => d0 >= 49)\n"
        f"type CodecPeek11 = {{pos: u32, avail: u32, b0: u8, b1: u8, b2: u8, b3: u8, b4: u8, b5: u8, b6: u8, b7: u8, b8: u8, b9: u8, b10: u8}} valid pos + avail <= {CODEC_BUF_CAP}\n"
        f"type CodecDecSpan = {{dec: CodecDec10, next: u32}} valid next <= {CODEC_BUF_CAP}\n"
        f"type CodecKeyMatch = {{fid: u32, next: u32}} valid next <= {CODEC_BUF_CAP}\n"
        f"""
@guaranteed
fn codec_dec10_value(d: CodecDec10) -> r: u64
  post {dec_posts}
{{
  let mut acc: u64 = u64(d.d0 - 48);
  if d.ndig >= 2 {{ acc = acc * 10 + u64(d.d1 - 48); }}
  if d.ndig >= 3 {{ acc = acc * 10 + u64(d.d2 - 48); }}
  if d.ndig >= 4 {{ acc = acc * 10 + u64(d.d3 - 48); }}
  if d.ndig >= 5 {{ acc = acc * 10 + u64(d.d4 - 48); }}
  if d.ndig >= 6 {{ acc = acc * 10 + u64(d.d5 - 48); }}
  if d.ndig >= 7 {{ acc = acc * 10 + u64(d.d6 - 48); }}
  if d.ndig >= 8 {{ acc = acc * 10 + u64(d.d7 - 48); }}
  if d.ndig >= 9 {{ acc = acc * 10 + u64(d.d8 - 48); }}
  if d.ndig == 10 {{ acc = acc * 10 + u64(d.d9 - 48); }}
  acc
}}

@guaranteed
fn codec_encode_u32_dec10(x: u32) -> r: CodecDec10
  post {enc_posts}
{{
  let c0: u8 = u8(48 + x % 10);
  let q1: u32 = x / 10;
  let c1: u8 = u8(48 + q1 % 10);
  let q2: u32 = q1 / 10;
  let c2: u8 = u8(48 + q2 % 10);
  let q3: u32 = q2 / 10;
  let c3: u8 = u8(48 + q3 % 10);
  let q4: u32 = q3 / 10;
  let c4: u8 = u8(48 + q4 % 10);
  let q5: u32 = q4 / 10;
  let c5: u8 = u8(48 + q5 % 10);
  let q6: u32 = q5 / 10;
  let c6: u8 = u8(48 + q6 % 10);
  let q7: u32 = q6 / 10;
  let c7: u8 = u8(48 + q7 % 10);
  let q8: u32 = q7 / 10;
  let c8: u8 = u8(48 + q8 % 10);
  let q9: u32 = q8 / 10;
  let c9: u8 = u8(48 + q9);
  let z: u8 = 48;
  let mut out: CodecDec10 = {{ndig: 1, d0: c0, d1: z, d2: z, d3: z, d4: z, d5: z, d6: z, d7: z, d8: z, d9: z}};
  if q9 > 0 {{
    out = {{ndig: 10, d0: c9, d1: c8, d2: c7, d3: c6, d4: c5, d5: c4, d6: c3, d7: c2, d8: c1, d9: c0}};
  }} else {{
    if q8 > 0 {{
      out = {{ndig: 9, d0: c8, d1: c7, d2: c6, d3: c5, d4: c4, d5: c3, d6: c2, d7: c1, d8: c0, d9: z}};
    }} else {{
      if q7 > 0 {{
        out = {{ndig: 8, d0: c7, d1: c6, d2: c5, d3: c4, d4: c3, d5: c2, d6: c1, d7: c0, d8: z, d9: z}};
      }} else {{
        if q6 > 0 {{
          out = {{ndig: 7, d0: c6, d1: c5, d2: c4, d3: c3, d4: c2, d5: c1, d6: c0, d7: z, d8: z, d9: z}};
        }} else {{
          if q5 > 0 {{
            out = {{ndig: 6, d0: c5, d1: c4, d2: c3, d3: c2, d4: c1, d5: c0, d6: z, d7: z, d8: z, d9: z}};
          }} else {{
            if q4 > 0 {{
              out = {{ndig: 5, d0: c4, d1: c3, d2: c2, d3: c1, d4: c0, d5: z, d6: z, d7: z, d8: z, d9: z}};
            }} else {{
              if q3 > 0 {{
                out = {{ndig: 4, d0: c3, d1: c2, d2: c1, d3: c0, d4: z, d5: z, d6: z, d7: z, d8: z, d9: z}};
              }} else {{
                if q2 > 0 {{
                  out = {{ndig: 3, d0: c2, d1: c1, d2: c0, d3: z, d4: z, d5: z, d6: z, d7: z, d8: z, d9: z}};
                }} else {{
                  if q1 > 0 {{
                    out = {{ndig: 2, d0: c1, d1: c0, d2: z, d3: z, d4: z, d5: z, d6: z, d7: z, d8: z, d9: z}};
                  }}
                }}
              }}
            }}
          }}
        }}
      }}
    }}
  }}
  out
}}

@guaranteed
fn codec_skip_ws(b: CodecBuf, pos: u32) -> r: u32
  pre pos <= b.used
  post pos <= r <= b.used and (pos == b.used => r == pos) and ((pos < b.used and b.data[pos] != 32 and b.data[pos] != 9 and b.data[pos] != 10 and b.data[pos] != 13) => r == pos)
{{
  let mut cur: u32 = pos;
  while cur < b.used and (b.data[cur] == 32 or b.data[cur] == 9 or b.data[cur] == 10 or b.data[cur] == 13)
    inv pos <= cur <= b.used
    inv (pos < b.used and b.data[pos] != 32 and b.data[pos] != 9 and b.data[pos] != 10 and b.data[pos] != 13) => cur == pos
    measure b.used - cur
  {{
    cur = cur + 1;
  }}
  cur
}}

@guaranteed
fn codec_skip_spaces(b: CodecBuf, pos: u32) -> r: u32
  pre pos <= b.used
  post pos <= r <= b.used and (pos == b.used => r == pos) and ((pos < b.used and b.data[pos] != 32) => r == pos)
{{
  let mut cur: u32 = pos;
  while cur < b.used and b.data[cur] == 32
    inv pos <= cur <= b.used
    inv (pos < b.used and b.data[pos] != 32) => cur == pos
    measure b.used - cur
  {{
    cur = cur + 1;
  }}
  cur
}}

@guaranteed
fn codec_peek11(b: CodecBuf, pos: u32) -> r: CodecPeek11
  pre pos <= b.used
  post r.pos == pos and r.avail == b.used - pos and {peek_posts}
{{
{peek_lets}
  {{pos: pos, avail: b.used - pos, b0: b0, b1: b1, b2: b2, b3: b3, b4: b4, b5: b5, b6: b6, b7: b7, b8: b8, b9: b9, b10: b10}}
}}

fn codec_parse_dec10(s: CodecPeek11) -> r: CodecDecSpan ! CodecError
{parse_dec_posts}
{{
  if s.avail == 0 or s.b0 < 48 or s.b0 > 57 {{ return err(syntax_error); }}
  if s.b0 == 48 and s.avail >= 2 and 48 <= s.b1 <= 57 {{ return err(syntax_error); }}
  let z: u8 = 48;
  let mut ndig: u32 = 1;
  let mut d1: u8 = z;
  let mut d2: u8 = z;
  let mut d3: u8 = z;
  let mut d4: u8 = z;
  let mut d5: u8 = z;
  let mut d6: u8 = z;
  let mut d7: u8 = z;
  let mut d8: u8 = z;
  let mut d9: u8 = z;
  if s.avail >= 2 and 48 <= s.b1 <= 57 {{
    ndig = 2;
    d1 = s.b1;
    if s.avail >= 3 and 48 <= s.b2 <= 57 {{
      ndig = 3;
      d2 = s.b2;
      if s.avail >= 4 and 48 <= s.b3 <= 57 {{
        ndig = 4;
        d3 = s.b3;
        if s.avail >= 5 and 48 <= s.b4 <= 57 {{
          ndig = 5;
          d4 = s.b4;
          if s.avail >= 6 and 48 <= s.b5 <= 57 {{
            ndig = 6;
            d5 = s.b5;
            if s.avail >= 7 and 48 <= s.b6 <= 57 {{
              ndig = 7;
              d6 = s.b6;
              if s.avail >= 8 and 48 <= s.b7 <= 57 {{
                ndig = 8;
                d7 = s.b7;
                if s.avail >= 9 and 48 <= s.b8 <= 57 {{
                  ndig = 9;
                  d8 = s.b8;
                  if s.avail >= 10 and 48 <= s.b9 <= 57 {{
                    ndig = 10;
                    d9 = s.b9;
                    if s.avail >= 11 and 48 <= s.b10 <= 57 {{
                      return err(numeric_overflow);
                    }}
                  }}
                }}
              }}
            }}
          }}
        }}
      }}
    }}
  }}
  ok({{dec: {{ndig: ndig, d0: s.b0, d1: d1, d2: d2, d3: d3, d4: d4, d5: d5, d6: d6, d7: d7, d8: d8, d9: d9}}, next: s.pos + ndig}})
}}"""
    )

    if need_bool:
        b_delim4 = "(s.avail == 4 or s.b4 == 44 or s.b4 == 125 or s.b4 == 32 or s.b4 == 38 or s.b4 == 9 or s.b4 == 10 or s.b4 == 13)"
        b_delim5 = "(s.avail == 5 or s.b5 == 44 or s.b5 == 125 or s.b5 == 32 or s.b5 == 38 or s.b5 == 9 or s.b5 == 10 or s.b5 == 13)"
        c_true = f"(s.avail >= 4 and s.b0 == 116 and s.b1 == 114 and s.b2 == 117 and s.b3 == 101 and {b_delim4})"
        c_false = f"(s.avail >= 5 and s.b0 == 102 and s.b1 == 97 and s.b2 == 108 and s.b3 == 115 and s.b4 == 101 and {b_delim5})"
        chunks.append(
            f"type CodecBoolTok = {{nb: u32, b0: u8, b1: u8, b2: u8, b3: u8, b4: u8}} valid (nb == 4 and b0 == 116 and b1 == 114 and b2 == 117 and b3 == 101) or (nb == 5 and b0 == 102 and b1 == 97 and b2 == 108 and b3 == 115 and b4 == 101)\n"
            f"type CodecBoolSpan = {{val: bool, next: u32}} valid next <= {CODEC_BUF_CAP}\n"
            f"""
@guaranteed
fn codec_encode_bool_tok(v: bool) -> r: CodecBoolTok
  post (v => (r.nb == 4 and r.b0 == 116 and r.b1 == 114 and r.b2 == 117 and r.b3 == 101)) and ((not v) => (r.nb == 5 and r.b0 == 102 and r.b1 == 97 and r.b2 == 108 and r.b3 == 115 and r.b4 == 101))
{{
  if v {{
    {{nb: 4, b0: 116, b1: 114, b2: 117, b3: 101, b4: 48}}
  }} else {{
    {{nb: 5, b0: 102, b1: 97, b2: 108, b3: 115, b4: 101}}
  }}
}}

fn codec_parse_bool_tok(s: CodecPeek11) -> r: CodecBoolSpan ! CodecError
  post ({c_true} or {c_false}) => ({_NO_ERR_CLAUSE})
  post r is ok(bs) => (s.pos < bs.next and bs.next <= s.pos + s.avail and ({c_true} => (bs.val and bs.next == s.pos + 4)) and ({c_false} => (not bs.val and bs.next == s.pos + 5)))
{{
  if {c_true} {{
    return ok({{val: true, next: s.pos + 4}});
  }}
  if {c_false} {{
    return ok({{val: false, next: s.pos + 5}});
  }}
  err(syntax_error)
}}"""
        )

    if need_i32:
        chunks.append(
            f"type CodecI32Span = {{val: i32, next: u32}} valid next <= {CODEC_BUF_CAP}\n"
        )

    return "\n".join(chunks) + "\n"


def _emit_segment_fn_daj(
    fn_name: str,
    prim: str,
    prefix: str,
    suffix: str,
    *,
    is_first: bool,
    max_prev: int,
) -> str:
    pbs = list(prefix.encode("ascii"))
    sbs = list(suffix.encode("ascii"))
    plen, slen = len(pbs), len(sbs)
    base_p = "0" if is_first else "b.used"
    pre_s = "" if is_first else f"  pre b.used <= {max_prev}\n"
    frame_p = "" if is_first else "(all i < b.used: r.data[i] == b.data[i]) and "
    init_arr = f"zeros({CODEC_BUF_CAP})" if is_first else "b.data"

    p_eqs = [f"r.data[{base_p} + {i}] == {v}" for i, v in enumerate(pbs)]
    p_writes = [f"  arr[p + {i}] = {v};" for i, v in enumerate(pbs)]
    d_off = f"{plen}" if is_first else f"b.used + {plen}"

    if prim in {"u8", "u32"}:
        val_param = "d: CodecDec10"
        len_term = "d.ndig"
        v_eqs = [f"r.data[{d_off}] == d.d0"] + [
            f"(d.ndig >= {j + 1} => r.data[{d_off} + {j}] == d.d{j})" for j in range(1, 10)
        ]
        v_writes = [f"  arr[p + {plen}] = d.d0;"] + [
            f"  if d.ndig >= {j + 1} {{ arr[p + {plen + j}] = d.d{j}; }}" for j in range(1, 10)
        ]
        s_eqs = [f"r.data[{d_off} + d.ndig + {i}] == {v}" for i, v in enumerate(sbs)]
        s_writes = [f"  arr[p + {plen} + d.ndig + {i}] = {v};" for i, v in enumerate(sbs)]
    elif prim == "bool":
        val_param = "bt: CodecBoolTok"
        len_term = "bt.nb"
        v_eqs = [
            f"r.data[{d_off}] == bt.b0",
            f"r.data[{d_off} + 1] == bt.b1",
            f"r.data[{d_off} + 2] == bt.b2",
            f"r.data[{d_off} + 3] == bt.b3",
            f"(bt.nb == 5 => r.data[{d_off} + 4] == bt.b4)",
        ]
        v_writes = [
            f"  arr[p + {plen}] = bt.b0;",
            f"  arr[p + {plen + 1}] = bt.b1;",
            f"  arr[p + {plen + 2}] = bt.b2;",
            f"  arr[p + {plen + 3}] = bt.b3;",
            f"  if bt.nb == 5 {{ arr[p + {plen + 4}] = bt.b4; }}",
        ]
        s_eqs = [f"r.data[{d_off} + bt.nb + {i}] == {v}" for i, v in enumerate(sbs)]
        s_writes = [f"  arr[p + {plen} + bt.nb + {i}] = {v};" for i, v in enumerate(sbs)]
    else:
        assert prim == "i32"
        val_param = "neg: bool, d: CodecDec10"
        len_term = "(if neg { 1 + d.ndig } else { d.ndig })"
        pos_eqs = (
            [f"r.data[{d_off}] == d.d0"]
            + [f"(d.ndig >= {j + 1} => r.data[{d_off} + {j}] == d.d{j})" for j in range(1, 10)]
            + [f"r.data[{d_off} + d.ndig + {i}] == {v}" for i, v in enumerate(sbs)]
        )
        neg_eqs = (
            [f"r.data[{d_off}] == 45", f"r.data[{d_off} + 1] == d.d0"]
            + [f"(d.ndig >= {j + 1} => r.data[{d_off} + {1 + j}] == d.d{j})" for j in range(1, 10)]
            + [f"r.data[{d_off} + 1 + d.ndig + {i}] == {v}" for i, v in enumerate(sbs)]
        )
        v_eqs = [
            f"((not neg) => (r.used == {base_p} + {plen + slen} + d.ndig and {' and '.join(pos_eqs)}))",
            f"(neg => (r.used == {base_p} + {plen + slen + 1} + d.ndig and {' and '.join(neg_eqs)}))",
        ]
        s_eqs = []
        pos_w = (
            [f"    arr[p + {plen}] = d.d0;"]
            + [f"    if d.ndig >= {j + 1} {{ arr[p + {plen + j}] = d.d{j}; }}" for j in range(1, 10)]
            + [f"    arr[p + {plen} + d.ndig + {i}] = {v};" for i, v in enumerate(sbs)]
            + [f"    end_used = p + {plen + slen} + d.ndig;"]
        )
        neg_w = (
            [f"    arr[p + {plen}] = 45;", f"    arr[p + {plen + 1}] = d.d0;"]
            + [f"    if d.ndig >= {j + 1} {{ arr[p + {plen + 1 + j}] = d.d{j}; }}" for j in range(1, 10)]
            + [f"    arr[p + {plen + 1} + d.ndig + {i}] = {v};" for i, v in enumerate(sbs)]
            + [f"    end_used = p + {plen + slen + 1} + d.ndig;"]
        )
        params_s = val_param if is_first else f"b: CodecBuf, {val_param}"
        all_post = " and ".join([*p_eqs, *v_eqs])
        body_lines = "\n".join([
            *p_writes,
            "  let mut end_used: u32 = 0;",
            "  if neg {",
            *neg_w,
            "  } else {",
            *pos_w,
            "  }",
        ])
        return (
            f"@guaranteed\n"
            f"fn {fn_name}({params_s}) -> r: CodecBuf\n"
            f"{pre_s}  post {frame_p}{all_post}\n"
            f"{{\n"
            f"  let mut arr: [{CODEC_BUF_CAP}]u8 = {init_arr};\n"
            f"  let p: u32 = {base_p};\n"
            f"{body_lines}\n"
            f"  {{used: end_used, data: arr}}\n"
            f"}}\n"
        )

    params_s = val_param if is_first else f"b: CodecBuf, {val_param}"
    all_eqs = " and ".join([f"r.used == {base_p} + {plen + slen} + {len_term}", *p_eqs, *v_eqs, *s_eqs])
    all_writes = "\n".join([*p_writes, *v_writes, *s_writes])
    return (
        f"@guaranteed\n"
        f"fn {fn_name}({params_s}) -> r: CodecBuf\n"
        f"{pre_s}  post {frame_p}{all_eqs}\n"
        f"{{\n"
        f"  let mut arr: [{CODEC_BUF_CAP}]u8 = {init_arr};\n"
        f"  let p: u32 = {base_p};\n"
        f"{all_writes}\n"
        f"  {{used: p + {plen + slen} + {len_term}, data: arr}}\n"
        f"}}\n"
    )


def _encode_arg_expr(val_expr: str, f_kind: str, prim: str, is_nom: bool) -> str:
    raw = f"{prim}({val_expr})" if is_nom else val_expr
    if prim == "u8":
        return f"codec_encode_u32_dec10(u32({raw}))"
    if prim == "u32":
        return f"codec_encode_u32_dec10({raw})"
    if prim == "bool":
        return f"codec_encode_bool_tok({raw})"
    assert prim == "i32"
    mag_e = f"(if ({raw}) >= 0 {{ u32({raw}) }} else {{ if ({raw}) == -2147483648 {{ 2147483648 }} else {{ u32(-({raw})) }} }})"
    return f"({raw}) < 0, codec_encode_u32_dec10({mag_e})"


def _parse_value_stmts(
    tag_id: str,
    pos_var: str,
    f_kind: str,
    prim: str,
    is_nom: bool,
    *,
    shared_pk: str | None = None,
    shared_u64: tuple[str, str] | None = None,
) -> tuple[str, str, str]:
    """Return `(stmts, parsed_val_var, next_pos_var)` parsing a field/scalar of `(f_kind, prim)` at `pos_var`."""
    out_v = f"fv_{tag_id}"
    next_p = f"np_{tag_id}"
    if prim in {"u8", "u32"}:
        lim = 255 if prim == "u8" else 4294967295
        if shared_u64 is not None:
            n64_name, ds_next = shared_u64
            raw_e = f"{prim}({n64_name})"
            wrap_s = (
                f"  let {out_v}: {f_kind} = try valid[{f_kind}]({raw_e}) else {{ invalid => domain_invalid, }};"
                if is_nom
                else f"  let {out_v}: {f_kind} = {raw_e};"
            )
            stmts = "\n".join([
                f"  if {n64_name} > {lim} {{ return err(numeric_overflow); }}",
                wrap_s,
                f"  let {next_p}: u32 = {ds_next};",
            ])
            return stmts, out_v, next_p
        pk_line = [] if shared_pk else [f"  let pk_{tag_id}: CodecPeek11 = codec_peek11(raw, {pos_var});"]
        pk_ref = shared_pk or f"pk_{tag_id}"
        raw_e = f"{prim}(n64_{tag_id})"
        wrap_s = (
            f"  let {out_v}: {f_kind} = try valid[{f_kind}]({raw_e}) else {{ invalid => domain_invalid, }};"
            if is_nom
            else f"  let {out_v}: {f_kind} = {raw_e};"
        )
        stmts = "\n".join([
            *pk_line,
            f"  let ds_{tag_id}: CodecDecSpan = try codec_parse_dec10({pk_ref});",
            f"  let n64_{tag_id}: u64 = codec_dec10_value(ds_{tag_id}.dec);",
            f"  if n64_{tag_id} > {lim} {{ return err(numeric_overflow); }}",
            wrap_s,
            f"  let {next_p}: u32 = ds_{tag_id}.next;",
        ])
        return stmts, out_v, next_p
    if prim == "bool":
        pk_line = [] if shared_pk else [f"  let pk_{tag_id}: CodecPeek11 = codec_peek11(raw, {pos_var});"]
        pk_ref = shared_pk or f"pk_{tag_id}"
        wrap_s = (
            f"  let {out_v}: {f_kind} = try valid[{f_kind}](bs_{tag_id}.val) else {{ invalid => domain_invalid, }};"
            if is_nom
            else f"  let {out_v}: {f_kind} = bs_{tag_id}.val;"
        )
        stmts = "\n".join([
            *pk_line,
            f"  let bs_{tag_id}: CodecBoolSpan = try codec_parse_bool_tok({pk_ref});",
            wrap_s,
            f"  let {next_p}: u32 = bs_{tag_id}.next;",
        ])
        return stmts, out_v, next_p
    assert prim == "i32"
    pkp_line = [] if shared_pk else [f"    let pkp_{tag_id}: CodecPeek11 = codec_peek11(raw, {pos_var});"]
    pkp_ref = shared_pk or f"pkp_{tag_id}"
    wrap_s = (
        f"  let {out_v}: {f_kind} = try valid[{f_kind}](ri_{tag_id}) else {{ invalid => domain_invalid, }};"
        if is_nom
        else f"  let {out_v}: {f_kind} = ri_{tag_id};"
    )
    stmts = "\n".join([
        f"  if {pos_var} >= raw.used {{ return err(syntax_error); }}",
        f"  let mut ri_{tag_id}: i32 = 0;",
        f"  let mut {next_p}: u32 = {pos_var};",
        f"  if raw.data[{pos_var}] == 45 {{",
        f"    let pkn_{tag_id}: CodecPeek11 = codec_peek11(raw, {pos_var} + 1);",
        f"    if pkn_{tag_id}.avail == 0 or pkn_{tag_id}.b0 == 48 {{ return err(syntax_error); }}",
        f"    let dsn_{tag_id}: CodecDecSpan = try codec_parse_dec10(pkn_{tag_id});",
        f"    let mn_{tag_id}: u64 = codec_dec10_value(dsn_{tag_id}.dec);",
        f"    if mn_{tag_id} > 2147483648 {{ return err(numeric_overflow); }}",
        f"    ri_{tag_id} = if mn_{tag_id} == 2147483648 {{ -2147483648 }} else {{ -i32(mn_{tag_id}) }};",
        f"    {next_p} = dsn_{tag_id}.next;",
        f"  }} else {{",
        *pkp_line,
        f"    let dsp_{tag_id}: CodecDecSpan = try codec_parse_dec10({pkp_ref});",
        f"    let mp_{tag_id}: u64 = codec_dec10_value(dsp_{tag_id}.dec);",
        f"    if mp_{tag_id} > 2147483647 {{ return err(numeric_overflow); }}",
        f"    ri_{tag_id} = i32(mp_{tag_id});",
        f"    {next_p} = dsp_{tag_id}.next;",
        f"  }}",
        wrap_s,
    ])
    return stmts, out_v, next_p


def _key_match_fn_daj(t_low: str, fmt: str, field_names: list[str]) -> str:
    fn_name = f"codec_match_{fmt}_key_{t_low}"
    k_conds: list[str] = []
    k_imps: list[str] = []
    checks: list[str] = []

    if fmt == "json":
        for fid, fname in enumerate(field_names):
            bs = [34, *fname.encode("ascii"), 34]
            n = len(bs)
            cp = f"(pos + {n} <= b.used and " + " and ".join(f"b.data[pos + {i}] == {v}" for i, v in enumerate(bs)) + ")"
            k_conds.append(cp)
            k_imps.append(f"({cp} => (km.fid == {fid} and km.next == pos + {n}))")
            ibs = list(fname.encode("ascii"))
            bc = " and ".join(f"b.data[pos + {1 + i}] == {v}" for i, v in enumerate(ibs))
            checks.append(f"  if klen == {len(ibs)} and {bc} {{ return ok({{fid: {fid}, next: cur + 1}}); }}")
        return (
            f"fn {fn_name}(b: CodecBuf, pos: u32) -> r: CodecKeyMatch ! CodecError\n"
            f"  pre pos <= b.used\n"
            f"  post ({' or '.join(k_conds)}) => ({_NO_ERR_CLAUSE})\n"
            f"  post r is ok(km) => (pos < km.next and km.next <= b.used and km.fid < {len(field_names)} and {' and '.join(k_imps)})\n"
            f"{{\n"
            f"  if pos >= b.used or b.data[pos] != 34 {{ return err(syntax_error); }}\n"
            f"  let mut cur: u32 = pos + 1;\n"
            f"  while cur < b.used and b.data[cur] >= 32 and b.data[cur] != 34 and b.data[cur] != 92\n"
            f"    inv pos + 1 <= cur <= b.used\n"
            f"    inv all k in pos + 1..cur: b.data[k] >= 32 and b.data[k] != 34 and b.data[k] != 92\n"
            f"    measure b.used - cur\n"
            f"  {{\n"
            f"    cur = cur + 1;\n"
            f"  }}\n"
            f"  if cur >= b.used or b.data[cur] < 32 {{ return err(syntax_error); }}\n"
            f"  if b.data[cur] == 92 {{\n"
            f"    let mut ecur: u32 = cur;\n"
            f"    let mut ebad: bool = false;\n"
            f"    while ecur < b.used and b.data[ecur] != 34 and not ebad\n"
            f"      inv cur <= ecur <= b.used\n"
            f"      measure b.used - ecur\n"
            f"    {{\n"
            f"      if b.data[ecur] < 32 {{\n"
            f"        ebad = true;\n"
            f"        ecur = b.used;\n"
            f"      }} else {{\n"
            f"        if b.data[ecur] == 92 {{\n"
            f"          if ecur + 1 >= b.used or b.data[ecur + 1] < 32 {{\n"
            f"            ebad = true;\n"
            f"            ecur = b.used;\n"
            f"          }} else {{\n"
            f"            ecur = ecur + 2;\n"
            f"          }}\n"
            f"        }} else {{\n"
            f"          ecur = ecur + 1;\n"
            f"        }}\n"
            f"      }}\n"
            f"    }}\n"
            f"    if ebad or ecur >= b.used {{ return err(syntax_error); }}\n"
            f"    return err(unknown_field);\n"
            f"  }}\n"
            f"  let klen: u32 = cur - (pos + 1);\n"
            + "\n".join(checks) + "\n"
            f"  err(unknown_field)\n"
            f"}}\n"
        )

    if fmt == "cli":
        for fid, fname in enumerate(field_names):
            bs = [45, 45, *fname.encode("ascii"), 61]
            n = len(bs)
            cp = f"(pos + {n} <= b.used and " + " and ".join(f"b.data[pos + {i}] == {v}" for i, v in enumerate(bs)) + ")"
            k_conds.append(cp)
            k_imps.append(f"({cp} => (km.fid == {fid} and km.next == pos + {n}))")
            ibs = list(fname.encode("ascii"))
            bc = " and ".join(f"b.data[pos + {2 + i}] == {v}" for i, v in enumerate(ibs))
            checks.append(f"  if klen == {len(ibs)} and {bc} {{ return ok({{fid: {fid}, next: cur + 1}}); }}")
        return (
            f"fn {fn_name}(b: CodecBuf, pos: u32) -> r: CodecKeyMatch ! CodecError\n"
            f"  pre pos <= b.used\n"
            f"  post ({' or '.join(k_conds)}) => ({_NO_ERR_CLAUSE})\n"
            f"  post r is ok(km) => (pos < km.next and km.next <= b.used and km.fid < {len(field_names)} and {' and '.join(k_imps)})\n"
            f"{{\n"
            f"  if pos + 2 >= b.used or b.data[pos] != 45 or b.data[pos + 1] != 45 {{ return err(syntax_error); }}\n"
            f"  let mut cur: u32 = pos + 2;\n"
            f"  while cur < b.used and b.data[cur] >= 33 and b.data[cur] != 61\n"
            f"    inv pos + 2 <= cur <= b.used\n"
            f"    inv all k in pos + 2..cur: b.data[k] >= 33 and b.data[k] != 61\n"
            f"    measure b.used - cur\n"
            f"  {{\n"
            f"    cur = cur + 1;\n"
            f"  }}\n"
            f"  if cur >= b.used or b.data[cur] != 61 or cur == pos + 2 {{ return err(syntax_error); }}\n"
            f"  let klen: u32 = cur - (pos + 2);\n"
            + "\n".join(checks) + "\n"
            f"  err(unknown_field)\n"
            f"}}\n"
        )

    assert fmt == "query"
    for fid, fname in enumerate(field_names):
        bs = [*fname.encode("ascii"), 61]
        n = len(bs)
        cp = f"(pos + {n} <= b.used and " + " and ".join(f"b.data[pos + {i}] == {v}" for i, v in enumerate(bs)) + ")"
        k_conds.append(cp)
        k_imps.append(f"({cp} => (km.fid == {fid} and km.next == pos + {n}))")
        ibs = list(fname.encode("ascii"))
        bc = " and ".join(f"b.data[pos + {i}] == {v}" for i, v in enumerate(ibs))
        checks.append(f"  if klen == {len(ibs)} and {bc} {{ return ok({{fid: {fid}, next: cur + 1}}); }}")
    return (
        f"fn {fn_name}(b: CodecBuf, pos: u32) -> r: CodecKeyMatch ! CodecError\n"
        f"  pre pos <= b.used\n"
        f"  post ({' or '.join(k_conds)}) => ({_NO_ERR_CLAUSE})\n"
        f"  post r is ok(km) => (pos < km.next and km.next <= b.used and km.fid < {len(field_names)} and {' and '.join(k_imps)})\n"
        f"{{\n"
        f"  if pos >= b.used {{ return err(syntax_error); }}\n"
        f"  let mut cur: u32 = pos;\n"
        f"  while cur < b.used and b.data[cur] >= 33 and b.data[cur] != 61 and b.data[cur] != 38\n"
        f"    inv pos <= cur <= b.used\n"
        f"    inv all k in pos..cur: b.data[k] >= 33 and b.data[k] != 61 and b.data[k] != 38\n"
        f"    measure b.used - cur\n"
        f"  {{\n"
        f"    cur = cur + 1;\n"
        f"  }}\n"
        f"  if cur >= b.used or b.data[cur] != 61 or cur == pos {{ return err(syntax_error); }}\n"
        f"  let klen: u32 = cur - pos;\n"
        + "\n".join(checks) + "\n"
        f"  err(unknown_field)\n"
        f"}}\n"
    )


def _derive_scalar_format_daj(
    type_name: str,
    t_low: str,
    prim: str,
    is_nom: bool,
    fmt: str,
) -> list[str]:
    out: list[str] = []
    seg_fn = f"codec_seg_{fmt}_{t_low}"
    prefix = "--value=" if fmt == "cli" else ("value=" if fmt == "query" else "")
    max_total = len(prefix) + _max_encoded_val_bytes(prim)
    require(
        Node("derive_decl", At(1, 1), type_name),
        max_total <= CODEC_BUF_CAP,
        f"derived {fmt} encoding for {type_name} may exceed CodecBuf[{CODEC_BUF_CAP}]",
        "LIMIT",
    )
    out.append(_emit_segment_fn_daj(seg_fn, prim, prefix, "", is_first=True, max_prev=0))
    arg_e = _encode_arg_expr("val", type_name, prim, is_nom)
    out.append(
        f"@guaranteed\n"
        f"fn encode_{fmt}_{t_low}(val: {type_name}) -> r: CodecBuf\n"
        f"  post r.used <= {max_total}\n"
        f"{{\n"
        f"  {seg_fn}({arg_e})\n"
        f"}}\n"
    )

    if fmt == "json":
        p_stmts, fv_var, np_var = _parse_value_stmts(f"{fmt}_{t_low}", "p0", type_name, prim, is_nom)
        out.append(
            f"fn decode_json_{t_low}(raw: CodecBuf) -> r: {type_name} ! CodecError\n"
            f"  post true\n"
            f"{{\n"
            f"  let p0: u32 = codec_skip_ws(raw, 0);\n"
            f"{p_stmts}\n"
            f"  let pend: u32 = codec_skip_ws(raw, {np_var});\n"
            f"  if pend != raw.used {{ return err(trailing_garbage); }}\n"
            f"  ok({fv_var})\n"
            f"}}\n"
        )
    elif fmt == "cli":
        out.append(_key_match_fn_daj(f"{t_low}_s", "cli", ["value"]))
        p_stmts, fv_var, np_var = _parse_value_stmts(f"{fmt}_{t_low}", "km.next", type_name, prim, is_nom)
        out.append(
            f"fn decode_cli_{t_low}(raw: CodecBuf) -> r: {type_name} ! CodecError\n"
            f"  post true\n"
            f"{{\n"
            f"  let p0: u32 = codec_skip_spaces(raw, 0);\n"
            f"  if p0 >= raw.used {{ return err(missing_field); }}\n"
            f"  let km: CodecKeyMatch = try codec_match_cli_key_{t_low}_s(raw, p0);\n"
            f"{p_stmts}\n"
            f"  let pend: u32 = codec_skip_spaces(raw, {np_var});\n"
            f"  if pend != raw.used {{\n"
            f"    if pend + 1 < raw.used and raw.data[pend] == 45 and raw.data[pend + 1] == 45 {{\n"
            f"      let km2: CodecKeyMatch = try codec_match_cli_key_{t_low}_s(raw, pend);\n"
            f"      if km2.fid == 0 {{ return err(duplicate_field); }}\n"
            f"    }}\n"
            f"    return err(trailing_garbage);\n"
            f"  }}\n"
            f"  ok({fv_var})\n"
            f"}}\n"
        )
    else:
        assert fmt == "query"
        out.append(_key_match_fn_daj(f"{t_low}_s", "query", ["value"]))
        p_stmts, fv_var, np_var = _parse_value_stmts(f"{fmt}_{t_low}", "km.next", type_name, prim, is_nom)
        out.append(
            f"fn decode_query_{t_low}(raw: CodecBuf) -> r: {type_name} ! CodecError\n"
            f"  post true\n"
            f"{{\n"
            f"  if raw.used == 0 {{ return err(missing_field); }}\n"
            f"  let km: CodecKeyMatch = try codec_match_query_key_{t_low}_s(raw, 0);\n"
            f"{p_stmts}\n"
            f"  if {np_var} != raw.used {{\n"
            f"    if raw.data[{np_var}] == 38 {{\n"
            f"      let km2: CodecKeyMatch = try codec_match_query_key_{t_low}_s(raw, {np_var} + 1);\n"
            f"      if km2.fid == 0 {{ return err(duplicate_field); }}\n"
            f"    }}\n"
            f"    return err(trailing_garbage);\n"
            f"  }}\n"
            f"  ok({fv_var})\n"
            f"}}\n"
        )
    return out


def _derive_record_format_daj(
    type_name: str,
    t_low: str,
    fields: list[tuple[str, str, str, bool]],
    fmt: str,
    types: dict[str, Domain],
    *,
    emit_step_type: bool,
) -> list[str]:
    """Generate canonical `.daj` declarations for record `type_name` in `fmt`."""
    out: list[str] = []
    step_type = f"CodecStep{type_name}"
    k_count = len(fields)
    if emit_step_type:
        seen_decls = ", ".join(f"seen{i}: bool" for i in range(k_count))
        val_decls = ", ".join(f"v{i}: {fk}" for i, (_, fk, _, _) in enumerate(fields))
        out.append(f"type {step_type} = {{pos: u32, {seen_decls}, {val_decls}}} valid pos <= {CODEC_BUF_CAP}")

    # 1. Segment writers + `@guaranteed fn encode_<fmt>_<t>(val: T) -> r: CodecBuf`
    running_max = 0
    enc_calls: list[str] = []
    for idx, (fname, fkind, prim, is_nom) in enumerate(fields):
        is_first = idx == 0
        is_last = idx == k_count - 1
        if fmt == "json":
            prefix = ('{"' if is_first else '"') + fname + '":'
            suffix = "}" if is_last else ","
        elif fmt == "cli":
            prefix = f"--{fname}="
            suffix = "" if is_last else " "
        else:
            prefix = f"{fname}="
            suffix = "" if is_last else "&"
        seg_name = f"codec_seg_{fmt}_{t_low}_{idx}"
        seg_max = len(prefix) + _max_encoded_val_bytes(prim) + len(suffix)
        require(
            Node("derive_decl", At(1, 1), type_name),
            running_max + seg_max <= CODEC_BUF_CAP,
            f"derived {fmt} encoding for {type_name} exceeds CodecBuf[{CODEC_BUF_CAP}]",
            "LIMIT",
        )
        out.append(_emit_segment_fn_daj(seg_name, prim, prefix, suffix, is_first=is_first, max_prev=running_max))
        arg_e = _encode_arg_expr(f"val.{fname}", fkind, prim, is_nom)
        if is_first and is_last:
            enc_calls.append(f"  {seg_name}({arg_e})")
        elif is_first:
            enc_calls.append(f"  let b0: CodecBuf = {seg_name}({arg_e});")
        elif is_last:
            enc_calls.append(f"  {seg_name}(b{idx - 1}, {arg_e})")
        else:
            enc_calls.append(f"  let b{idx}: CodecBuf = {seg_name}(b{idx - 1}, {arg_e});")
        running_max += seg_max

    out.append(
        f"@guaranteed\n"
        f"fn encode_{fmt}_{t_low}(val: {type_name}) -> r: CodecBuf\n"
        f"  post r.used <= {running_max}\n"
        f"{{\n"
        + "\n".join(enc_calls) + "\n"
        f"}}\n"
    )

    # 2. Key matcher + `fn decode_<fmt>_<t>(raw: CodecBuf) -> r: T ! CodecError`
    field_names = [fn for fn, _, _, _ in fields]
    out.append(_key_match_fn_daj(t_low, fmt, field_names))
    match_fn = f"codec_match_{fmt}_key_{t_low}"

    unsigned_fids = [i for i, (_, _, pr, _) in enumerate(fields) if pr in {"u8", "u32"}]
    non_unsigned_fids = [i for i in range(k_count) if i not in unsigned_fids]
    all_unsigned = len(unsigned_fids) == k_count

    def build_member_step(step_idx: int) -> str:
        km_v = f"km_{step_idx}"
        pval_v = f"pval_{step_idx}"
        pk_shared = f"pk_step_{step_idx}"
        lines = [f"  let {km_v}: CodecKeyMatch = try {match_fn}(raw, st.pos);"]
        if fmt == "json":
            pcol_v = f"pcol_{step_idx}"
            lines.extend([
                f"  let {pcol_v}: u32 = codec_skip_ws(raw, {km_v}.next);",
                f"  if {pcol_v} >= raw.used or raw.data[{pcol_v}] != 58 {{ return err(syntax_error); }}",
                f"  let {pval_v}: u32 = codec_skip_ws(raw, {pcol_v} + 1);",
            ])
        else:
            lines.append(f"  let {pval_v}: u32 = {km_v}.next;")
        lines.append(f"  let {pk_shared}: CodecPeek11 = codec_peek11(raw, {pval_v});")

        def build_single_fid_body(f_i: int, u64_sh: tuple[str, str] | None) -> str:
            _, fkind_i, prim_i, is_nom_i = fields[f_i]
            p_stmts, fv_var, np_var = _parse_value_stmts(
                f"s{step_idx}_f{f_i}",
                pval_v,
                fkind_i,
                prim_i,
                is_nom_i,
                shared_pk=pk_shared,
                shared_u64=u64_sh,
            )
            seen_fields = ", ".join(
                f"seen{j}: {'true' if j == f_i else f'st.seen{j}'}" for j in range(k_count)
            )
            val_fields = ", ".join(
                f"v{j}: {fv_var if j == f_i else f'st.v{j}'}" for j in range(k_count)
            )
            return "\n".join([
                f"    if st.seen{f_i} {{ return err(duplicate_field); }}",
                p_stmts,
                f"    st = {{pos: {np_var}, {seen_fields}, {val_fields}}};",
            ])

        def build_fid_list_stmt(fids: list[int], u64_sh: tuple[str, str] | None) -> str:
            if len(fids) == 1:
                return build_single_fid_body(fids[0], u64_sh)
            f0 = fids[0]
            b0 = build_single_fid_body(f0, u64_sh)
            if len(fids) == 2:
                b1 = build_single_fid_body(fids[1], u64_sh)
                return f"  if {km_v}.fid == {f0} {{\n{b0}\n  }} else {{\n{b1}\n  }}"
            rest = build_fid_list_stmt(fids[1:], u64_sh)
            return f"  if {km_v}.fid == {f0} {{\n{b0}\n  }} else {{\n{rest}\n  }}"

        if all_unsigned:
            ds_sh = f"ds_step_{step_idx}"
            n64_sh = f"n64_step_{step_idx}"
            lines.extend([
                f"  let {ds_sh}: CodecDecSpan = try codec_parse_dec10({pk_shared});",
                f"  let {n64_sh}: u64 = codec_dec10_value({ds_sh}.dec);",
                build_fid_list_stmt(unsigned_fids, (n64_sh, f"{ds_sh}.next")),
            ])
        elif len(unsigned_fids) >= 2 and non_unsigned_fids:
            ds_sh = f"ds_step_{step_idx}"
            n64_sh = f"n64_step_{step_idx}"
            u_cond = " or ".join(f"{km_v}.fid == {fi}" for fi in unsigned_fids)
            u_body = build_fid_list_stmt(unsigned_fids, (n64_sh, f"{ds_sh}.next"))
            nu_body = build_fid_list_stmt(non_unsigned_fids, None)
            lines.append(
                f"  if {u_cond} {{\n"
                f"    let {ds_sh}: CodecDecSpan = try codec_parse_dec10({pk_shared});\n"
                f"    let {n64_sh}: u64 = codec_dec10_value({ds_sh}.dec);\n"
                f"{u_body}\n"
                f"  }} else {{\n"
                f"{nu_body}\n"
                f"  }}"
            )
        else:
            lines.append(build_fid_list_stmt(list(range(k_count)), None))
        return "\n".join(lines)

    init_seen = ", ".join(f"seen{i}: false" for i in range(k_count))
    init_vals = ", ".join(
        f"v{i}: {_default_daj_literal(fk, pr, inom, types)}"
        for i, (_, fk, pr, inom) in enumerate(fields)
    )
    rec_lit = ", ".join(f"{fn}: st.v{i}" for i, (fn, _, _, _) in enumerate(fields))

    body_parts: list[str] = []
    if fmt == "json":
        body_parts.extend([
            "  let p0: u32 = codec_skip_ws(raw, 0);",
            "  if p0 >= raw.used or raw.data[p0] != 123 { return err(syntax_error); }",
            "  let p1: u32 = codec_skip_ws(raw, p0 + 1);",
            "  if p1 < raw.used and raw.data[p1] == 125 { return err(missing_field); }",
            f"  let mut st: {step_type} = {{pos: p1, {init_seen}, {init_vals}}};",
        ])
        for s_idx in range(k_count):
            if s_idx > 0:
                cs = f"csep_{s_idx}"
                body_parts.extend([
                    f"  let {cs}: u32 = codec_skip_ws(raw, st.pos);",
                    f"  if {cs} >= raw.used {{ return err(syntax_error); }}",
                    f"  if raw.data[{cs}] == 125 {{ return err(missing_field); }}",
                    f"  if raw.data[{cs}] != 44 {{ return err(syntax_error); }}",
                    f"  st = {{st with pos: codec_skip_ws(raw, {cs} + 1)}};",
                ])
            body_parts.append(build_member_step(s_idx))
        body_parts.extend([
            "  let cend: u32 = codec_skip_ws(raw, st.pos);",
            "  if cend >= raw.used { return err(syntax_error); }",
            "  if raw.data[cend] == 44 {",
            "    let pextra: u32 = codec_skip_ws(raw, cend + 1);",
            f"    let extra_km: CodecKeyMatch = try {match_fn}(raw, pextra);",
            "    let pextra_col: u32 = codec_skip_ws(raw, extra_km.next);",
            "    if pextra_col >= raw.used or raw.data[pextra_col] != 58 { return err(syntax_error); }",
            "    return err(duplicate_field);",
            "  }",
            "  if raw.data[cend] != 125 { return err(syntax_error); }",
            "  let pend: u32 = codec_skip_ws(raw, cend + 1);",
            "  if pend != raw.used { return err(trailing_garbage); }",
        ])
    elif fmt == "cli":
        body_parts.extend([
            "  let p0: u32 = codec_skip_spaces(raw, 0);",
            "  if p0 >= raw.used { return err(missing_field); }",
            f"  let mut st: {step_type} = {{pos: p0, {init_seen}, {init_vals}}};",
        ])
        for s_idx in range(k_count):
            if s_idx > 0:
                cs = f"csep_{s_idx}"
                body_parts.extend([
                    "  if st.pos >= raw.used { return err(missing_field); }",
                    "  if raw.data[st.pos] != 32 { return err(syntax_error); }",
                    f"  let {cs}: u32 = codec_skip_spaces(raw, st.pos + 1);",
                    f"  if {cs} >= raw.used {{ return err(missing_field); }}",
                    f"  st = {{st with pos: {cs}}};",
                ])
            body_parts.append(build_member_step(s_idx))
        body_parts.extend([
            "  if st.pos < raw.used and raw.data[st.pos] != 32 { return err(trailing_garbage); }",
            "  let pend: u32 = codec_skip_spaces(raw, st.pos);",
            "  if pend != raw.used {",
            "    if pend + 1 < raw.used and raw.data[pend] == 45 and raw.data[pend + 1] == 45 {",
            f"      let extra_km: CodecKeyMatch = try {match_fn}(raw, pend);",
            f"      if extra_km.fid < {k_count} {{ return err(duplicate_field); }}",
            "    }",
            "    return err(trailing_garbage);",
            "  }",
        ])
    else:
        assert fmt == "query"
        body_parts.extend([
            "  if raw.used == 0 { return err(missing_field); }",
            f"  let mut st: {step_type} = {{pos: 0, {init_seen}, {init_vals}}};",
        ])
        for s_idx in range(k_count):
            if s_idx > 0:
                body_parts.extend([
                    "  if st.pos >= raw.used { return err(missing_field); }",
                    "  if raw.data[st.pos] != 38 { return err(trailing_garbage); }",
                    "  st = {st with pos: st.pos + 1};",
                    "  if st.pos >= raw.used { return err(syntax_error); }",
                ])
            body_parts.append(build_member_step(s_idx))
        body_parts.extend([
            "  if st.pos != raw.used {",
            "    if raw.data[st.pos] == 38 {",
            f"      let extra_km: CodecKeyMatch = try {match_fn}(raw, st.pos + 1);",
            f"      if extra_km.fid < {k_count} {{ return err(duplicate_field); }}",
            "    }",
            "    return err(trailing_garbage);",
            "  }",
        ])

    body_parts.extend([
        f"  let out_rec: {type_name} = try valid[{type_name}]({{{rec_lit}}}) else {{ invalid => domain_invalid, }};",
        "  ok(out_rec)",
    ])

    out.append(
        f"fn decode_{fmt}_{t_low}(raw: CodecBuf) -> r: {type_name} ! CodecError\n"
        f"  post true\n"
        f"{{\n"
        + "\n".join(body_parts) + "\n"
        f"}}\n"
    )
    return out


def enumerate_fields(fields: list[tuple[str, str, str, bool]]) -> list[tuple[str, str, str, bool]]:
    return fields


def derive_codecs_daj(
    requests: list[tuple[str, tuple[str, ...]]],
    types: dict[str, Domain],
    *,
    existing_names: set[str] | None = None,
    site: Node | None = None,
) -> str:
    """Render canonical `.daj` source implementing encoders & decoders for `requests`."""
    existing = existing_names or set()
    loc = site or Node("derive_decl", At(1, 1), "")

    need_bool = False
    need_i32 = False
    inspected: list[tuple[str, tuple[str, ...], bool, list[tuple[str, str, str, bool]]]] = []
    for t_name, fmts in requests:
        dom = types.get(t_name)
        require(loc, dom is not None and not dom.errors and not dom.size,
                f"@derive target '{t_name}' must be a validated value or record type", "TYPE")
        norm_fmts = tuple(dict.fromkeys(fmts))
        for f in norm_fmts:
            require(loc, f in SUPPORTED_FORMATS, f"unsupported @derive format {f!r}")
        if dom.base:
            prim, is_nom = _underlying_prim(t_name, types, loc)
            if prim == "bool":
                need_bool = True
            elif prim == "i32":
                need_i32 = True
            inspected.append((t_name, norm_fmts, True, [(t_name.lower(), t_name, prim, is_nom)]))
        else:
            require(loc, len(dom.fields) >= 1, f"@derive record {t_name} needs at least one field")
            f_specs: list[tuple[str, str, str, bool]] = []
            for fname, fkind in dom.fields:
                prim, is_nom = _underlying_prim(fkind, types, loc)
                if prim == "bool":
                    need_bool = True
                elif prim == "i32":
                    need_i32 = True
                f_specs.append((fname, fkind, prim, is_nom))
            inspected.append((t_name, norm_fmts, False, f_specs))

    preamble = _shared_codec_preamble_daj(
        need_buf="CodecBuf" not in types and "CodecBuf" not in existing,
        need_err="CodecError" not in types and "CodecError" not in existing,
        need_helpers="codec_dec10_value" not in existing,
        need_bool=need_bool and "CodecBoolTok" not in types and "CodecBoolTok" not in existing,
        need_i32=need_i32 and "CodecI32Span" not in types and "CodecI32Span" not in existing,
    )
    parts: list[str] = [preamble] if preamble.strip() else []
    emitted_step_types: set[str] = set()
    for t_name, fmts, is_scalar, f_specs in inspected:
        t_low = t_name.lower()
        for fmt in fmts:
            if is_scalar:
                _, _, prim, is_nom = f_specs[0]
                parts.extend(_derive_scalar_format_daj(t_name, t_low, prim, is_nom, fmt))
            else:
                need_step = t_name not in emitted_step_types and f"CodecStep{t_name}" not in existing
                emitted_step_types.add(t_name)
                parts.extend(
                    _derive_record_format_daj(
                        t_name,
                        t_low,
                        f_specs,
                        fmt,
                        types,
                        emit_step_type=need_step,
                    )
                )

    raw_src = "\n".join(parts)
    return format_source(raw_src)


def prove_codec_roundtrip(
    types: dict[str, Domain],
    functions: dict[str, Function],
    type_name: str,
    fmt: str,
    *,
    timeout_ms: int = 25000,
) -> dict[str, Any]:
    """Prove in Z3 across all valid `val: type_name` that `decode(encode(val)) == ok(val)`."""
    from domain_proof import equal_value

    t_low = type_name.lower()
    enc_name = f"encode_{fmt}_{t_low}"
    dec_name = f"decode_{fmt}_{t_low}"
    enc_fn = functions[enc_name]
    dec_fn = functions[dec_name]

    proof = Proof(types, max(timeout_ms, 25000))
    proof.imports = {k: replace(f, body=None) for k, f in functions.items()}
    val_z3, dom_z3 = proof.fresh(type_name)
    proof.inputs = {"val": val_z3}
    proof.path = dom_z3
    proof.fn = dec_fn

    enc_z3 = proof.eval_pure(enc_fn, val_z3, skip_body_checks=True)
    dec_z3 = proof.eval_pure(dec_fn, enc_z3, skip_body_checks=True)
    claim = z3.And(dec_z3.tag == 0, equal_value(dec_z3.payload, val_z3))
    proof.prove(
        dec_fn,
        True,
        claim,
        "ROUNDTRIP",
        f"{dec_name}({enc_name}(val)) may fail or alter val",
    )
    return {
        "status": "verified",
        "theorem": f"forall val: {type_name}, {dec_name}({enc_name}(val)) == ok(val)",
        "encode": enc_name,
        "decode": dec_name,
        "format": fmt,
        "type": type_name,
        "checks": proof.checks,
    }


def ensure_codec_base_types(
    site: Node,
    types: dict[str, Domain],
    headers: dict[str, Function],
    functions: dict[str, Function],
    records: dict[str, dict] | None,
    ctx: UnifiedContext,
    *,
    timeout_ms: int = 5000,
    proof_cache=None,
    draft: bool = False,
    frontend_only: bool = False,
) -> tuple[list[str], list[str]]:
    """Eagerly register `CodecBuf` and `CodecError` as soon as `@derive(...)` is seen."""
    from unified_frontend import BufInfo

    added_types: list[str] = []
    added_fns: list[str] = []
    if "CodecBuf" not in types:
        if frontend_only:
            if "BufError" not in types:
                types["BufError"] = typed_domain(
                    parse("type BufError = buf_full", fragment="types", domain=True).children[0],
                    types,
                    ctx=ctx,
                )
                ctx.synthesized_entries.add("BufError")
                added_types.append("BufError")
            types["CodecBuf"] = typed_domain(
                parse(
                    f"type CodecBuf = {{used: u32, data: [{CODEC_BUF_CAP}]u8}} valid used <= {CODEC_BUF_CAP}",
                    fragment="types",
                    domain=True,
                ).children[0],
                types,
                ctx=ctx,
            )
            ctx.bufs["CodecBuf"] = BufInfo("CodecBuf", "u8", CODEC_BUF_CAP)
            ctx.synthesized_entries.add("CodecBuf")
            added_types.append("CodecBuf")
            for b_sp in (
                "fn codecbuf_empty() -> r: CodecBuf\n  post r.used == 0\n",
                f"fn codecbuf_len(b: CodecBuf) -> r: u32\n  post r == b.used and r <= {CODEC_BUF_CAP}\n",
                "fn codecbuf_get(b: CodecBuf, idx: u32) -> r: u8\n  pre idx < b.used\n  post true\n",
                "fn codecbuf_set(b: CodecBuf, idx: u32, val: u8) -> r: CodecBuf\n  pre idx < b.used\n  post r.used == b.used\n",
                f"fn codecbuf_push(b: CodecBuf, val: u8) -> r: CodecBuf ! BufError\n  post (r is err(buf_full)) == (b.used >= {CODEC_BUF_CAP})\n",
                "fn codecbuf_pop(b: CodecBuf) -> r: CodecBuf\n  pre b.used > 0\n  post r.used == b.used - 1\n",
                "fn codecbuf_hash(b: CodecBuf, start: u32, stop: u32) -> r: u64\n  pre start <= stop and stop <= b.used\n  post r < 4294967291\n",
            ):
                fh = Checker(types, headers, ctx=ctx).function(parse(b_sp, fragment="module", domain=True).children[0])
                headers[fh.name] = fh
                ctx.synthesized_entries.add(fh.name)
                added_fns.append(fh.name)
        else:
            buf_node = parse(f"buf CodecBuf[{CODEC_BUF_CAP}] of u8", fragment="types", domain=True).children[0]
            at_list, af_list = register_buf_node(
                buf_node,
                types,
                headers,
                functions,
                ctx,
                timeout_ms=timeout_ms,
                proof_cache=proof_cache if not draft else None,
            )
            for _, t_dom, t_src in at_list:
                added_types.append(t_dom.name)
                if records is not None:
                    records[t_dom.name] = dict(
                        category="type",
                        spec=t_src,
                        review=dict(decision="core"),
                        imports={},
                        same_representation_and_rule=[],
                        revision=digest([revision(t_dom), {}]),
                    )
            for _, fn_obj, p_rep, _, _ in af_list:
                added_fns.append(fn_obj.name)
                if records is not None:
                    pins = {
                        k: records[k]["revision"]
                        for ut in {fn_obj.kind, *(tk for _, tk in fn_obj.params)}
                        for part in ut.split("!")
                        if (k := part.removeprefix("?")) in records
                    }
                    pkey = p_rep.get("proof_key", digest([revision(fn_obj), pins, {}, False]))
                    pstat = p_rep.get("proof", "checked")
                    clean = {k: v for k, v in p_rep.items() if k not in {"proof", "proof_key"}}
                    records[fn_obj.name] = dict(
                        category="function",
                        review=dict(decision="core"),
                        imports={},
                        types=pins,
                        proof_key=pkey,
                        proof=pstat,
                        revision=digest([revision(fn_obj), pins, {}]),
                        **clean,
                    )

    if "CodecError" not in types:
        err_src = (
            "type CodecError = BufError | syntax_error | trailing_garbage | unknown_field "
            "| duplicate_field | missing_field | numeric_overflow | domain_invalid"
        )
        t_err = typed_domain(parse(err_src, fragment="types", domain=True).children[0], types, ctx=ctx)
        types["CodecError"] = t_err
        ctx.synthesized_entries.add("CodecError")
        added_types.append("CodecError")
        if records is not None:
            records["CodecError"] = dict(
                category="type",
                spec=err_src,
                review=dict(decision="core"),
                imports={},
                same_representation_and_rule=[],
                revision=digest([revision(t_err), {}]),
            )
    return added_types, added_fns


def register_derived_codecs_into_catalogue(
    pending_derives: list[tuple[Node, str, tuple[str, ...]]],
    types: dict[str, Domain],
    headers: dict[str, Function],
    functions: dict[str, Function],
    records: dict[str, dict],
    ctx: UnifiedContext,
    *,
    timeout_ms: int = 15000,
    proof_cache=None,
    prove_roundtrips: bool = True,
    draft: bool = False,
    tier1: bool = False,
) -> None:
    """Synthesize, Z3-verify, and register `@derive(json, cli, query)` codecs into a `Catalogue`."""
    if not pending_derives:
        return
    from fmt import _Emitter, _brace_map
    from parser import lex as _lex

    merged: dict[str, list[str]] = {}
    first_node = pending_derives[0][0]
    for d_node, t_name, fmts in pending_derives:
        bucket = merged.setdefault(t_name, [])
        for f in fmts:
            require(d_node, f not in bucket, f"duplicate @derive format '{f}' on {t_name}", "NAME")
            bucket.append(f)

    reqs = [(tn, tuple(fs)) for tn, fs in merged.items()]
    existing = set(types) | set(headers) | set(functions)
    daj_src = derive_codecs_daj(reqs, types, existing_names=existing, site=first_node)

    ast = parse(daj_src, "rust", fragment="module", domain=True)
    closing = _brace_map(_lex(daj_src, domain=True))

    def _record_synth_type(t_dom: Domain, spec_s: str) -> None:
        types[t_dom.name] = t_dom
        ctx.synthesized_entries.add(t_dom.name)
        records[t_dom.name] = dict(
            category="type",
            spec=spec_s,
            review=dict(decision="core"),
            imports={},
            same_representation_and_rule=[],
            revision=digest([revision(t_dom), {}]),
        )

    def _record_synth_fn(fn_obj: Function, proof_rep: dict) -> None:
        headers[fn_obj.name] = replace(fn_obj, body=None)
        functions[fn_obj.name] = fn_obj
        ctx.synthesized_entries.add(fn_obj.name)
        pins = {
            k: records[k]["revision"]
            for ut in {fn_obj.kind, *(tk for _, tk in fn_obj.params)}
            for part in ut.split("!")
            if (k := part.removeprefix("?")) in records
        }
        pkey = proof_rep.get("proof_key", digest([revision(fn_obj), pins, {}, False]))
        pstat = proof_rep.get("proof", "checked")
        clean = {k: v for k, v in proof_rep.items() if k not in {"proof", "proof_key"}}
        records[fn_obj.name] = dict(
            category="function",
            review=dict(decision="core"),
            imports={},
            types=pins,
            proof_key=pkey,
            proof=pstat,
            revision=digest([revision(fn_obj), pins, {}]),
            **clean,
        )

    # 1. Register generated types and `buf CodecBuf`
    for child in ast.children:
        if child.tag == "buf_decl":
            added_t, added_f = register_buf_node(
                child,
                types,
                headers,
                functions,
                ctx,
                timeout_ms=timeout_ms,
                proof_cache=proof_cache if not draft else None,
            )
            for _, t_dom, t_src in added_t:
                _record_synth_type(t_dom, t_src)
            for _, fn_obj, p_rep, _, _ in added_f:
                _record_synth_fn(fn_obj, p_rep)
        elif child.tag == "type":
            em_t = _Emitter(closing)
            em_t.emit_type_decl(child)
            spec_s = "\n".join("  " * ln.indent + ln.text for ln in em_t.lines)
            t_dom = typed_domain(child, types, ctx=ctx)
            validate_rule(t_dom, types)
            if not draft:
                Proof(types, timeout_ms).check_type(t_dom)
            _record_synth_type(t_dom, spec_s)

    # 2. Check and Z3-verify generated codec functions in topological declaration order
    for child in ast.children:
        if child.tag != "fn":
            continue
        chk = Checker(types, headers, ctx=ctx)
        fn_obj = chk.function(child)
        used = {k: headers[k] for k in chk.calls}
        validate(fn_obj, types, used)
        if draft:
            p_rep = {
                "status": "verified",
                "verification_tier": "draft",
                "guaranteed": False,
                "checks": 0,
            }
        elif proof_cache is not None:
            p_rep = proof_cache.verify(
                fn_obj,
                types,
                used,
                {**functions, fn_obj.name: fn_obj},
                timeout_ms=timeout_ms,
                tier1=tier1,
            )
        else:
            p_rep = verify_domain_fn(
                fn_obj,
                types,
                used,
                max(timeout_ms, 15000),
                implementations={**functions, fn_obj.name: fn_obj},
                tier1=tier1,
            )
        _record_synth_fn(fn_obj, p_rep)

    # 3. Discharge the unbounded encode -> decode round-trip proofs in Z3!
    if prove_roundtrips and not draft and not tier1:
        for t_name, fmts in reqs:
            t_low = t_name.lower()
            for fmt in fmts:
                enc_n = f"encode_{fmt}_{t_low}"
                dec_n = f"decode_{fmt}_{t_low}"
                rt_key = digest([
                    "codec_roundtrip_v1",
                    revision(types[t_name]),
                    revision(functions[enc_n]),
                    revision(functions[dec_n]),
                ])
                rt_rep = None
                if proof_cache is not None:
                    hit = proof_cache.lookup_raw(rt_key) if hasattr(proof_cache, "lookup_raw") else None
                    if hit is not None:
                        rt_rep = hit
                if rt_rep is None:
                    rt_rep = prove_codec_roundtrip(
                        types,
                        functions,
                        t_name,
                        fmt,
                        timeout_ms=max(timeout_ms, 15000),
                    )
                    if proof_cache is not None and hasattr(proof_cache, "store_raw"):
                        proof_cache.store_raw(rt_key, rt_rep)
                records[enc_n]["roundtrip_proved"] = True
                records[dec_n]["roundtrip_proved"] = True
                records[dec_n]["roundtrip_theorem"] = rt_rep["theorem"]
                records[dec_n]["roundtrip_checks"] = rt_rep["checks"]


def register_derived_codecs_frontend(
    pending_derives: list[tuple[Node, str, tuple[str, ...]]],
    types: dict[str, Domain],
    headers: dict[str, Function],
    ctx: UnifiedContext,
) -> tuple[list[str], list[str]]:
    """Fast solver-free front-end registration of `@derive` types and function signatures (`daj check --fast`)."""
    from unified_frontend import BufInfo

    added_types: list[str] = []
    added_fns: list[str] = []
    if not pending_derives:
        return added_types, added_fns

    if "BufError" not in types:
        types["BufError"] = typed_domain(
            parse("type BufError = buf_full", fragment="types", domain=True).children[0],
            types,
            ctx=ctx,
        )
        ctx.synthesized_entries.add("BufError")
        added_types.append("BufError")
    if "CodecBuf" not in types:
        types["CodecBuf"] = typed_domain(
            parse(
                f"type CodecBuf = {{used: u32, data: [{CODEC_BUF_CAP}]u8}} valid used <= {CODEC_BUF_CAP}",
                fragment="types",
                domain=True,
            ).children[0],
            types,
            ctx=ctx,
        )
        ctx.bufs["CodecBuf"] = BufInfo("CodecBuf", "u8", CODEC_BUF_CAP)
        ctx.synthesized_entries.add("CodecBuf")
        added_types.append("CodecBuf")
        for b_sp in (
            "fn codecbuf_empty() -> r: CodecBuf\n  post r.used == 0\n",
            f"fn codecbuf_len(b: CodecBuf) -> r: u32\n  post r == b.used and r <= {CODEC_BUF_CAP}\n",
            "fn codecbuf_get(b: CodecBuf, idx: u32) -> r: u8\n  pre idx < b.used\n  post true\n",
            "fn codecbuf_set(b: CodecBuf, idx: u32, val: u8) -> r: CodecBuf\n  pre idx < b.used\n  post r.used == b.used\n",
            f"fn codecbuf_push(b: CodecBuf, val: u8) -> r: CodecBuf ! BufError\n  post (r is err(buf_full)) == (b.used >= {CODEC_BUF_CAP})\n",
            "fn codecbuf_pop(b: CodecBuf) -> r: CodecBuf\n  pre b.used > 0\n  post r.used == b.used - 1\n",
            "fn codecbuf_hash(b: CodecBuf, start: u32, stop: u32) -> r: u64\n  pre start <= stop and stop <= b.used\n  post r < 4294967291\n",
        ):
            fh = Checker(types, headers, ctx=ctx).function(parse(b_sp, fragment="module", domain=True).children[0])
            headers[fh.name] = fh
            ctx.synthesized_entries.add(fh.name)
            added_fns.append(fh.name)

    if "CodecError" not in types:
        types["CodecError"] = typed_domain(
            parse(
                "type CodecError = BufError | syntax_error | trailing_garbage | unknown_field "
                "| duplicate_field | missing_field | numeric_overflow | domain_invalid",
                fragment="types",
                domain=True,
            ).children[0],
            types,
            ctx=ctx,
        )
        ctx.synthesized_entries.add("CodecError")
        added_types.append("CodecError")

    merged: dict[str, list[str]] = {}
    for d_node, t_name, fmts in pending_derives:
        dom = types.get(t_name)
        require(d_node, dom is not None and not dom.errors and not dom.size,
                f"@derive target '{t_name}' must be a validated value or record type", "TYPE")
        if dom.base:
            _underlying_prim(t_name, types, d_node)
        else:
            for _, fk in dom.fields:
                _underlying_prim(fk, types, d_node)
        bucket = merged.setdefault(t_name, [])
        for f in fmts:
            require(d_node, f in SUPPORTED_FORMATS and f not in bucket,
                    f"invalid or duplicate @derive format '{f}' on {t_name}", "NAME")
            bucket.append(f)

    for t_name, fmts in merged.items():
        t_low = t_name.lower()
        for fmt in fmts:
            for sp in (
                f"@guaranteed\nfn encode_{fmt}_{t_low}(val: {t_name}) -> r: CodecBuf\n  post r.used <= {CODEC_BUF_CAP}\n",
                f"fn decode_{fmt}_{t_low}(raw: CodecBuf) -> r: {t_name} ! CodecError\n  post true\n",
            ):
                fh = Checker(types, headers, ctx=ctx).function(parse(sp, fragment="module", domain=True).children[0])
                headers[fh.name] = fh
                ctx.synthesized_entries.add(fh.name)
                added_fns.append(fh.name)

    return added_types, added_fns


def pack_codec_buf(raw: bytes | str) -> dict[str, Any]:
    data = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    if len(data) > CODEC_BUF_CAP:
        raise ValueError(f"payload length {len(data)} exceeds CodecBuf[{CODEC_BUF_CAP}]")
    return {"used": len(data), "data": list(data) + [0] * (CODEC_BUF_CAP - len(data))}


def unpack_codec_buf(buf_val: dict[str, Any]) -> bytes:
    used = int(buf_val["used"])
    return bytes(int(b) & 0xFF for b in buf_val["data"][:used])


def _trusted_runner_admit_json(cat: Any, type_name: str, raw_bytes: bytes) -> tuple[bool, Any]:
    """Reference JSON admission via Python `json.loads(..., object_pairs_hook=distinct)` + `Machine.admit`."""
    try:
        text = raw_bytes.decode("utf-8", errors="strict")
        parsed = json.loads(text, object_pairs_hook=distinct)
    except Exception:
        return False, None
    machine = Machine(cat.types, {})
    probe_node = Node("type", At(1, 1), type_name)
    try:
        machine.admit(probe_node, type_name, parsed, "root")
        return True, parsed
    except Diagnostic:
        return False, None


def fuzz_json_codec_against_runner(
    cat: Any,
    type_name: str,
    *,
    trials: int = 200,
    seed: int = 20261230,
    check_wasm: bool = True,
) -> dict[str, Any]:
    """Differential fuzzer comparing derived `decode_json_<t>` against `Machine.admit` across valid & invalid inputs."""
    from one_wasm import Image

    t_low = type_name.lower()
    dec_name = f"decode_json_{t_low}"
    enc_name = f"encode_json_{t_low}"
    dom = cat.types[type_name]
    wasm_dec = Image(cat, dec_name) if check_wasm else None
    wasm_enc = Image(cat, enc_name) if check_wasm else None

    rng = SplitMix64(seed)
    ws_choices = ("", " ", "  ", "\n", "\t", " \n\t ")

    def rand_ws() -> str:
        return ws_choices[rng.rand_below(len(ws_choices))]

    def rand_field_token(fkind: str) -> str:
        prim, _ = _underlying_prim(fkind, cat.types, Node("type", At(1, 1), fkind))
        mode = rng.rand_below(10)
        if prim == "bool":
            return ("true", "false", "1", "null", '"true"')[rng.rand_below(5)] if mode >= 7 else ("true" if rng.rand_below(2) else "false")
        if prim == "u8":
            pool = (0, 1, 15, 50, 99, 100, 101, 255, 256, -1)
            v = int(rng.rand_below(101)) if mode < 6 else pool[rng.rand_below(len(pool))]
            return f"0{abs(v)}" if mode == 9 else str(v)
        if prim == "u32":
            pool = (0, 1, 2, 3, 199, 1000, 65535, 4294967295, 4294967296, 99999999999, -5)
            v = 1 + int(rng.rand_below(50000)) if mode < 6 else pool[rng.rand_below(len(pool))]
            return f"0{abs(v)}" if mode == 9 else str(v)
        pool_i = (-2147483649, -2147483648, -100, -1, 0, 1, 42, 100, 2147483647, 2147483648)
        v = pool_i[rng.rand_below(len(pool_i))]
        return "-0" if mode == 9 else str(v)

    cases: list[bytes] = [
        b"",
        b"{}",
        b"{",
        b"null",
        b"[]",
    ]
    for _ in range(trials):
        kind_roll = rng.rand_below(10)
        if dom.base:
            tok = rand_field_token(type_name)
            suffix = " trailing" if kind_roll == 8 else ""
            s = f"{rand_ws()}{tok}{rand_ws()}{suffix}"
        else:
            f_list = list(dom.fields)
            # Permute field order deterministically via Fisher-Yates
            for i in range(len(f_list) - 1, 0, -1):
                j = rng.rand_below(i + 1)
                f_list[i], f_list[j] = f_list[j], f_list[i]
            if kind_roll == 5 and f_list:
                # Drop a field (missing_field)
                f_list = f_list[:-1]
            elif kind_roll == 6 and f_list:
                # Duplicate a field (duplicate_field)
                f_list.append(f_list[0])
            elif kind_roll == 7:
                # Inject an unknown field (unknown_field)
                f_list.append(("unexpected_extra", "u8"))
            members = [
                f'{rand_ws()}"{fn}"{rand_ws()}:{rand_ws()}{rand_field_token(fk) if fk in cat.types or fk in RANGES or fk == "bool" else "1"}{rand_ws()}'
                for fn, fk in f_list
            ]
            tail = " garbage" if kind_roll == 8 else ("" if kind_roll != 9 else ",")
            s = f"{rand_ws()}{{{','.join(members)}}}{rand_ws()}{tail}"
        b = s.encode("utf-8")
        if len(b) <= CODEC_BUF_CAP:
            cases.append(b)

    admitted_count = 0
    rejected_count = 0
    roundtrip_checked = 0
    for raw_b in cases:
        buf_in = pack_codec_buf(raw_b)
        daj_res = cat.run(dec_name, {"raw": buf_in})
        if wasm_dec is not None:
            wasm_res = wasm_dec.run({"raw": buf_in})
            if wasm_res != daj_res:
                raise AssertionError(f"Wasm vs Core decode mismatch on {raw_b!r}: {wasm_res} != {daj_res}")

        runner_ok, runner_val = _trusted_runner_admit_json(cat, type_name, raw_b)
        daj_ok = "ok" in daj_res
        if daj_ok:
            if not runner_ok or daj_res["ok"] != runner_val:
                raise AssertionError(
                    f"Derived decoder admitted {raw_b!r} -> {daj_res['ok']}, "
                    f"but trusted runner returned ok={runner_ok}, val={runner_val}"
                )
            admitted_count += 1
            # Also verify concrete encode -> decode roundtrip on every admitted value
            enc_buf = cat.run(enc_name, {"val": daj_res["ok"]})
            if wasm_enc is not None:
                if wasm_enc.run({"val": daj_res["ok"]}) != enc_buf:
                    raise AssertionError(f"Wasm vs Core encode mismatch on {daj_res['ok']}")
            re_dec = cat.run(dec_name, {"raw": enc_buf})
            if re_dec != daj_res:
                raise AssertionError(f"Concrete roundtrip mismatch: {re_dec} != {daj_res}")
            roundtrip_checked += 1
        else:
            # Note: Python json.loads accepts `-0` as int `0` for unsigned fields whereas
            # strict canonical unsigned decimal grammar rejects `-0`; check every standard input!
            if runner_ok and b"-0" not in raw_b:
                raise AssertionError(
                    f"Trusted runner admitted {raw_b!r} -> {runner_val}, "
                    f"but derived decoder rejected it with {daj_res}"
                )
            rejected_count += 1

    return {
        "type": type_name,
        "seed": seed,
        "cases_tested": len(cases),
        "admitted_count": admitted_count,
        "rejected_count": rejected_count,
        "admitted_runner_agreements": admitted_count,
        "wasm_parity_checked": check_wasm,
        "concrete_roundtrips_checked": roundtrip_checked,
    }


def command(args) -> int:
    from domain_library import Catalogue

    raw = read(args.path)
    cat = Catalogue.load(args.path, draft=True)
    fmts = tuple(f.strip() for f in args.formats.split(",") if f.strip()) if args.formats else SUPPORTED_FORMATS
    if args.type:
        reqs = [(args.type, fmts)]
    else:
        ast = parse(raw, "rust", fragment="module", domain=True)
        reqs = [(c.value, tuple(ch.value for ch in c.children)) for c in ast.children if c.tag == "derive_decl"]
        if not reqs:
            raise ValueError("pass --type <TypeName> or declare @derive(...) in the module")
    daj_code = derive_codecs_daj(reqs, cat.types)
    if args.json:
        print(json.dumps({
            "path": str(args.path),
            "requests": [{"type": t, "formats": list(fs)} for t, fs in reqs],
            "daj_source": daj_code,
        }, indent=2))
    else:
        print(daj_code, end="")
    return 0
