"""Typed Wasmtime host for verified One Core images. Never load external binaries."""

from hashlib import sha256
import json
import struct
import threading

import wasmtime

from core_ir import RANGES, array_dim, element, type_name, variants
from domain_core import require
from domain_library import Catalogue
from domain_run import Machine
from library_io import distinct, read
from one_emit import Emitter, MAX_ITEMS, TRAPS
from tree import Diagnostic


class Image:
    def __init__(self, library, name, *, grant=None, keep_checks=False, optimize=False, max_items=MAX_ITEMS):
        self.library = library
        self.fn = library.functions[name]
        self.keep_checks = keep_checks
        self.max_items = max_items
        fn = self.fn
        require(fn, (not fn.loan and grant is None) or
                (fn.loan and (fn.atomic or fn.loan[1].startswith("&read ")) and type_name(fn.loan[1]) == grant),
                "Wasm loans require a matching capability grant", "CAPABILITY")
        emitter = Emitter(library, name, keep_checks=keep_checks, optimize=optimize, max_items=max_items)
        self.max_items = emitter.max_items
        self.tags = emitter.tags
        self.pre_lowered = emitter.pre_lowered
        self.linked = tuple(emitter.names)
        self.binary = bytes(wasmtime.wat2wasm(emitter.module()))
        self.omitted_preconditions = dict(emitter.omitted_preconditions)
        self.omitted_constructions = dict(emitter.omitted_constructions)
        self.omitted_checks = dict(emitter.omitted_checks)
        self.vir_perceus = dict(emitter.vir_perceus)
        self.digest = sha256(self.binary).hexdigest()
        config = wasmtime.Config()
        config.consume_fuel = True
        self.engine = wasmtime.Engine(config)
        self.module = wasmtime.Module(self.engine, self.binary)
        require(self.fn, not self.module.imports, "unexpected host import", "WASM")
        self._pool_lock = threading.Lock()
        self._arena_pool: list[Arena] = []

    @property
    def _cached_arena(self) -> "Arena | None":
        with self._pool_lock:
            return self._arena_pool[-1] if self._arena_pool else None

    @_cached_arena.setter
    def _cached_arena(self, value: "Arena | None") -> None:
        with self._pool_lock:
            if value is None:
                self._arena_pool.clear()
            else:
                self._arena_pool[:] = [value]

    def report(self):
        return dict(
            name=self.fn.name,
            sha256=self.digest,
            bytes=len(self.binary),
            linked=list(self.linked),
            tags=self.tags,
            keep_checks=self.keep_checks,
            omitted_preconditions=self.omitted_preconditions,
            omitted_constructions=self.omitted_constructions,
            omitted_checks=self.omitted_checks,
            vir_perceus=self.vir_perceus,
        )

    def invoke(self, inputs):
        fn = self.fn
        if isinstance(inputs, dict):
            for k, kind in fn.params:
                if kind.startswith("[") and isinstance(inputs.get(k), list):
                    require(fn, len(inputs[k]) <= self.max_items, f"Wasm input exceeds {self.max_items} items", "LIMIT")
        guard = Machine(self.library.types, {}, fuel=2_000_000)
        guard.enter(fn, inputs)
        memory = None
        try:
            with self._pool_lock:
                memory = self._arena_pool.pop() if self._arena_pool else None
            if memory is None:
                memory = Arena(self)
            else:
                memory.reset()
            args = [memory.put(t, inputs[k]) for k, t in fn.params]
            if fn.sizes:
                memory.length = guard.length
                memory.lengths = dict(guard.lengths)
                for sz_name in fn.sizes:
                    args.append(guard.lengths[sz_name])
            raw = memory.exports["run"](memory.store, *args)
            tag = memory.exports["error"].value(memory.store)
            if tag:
                require(fn, 0 < tag < len(self.tags) and self.tags[tag] in variants(self.library.types, fn.kind),
                        "unknown Wasm error tag", "WASM")
                result = {"err": self.tags[tag]}
            else:
                result = memory.get(fn.kind.split("!")[0], raw)
                if "!" in fn.kind:
                    result = {"ok": result}
            if fn.loan and not tag:
                guard.state = memory.get(fn.loan[1], args[0])
            with self._pool_lock:
                self._arena_pool.append(memory)
            # On checked failure discard the complete staged copy, including
            # valid writes made before a later failing try.
            guard.finish(fn, inputs, result)
            return result, guard.state
        except wasmtime.Trap as exc:
            trap = memory.exports["trap"].value(memory.store) if memory is not None else 0
            code = TRAPS[trap] if 0 < trap < len(TRAPS) else "WASM"
            raise Diagnostic(code, fn.at, f"Wasm execution trapped ({code}). No result published.") from exc
        except (wasmtime.WasmtimeError, IndexError, struct.error) as exc:
            raise Diagnostic("WASM", fn.at, "Wasm execution or arena failed. No result published.") from exc

    def run(self, inputs):
        return self.invoke(inputs)[0]

    @classmethod
    def from_kernel(cls, kernel, snapshot=""):
        from types import SimpleNamespace
        from core_import import migrate
        fn = migrate(kernel.image.program)
        view = SimpleNamespace(types={}, functions={fn.name: fn}, records={fn.name: {}}, snapshot=snapshot)
        return cls(view, fn.name)


class Arena:
    def __init__(self, image):
        self.types = image.library.types
        self.fuel_limit = max(50_000_000, getattr(image, "max_items", 4096) * 8000)
        self.store = wasmtime.Store(image.engine)
        self.store.set_fuel(self.fuel_limit)
        self.exports = wasmtime.Instance(self.store, image.module, []).exports(self.store)
        self.memory = self.exports["memory"]
        self.length = 0
        self.lengths = {}

    def reset(self):
        self.store.set_fuel(self.fuel_limit)
        self.exports["reset_arena"](self.store)
        self.length = 0
        self.lengths = {}

    def arena_used_bytes(self) -> int:
        return int(self.exports["arena_used"](self.store)) & 0xFFFFFFFF

    def words(self, values):
        pointer = self.exports["alloc"](self.store, len(values))
        if values:
            self.memory.write(self.store, struct.pack(f"<{len(values)}q", *values), pointer)
        return pointer

    def put_bytes(self, values):
        raw = values if isinstance(values, (bytes, bytearray)) else bytes(values)
        n_words = (len(raw) + 7) >> 3
        pointer = self.exports["alloc"](self.store, n_words)
        if raw:
            self.memory.write(self.store, raw, pointer)
        return pointer

    def load(self, pointer, count):
        if pointer < 8 or pointer % 8 or pointer + count * 8 > self.memory.data_len(self.store):
            raise IndexError("bad arena reference")
        return struct.unpack(f"<{count}q", self.memory.read(self.store, pointer, pointer + count * 8))

    def load_bytes(self, pointer, count):
        if pointer < 8 or pointer % 8 or pointer + count > self.memory.data_len(self.store):
            raise IndexError("bad arena byte reference")
        if count == 0:
            return []
        return list(self.memory.read(self.store, pointer, pointer + count))

    def put(self, t, value):
        if t.startswith("&"):
            (table, row), = self.types[type_name(t)].fields
            return self.words([self.put(row, item) for item in value[table]])
        if t.startswith("["):
            if element(t) == "u8":
                return self.put_bytes(value)
            return self.words([self.put(element(t), x) for x in value])
        if t.startswith("?"):
            return 0 if value is None else self.words([self.put(t[1:], value["some"])])
        if t == "bool":
            return int(value)
        if t in RANGES:
            return value if value < 2**63 else value - 2**64
        domain = self.types[t]
        if domain.base:
            return self.put(domain.base, value)
        return self.words([self.put(kind, value[k]) for k, kind in domain.fields])

    def get(self, t, raw):
        if t.startswith("&"):
            domain = self.types[type_name(t)]
            (table, row), = domain.fields
            return {table: [self.get(row, item) for item in self.load(raw, domain.size)]}
        if t.startswith("["):
            d = array_dim(t)
            out_len = int(d) if d.isdigit() else self.lengths.get(d, self.length)
            if element(t) == "u8":
                return self.load_bytes(raw, out_len)
            return [self.get(element(t), x) for x in self.load(raw, out_len)]
        if t.startswith("?"):
            if raw == 0:
                return None
            item, = self.load(raw, 1)
            return {"some": self.get(t[1:], item)}
        if t == "bool":
            if raw not in (0, 1):
                raise IndexError("bad Boolean")
            return bool(raw)
        if t in RANGES:
            return raw % 2**64 if t == "u64" else raw
        domain = self.types[t]
        if domain.base:
            return self.get(domain.base, raw)
        values = self.load(raw, len(domain.fields))
        return {k: self.get(kind, x) for (k, kind), x in zip(domain.fields, values, strict=True)}


def command(args):
    from library_io import load
    pure = load(args.library) if getattr(args, "library", None) else None
    lib = Catalogue.load(args.path, pure=pure, draft=getattr(args, "draft", False))
    image = Image(
        lib,
        args.name,
        keep_checks=getattr(args, "keep_checks", False),
        optimize=getattr(args, "optimize", False),
    )
    report = image.report()
    if args.inputs:
        data = json.loads(read(args.inputs), object_pairs_hook=distinct)
        report["result"] = image.run(data)
        require(image.fn, report["result"] == lib.run(args.name, data), "Core and Wasm disagree", "WASM")
    if args.out:
        with args.out.open("xb") as stream:
            stream.write(image.binary)
    print(json.dumps(report, indent=2))
    return 0
