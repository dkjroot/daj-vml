"""Proof and lowering for one constrained floating-point reduction family."""

from dataclasses import dataclass

import z3

from parser import Parser
from tree import Diagnostic
from wgsl_emit import WIDTH


@dataclass(frozen=True)
class Reduction:
    name: str
    limit: int
    divisor: int
    shader: str

    def reference(self, pixels):
        if (type(pixels) is not list or len(pixels) > self.limit or
                any(type(x) is not int or not 0 <= x <= 255 for x in pixels)):
            raise ValueError("expected bounded byte input")
        return sum(pixels) / self.divisor


def proof(limit, divisor, at):
    # All intermediate values are exact nonnegative multiples of 1/divisor.
    # For a binary32 normal, every integer up to 2^24 is representable.
    # A power-of-two scale with exponent >= -126 preserves that property.
    if not 0 < divisor <= 2**126 or divisor & (divisor - 1):
        raise Diagnostic("EXACT", at, "need a normal binary scale")
    if WIDTH < 1 or WIDTH & (WIDTH-1):
        raise Diagnostic("EXACT", at, "tree width must be a power of two")
    a, b, c, x, y, z = z3.Ints("a b c x y z")
    solver = z3.Solver()
    solver.set(timeout=2000)
    solver.add(a >= 0, b >= 0, c >= 0, a + b + c <= limit)
    for count, total in ((a, x), (b, y), (c, z)):
        solver.add(total >= 0, total <= 255 * count)
    solver.add(z3.Not(z3.And(x+y <= 255*(a+b), x+y+z <= 2**24,
                            x + (y+z) == (x+y) + z, x+y == y+x, x+0 == x)))
    if limit <= 0 or solver.check() != z3.unsat:
        raise Diagnostic("EXACT", at, "could not prove exact partial sums for this many bytes")


def compile_reduction(source):
    p = Parser(source, "rust")
    p.need("reduce")
    name = p.name()
    p.need("[")
    n = p.name()
    p.need("]")
    p.need("(")
    xs = p.name()
    for token in [":", "[", n, "]", "u8", ")", "->"]:
        p.need(token)
    r = p.name()
    if len({name, n, xs, r}) != 4:
        p.error("names must be distinct")
    for token in [":", "f32", "pre", n, "<="]:
        p.need(token)
    def number():
        if not p.text.isdecimal():
            p.error("expected an unsigned literal")
        return int(p.take().text)
    limit = number()
    for token in ["post", "exact", r, "==", "sum", "(", xs, ")", "/"]:
        p.need(token)
    divisor = number()
    p.end()
    proof(limit, divisor, p.token.at)
    # Exactly one workgroup. The strided partitions are disjoint by residue.
    # At each barrier the lower half owns the union of disjoint pairs.
    shader = f"""@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read_write> dst: array<f32>;
var<workgroup> partial: array<f32, {WIDTH}>;
@compute @workgroup_size({WIDTH})
fn main(@builtin(local_invocation_index) i: u32) {{
  var s = 0.0f;
  for (var j = i; j < arrayLength(&src); j += {WIDTH}u) {{
    s += f32(src[j]) * {1/divisor:.17e}f;
  }}
  partial[i] = s;
  workgroupBarrier();
  for (var step = {WIDTH//2}u; step > 0u; step /= 2u) {{
    if (i < step) {{ partial[i] += partial[i + step]; }}
    workgroupBarrier();
  }}
  if (i == 0u) {{ dst[0] = partial[0]; }}
}}
"""
    return Reduction(name, limit, divisor, shader)
