"""Shared syntax tree for the two Stage 0 spellings. Source positions are metadata."""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class At:
    line: int
    column: int


class Diagnostic(ValueError):
    def __init__(self, code: str, at: At, message: str):
        self.code, self.at, self.message = code, at, message
        super().__init__(f"{at.line}:{at.column} {code} {message}")


@dataclass(frozen=True)
class Node:
    tag: str
    at: At = field(compare=False)
    value: str = ""
    children: tuple["Node", ...] = ()

    def data(self):
        """Location-free JSON form for structural comparison."""
        return [self.tag, self.value, *(child.data() for child in self.children)]


def walk(node: Node):
    pending = [node]
    while pending:
        current = pending.pop()
        yield current
        pending.extend(reversed(current.children))


# Child order. The part after / is value. Types are compact strings such
# as [n]i32, ?u32 or u32!Issue. Empty optional children are omitted.
#
# module: declarations, then one function (can be a contract without body)
# type/Name: a base/T or variant/name or field/name nodes, optional valid
# fn/name or kernel/name: size/name*, param/name*, result/name, clauses*, optional block
# param/name, result/name, field/name: base/T
# pre, post, valid, inv, measure: expression
# each/index: lower, upper
# block: zero or more statements, optionally tail
# let/name, var/name: optional base/T, initialiser
# set: target, expression
# return, tail, do: expression
# while: condition, inv+, measure, block
# if: condition, block, optional else block
# match: subject, arm+
# arm: pattern, expression or block
# pattern/none|some|ok|err: optional name/payload (a variant name for err)
# number/digits, bool/true|false, name/id, none
# call/name: arguments (includes some, ok, err, u32, len, predicates)
# index: array, index
# get/field: record
# array: elements
# record: pair/name nodes each containing its value expression
# unary/not|-|try|&|@par: operand
# binary/+|-|*|/|%|and|or|=>: left, right
# compare/operators separated by spaces: operands in order, e.g. "0 <= i < n"
# is: expression, pattern
# all/name, any/name: lower, upper, predicate
# lambda: name nodes then body expression
# gen: length, lambda
