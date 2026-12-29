"""Check a flat scope against the verified value catalogue before creating threads."""

from copy import deepcopy
from dataclasses import dataclass
from functools import cache
from types import MappingProxyType

from domain_core import require, walk
from domain_run import Machine
from parser import Parser
from task_runtime import Cancelled, Scope
from tree import Diagnostic


class WorkerMachine(Machine):
    """Only checked computations can acknowledge cancellation mid-expression."""

    def __init__(self, handler, cancel):
        super().__init__(handler.types, handler.functions, fuel=handler.bound)
        self.cancel = cancel
        self.protected = False

    def run(self, fn, inputs):
        previous = self.protected
        self.protected = previous or "!" not in fn.kind
        try:
            return super().run(fn, inputs)
        finally:
            self.protected = previous

    def eval(self, e, env, logic=False, *, in_tail=False):
        if not self.protected and self.cancel.is_set():
            raise Cancelled()
        return super().eval(e, env, logic, in_tail=in_tail)


def work_bound(types, functions, root):
    """Upper bound on Machine.eval visits, including both branches and all calls."""

    @cache
    def admission(kind):
        domain = types.get(kind.split("!")[0].removeprefix("?"))
        if not domain:
            return 0
        return cost(domain.rule) + sum(admission(t) for _, t in domain.fields)

    def cost(expr):
        count = 0
        for node in walk(expr):
            count += 1
            if node.op == "call":
                count += function(node.value)
            elif node.op == "construct":
                count += cost(types[node.value].rule)
        return count

    @cache
    def function(name):
        fn = functions[name]
        require(fn, not fn.size, "sized handlers need a proven task work bound", "BOUND")
        require(fn, not fn.loan, f"{name} borrows a store. Pass owned values to the worker", "ISOLATION")
        return (sum(admission(t) for _, t in fn.params) + admission(fn.kind)
                + sum(cost(expr) for expr in (*fn.pre, fn.body, *fn.post)))

    return function(root)


@dataclass(frozen=True)
class Handler:
    name: str
    revision: str
    bound: int
    types: MappingProxyType
    functions: MappingProxyType
    image: object = None

    def prepare(self, value):
        owned = deepcopy(value)
        Machine(self.types, self.functions, fuel=self.bound).enter(self.functions[self.name], owned)
        return owned

    def run(self, value, cancel):
        fn = self.functions[self.name]
        if self.image is None:
            result = WorkerMachine(self, cancel).run(fn, value)
        else:
            # A bounded, import-free call has no external effects. Interrupt
            # checked jobs at the two boundaries only. Guaranteed work finishes.
            if "!" in fn.kind and cancel.is_set():
                raise Cancelled()
            result = self.image.run(value)
            if "!" in fn.kind and cancel.is_set():
                raise Cancelled()
        failed = "!" in fn.kind and "err" in result
        return ("failed" if failed else "completed"), result


@dataclass(frozen=True)
class Launch:
    name: str
    handler: Handler
    event: str
    queue: int
    workers: int
    outcomes: int


@dataclass(frozen=True)
class Plan:
    name: str
    authority: str
    drain_ms: int
    tasks: tuple[Launch, ...]

    def start(self, inputs, **options):
        return Scope(self, inputs, **options)

    def describe(self):
        return dict(scope=self.name, authority=self.authority, drain_ms=self.drain_ms, tasks=[
            dict(name=t.name, handler=t.handler.name, revision=t.handler.revision,
                 eval_bound=t.handler.bound, close=t.event or None,
                 queue=t.queue, workers=t.workers, outcomes=t.outcomes)
            for t in self.tasks])


def compile_scope(source, library, *, wasm=False):
    """The only waiting edges are from the owner to the fixed children."""
    parser = Parser(source, "rust", domain=True)
    functions = MappingProxyType(library.functions.copy())
    types = MappingProxyType(library.types.copy())

    def limit(field, maximum, minimum=1):
        parser.need(field)
        if field != "drain_ms":
            parser.need(":")
        token = parser.take()
        require(token, token.text.isdecimal() and minimum <= int(token.text) <= maximum,
                f"{field} must be {minimum} to {maximum}", "BOUND")
        return int(token.text)

    parser.need("scope")
    owner = parser.name()
    parser.need("(")
    authority = parser.name()
    require(parser.token, owner != authority, "give Sched a distinct name", "NAME")
    parser.need(":")
    parser.need("Sched")
    parser.need(")")
    drain = limit("drain_ms", 60000, 0)
    parser.need("{")
    names = {authority, owner}
    events = set()
    tasks = []
    while not parser.accept("}"):
        event = ""
        if parser.accept("@service"):
            parser.need("(")
            event = parser.name()
            parser.need(")")
            require(parser.token, event not in names, "use a separate close event", "NAME")
            events.add(event)
        parser.need("spawn")
        site = parser.token
        name = parser.name()
        require(site, name not in names | events, f"duplicate or shadowed task {name}", "NAME")
        names.add(name)
        parser.need("=")
        target = parser.name()
        require(site, target in functions, f"no verified handler named {target}", "LINK")
        if successor := library.records[target].get("replacement"):
            raise Diagnostic("DEPRECATED", site.at, f"Replace {target} with {successor} in task {name}.")
        bound = work_bound(types, functions, target)
        require(site, bound <= 100000, f"{target} exceeds the 100000 evaluation budget", "BOUND")
        image = None
        if wasm:
            from one_wasm import Image
            image = Image(library, target)
        handler = Handler(target, library.records[target]["revision"], bound, types, functions, image)
        if event:
            parser.need("(")
            queue = limit("queue", 1024)
            parser.need(",")
            workers = limit("workers", 16)
            parser.need(",")
            outcomes = limit("outcomes", 4096)
            parser.need(")")
        else:
            require(site, parser.text != "(", "a pool requires @service(close_event)", "SHUTDOWN")
            queue = workers = outcomes = 1
        parser.need(";")
        tasks.append(Launch(name, handler, event, queue, workers, outcomes))
        require(site, sum(t.workers for t in tasks) <= 32, "at most 32 workers per scope", "BOUND")
    parser.end()
    require(parser.token, tasks, "a scope needs at least one launch", "SHUTDOWN")
    return Plan(owner, authority, drain, tuple(tasks))
