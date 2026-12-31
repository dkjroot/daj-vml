"""Build and run trusted local DAJ Wasm bundles.

Only the builder imports the compiler. The host validates the companion Wasm
checksum, refuses imports and mediates explicit file arguments and results.
The manifest is local configuration, not a signature or proof of provenance.
Use an operator-controlled directory without concurrent changes to its layout.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
from typing import Any


PACKAGE_FORMAT = "daj-wasm-package-v1"
DEFAULT_PKG_FUEL = 100_000_000
DEFAULT_MAX_MEM_PAGES = 16384
DEFAULT_MAX_IO_BYTES = 1_048_576

_WIN_RESERVED_DEVICES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

_TRAPS = ("WASM", "PRECONDITION", "BOUNDS", "DIV_ZERO", "OVERFLOW", "FUEL", "TRAP_CHECK")


class HostCapabilityError(ValueError):
    """Structured capability-jail or package-integrity violation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _is_reparse_or_symlink(p: Path) -> bool:
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(file_attrs & reparse_flag)


def validate_jailed_path(jail_root: Path, rel_path: str) -> Path:
    """Validate `rel_path` strictly inside `jail_root`, matching `layer0/fs.spec.daj::fs_path_is_safe`."""
    if not isinstance(rel_path, str):
        raise HostCapabilityError("PATH_ESCAPED", "path must be a UTF-8 string")
    raw = rel_path.encode("utf-8")
    if len(raw) == 0 or len(raw) > 128:
        raise HostCapabilityError("PATH_ESCAPED", "path length must be 1..128 bytes")
    if raw[0] in (47, 92):
        raise HostCapabilityError("PATH_ESCAPED", "absolute or root-anchored paths are forbidden")
    for idx, b in enumerate(raw):
        if b < 32 or b == 127 or b == 58 or b == 92:
            raise HostCapabilityError("PATH_ESCAPED", "control bytes, ':' and '\\' are forbidden in DAJ paths")
        if b == 46 and idx + 1 < len(raw) and raw[idx + 1] == 46:
            raise HostCapabilityError("PATH_ESCAPED", "'..' traversal is forbidden in DAJ paths")
    if rel_path == ".":
        raise HostCapabilityError("PATH_ESCAPED", "'.' is not a regular file path")

    parts = rel_path.split("/")
    for seg in parts:
        if not seg or seg.endswith((".", " ")):
            raise HostCapabilityError("PATH_ESCAPED", f"disallowed path segment {seg!r}")
        stem = seg.split(".", 1)[0].rstrip().upper()
        if stem in _WIN_RESERVED_DEVICES or (hasattr(os.path, "isreserved") and os.path.isreserved(seg)):
            raise HostCapabilityError("PATH_ESCAPED", f"reserved device name {seg!r} is forbidden")

    if not jail_root.is_dir() or _is_reparse_or_symlink(jail_root):
        raise HostCapabilityError("IO_FAULT", "grant jail root must be an existing non-symlink directory")
    real_root = jail_root.resolve(strict=True)

    cur = real_root
    for seg in parts:
        cur = cur / seg
        if _is_reparse_or_symlink(cur):
            raise HostCapabilityError("PATH_ESCAPED", f"symlink or reparse point rejected: {seg!r}")

    resolved_parent = cur.parent.resolve(strict=False)
    if not resolved_parent.is_relative_to(real_root):
        raise HostCapabilityError("PATH_ESCAPED", "resolved path escapes granted directory")
    return cur


@dataclass(frozen=True)
class GrantSpec:
    cap: str
    scope: str = ""


class CapJailHost:
    """File capabilities shared by all inputs and the optional output."""

    def __init__(
        self,
        grants: list[GrantSpec],
        *,
        base_dir: Path,
        max_io_bytes: int = DEFAULT_MAX_IO_BYTES,
    ) -> None:
        if max_io_bytes < 0 or max_io_bytes > 67_108_864:
            raise ValueError("max_io_bytes must be within 0..67108864")
        self.grants = tuple(grants)
        if _is_reparse_or_symlink(base_dir) or not base_dir.is_dir():
            raise HostCapabilityError("IO_FAULT", "expected an existing regular directory")
        self.base_dir = base_dir.resolve(strict=True)
        self.quota_left = max_io_bytes

    def _resolve_fs_target(self, cap_name: str, rel_path: str) -> Path:
        scopes = {g.scope for g in self.grants if g.cap == cap_name}
        if not scopes:
            raise HostCapabilityError("PERMISSION_DENIED", f"missing required grant '{cap_name}'")
        target = validate_jailed_path(self.base_dir, rel_path)
        for scope in scopes:
            if scope == "." or (scope and rel_path.startswith(scope + "/")):
                return target
        raise HostCapabilityError("PERMISSION_DENIED", "requested file is outside the declared scope")

    def fs_read_bytes(self, rel_path: str) -> bytes:
        target = self._resolve_fs_target("fs.read", rel_path)
        if not target.is_file():
            raise HostCapabilityError("NOT_FOUND", f"file not found: {rel_path}")
        st = target.stat()
        if st.st_size > self.quota_left:
            raise HostCapabilityError("QUOTA_EXCEEDED", f"read of {st.st_size} B exceeds remaining quota {self.quota_left} B")
        with target.open("rb") as stream:
            data = stream.read(self.quota_left + 1)
        if len(data) > self.quota_left:
            raise HostCapabilityError("QUOTA_EXCEEDED", "concurrent file growth exceeded I/O quota")
        self.quota_left -= len(data)
        return data

    def fs_write_atomic(self, rel_path: str, payload: bytes) -> int:
        if not isinstance(payload, (bytes, bytearray)):
            raise TypeError("payload must be bytes")
        target = self._resolve_fs_target("fs.write", rel_path)
        if len(payload) > self.quota_left:
            raise HostCapabilityError("QUOTA_EXCEEDED", f"write of {len(payload)} B exceeds remaining quota {self.quota_left} B")
        if not target.parent.is_dir():
            raise HostCapabilityError("NOT_FOUND", f"parent directory does not exist for {rel_path}")
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".daj_tmp_", delete=False) as tf:
                tmp_path = Path(tf.name)
                tf.write(payload)
                tf.flush()
                os.fsync(tf.fileno())
            if _is_reparse_or_symlink(target):
                raise HostCapabilityError("PATH_ESCAPED", "refusing to overwrite symlink/reparse point")
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        self.quota_left -= len(payload)
        return len(payload)


class _StandaloneArena:
    """Zero-compiler-dependency linear-memory marshaler for `.dajpkg.json` ABI descriptors."""

    def __init__(self, module: wasmtime.Module, engine: wasmtime.Engine, abi: dict[str, Any], fuel: int, max_pages: int) -> None:
        import wasmtime

        self.abi = abi
        self.types: dict[str, dict[str, Any]] = abi["types"]
        self.store = wasmtime.Store(engine)
        self.store.set_limits(memory_size=max_pages * 65536, memories=1, instances=1)
        self.store.set_fuel(fuel)
        self.instance = wasmtime.Instance(self.store, module, [])
        self.exports = self.instance.exports(self.store)
        self.memory: wasmtime.Memory = self.exports["memory"]

    def _alloc_words(self, n_words: int) -> int:
        return int(self.exports["alloc"](self.store, max(1, n_words)))

    def _store_words(self, words: list[int]) -> int:
        if not words:
            return 8
        ptr = self._alloc_words(len(words))
        packed = struct.pack(f"<{len(words)}q", *words)
        self.memory.write(self.store, packed, ptr)
        return ptr

    def _load_words(self, ptr: int, count: int) -> tuple[int, ...]:
        mem_len = self.memory.data_len(self.store)
        if ptr < 8 or ptr % 8 != 0 or ptr + count * 8 > mem_len:
            raise HostCapabilityError("WASM_ABI", "bad arena word pointer from Wasm")
        raw = bytes(self.memory.read(self.store, ptr, ptr + count * 8))
        return struct.unpack(f"<{count}q", raw)

    def put(self, kind: str, val: Any) -> int:
        if kind == "bool":
            if not isinstance(val, bool):
                raise HostCapabilityError("INPUT", f"expected bool, got {type(val).__name__}")
            return 1 if val else 0
        if kind in ("u8", "u32", "i32", "u64"):
            if isinstance(val, bool) or not isinstance(val, int):
                raise HostCapabilityError("INPUT", f"expected int for {kind}")
            bounds = {
                "u8": (0, 255),
                "u32": (0, 4_294_967_295),
                "i32": (-2_147_483_648, 2_147_483_647),
                "u64": (0, 18_446_744_073_709_551_615),
            }[kind]
            if not (bounds[0] <= val <= bounds[1]):
                raise HostCapabilityError("INPUT", f"value {val} out of range for {kind}")
            return val if val < 2**63 else val - 2**64
        if kind.startswith("["):
            close = kind.index("]")
            cap = int(kind[1:close])
            elem = kind[close + 1 :]
            if elem == "u8":
                if isinstance(val, (bytes, bytearray)):
                    b_arr = bytes(val)
                elif isinstance(val, list) and all(type(x) is int and 0 <= x <= 255 for x in val):
                    b_arr = bytes(val)
                else:
                    raise HostCapabilityError("INPUT", "expected byte list or bytes for [K]u8")
                if len(b_arr) != cap:
                    raise HostCapabilityError("INPUT", f"expected {cap} bytes, got {len(b_arr)}")
                ptr = int(self.exports["alloc_bytes"](self.store, cap))
                if cap > 0:
                    self.memory.write(self.store, b_arr, ptr)
                return ptr
            if not isinstance(val, list) or len(val) != cap:
                raise HostCapabilityError("INPUT", f"expected list of length {cap} for {kind}")
            return self._store_words([self.put(elem, item) for item in val])

        td = self.types[kind]
        tk = td["kind"]
        if tk == "scalar_nom":
            return self.put(td["base"], val)
        if tk == "buf":
            cap = int(td["capacity"])
            elem = td["elem"]
            if elem == "u8" and isinstance(val, (bytes, bytearray)):
                items_b = bytes(val)
                if len(items_b) > cap:
                    raise HostCapabilityError("INPUT", f"buffer bytes {len(items_b)} exceed {kind}[{cap}]")
                padded = items_b + (b"\x00" * (cap - len(items_b)))
                data_ptr = self.put(f"[{cap}]u8", padded)
                return self._store_words([len(items_b), data_ptr])
            if isinstance(val, dict) and "used" in val and "data" in val:
                if self.put("u32", val["used"]) > cap:
                    raise HostCapabilityError("INPUT", "buffer length exceeds capacity")
                return self._store_words([self.put("u32", val["used"]), self.put(f"[{cap}]{elem}", val["data"])])
            if isinstance(val, list) and len(val) <= cap:
                pad_v = 0 if elem in ("u8", "u32", "i32", "u64") else False
                padded_l = list(val) + [pad_v] * (cap - len(val))
                return self._store_words([len(val), self.put(f"[{cap}]{elem}", padded_l)])
            raise HostCapabilityError("INPUT", f"invalid input for buf {kind}")
        if tk == "record":
            if not isinstance(val, dict) or set(val) != {name for name, _ in td["fields"]}:
                raise HostCapabilityError("INPUT", f"expected object for record {kind}")
            return self._store_words([self.put(ft, val[fn]) for fn, ft in td["fields"]])
        raise HostCapabilityError("INPUT", f"unsupported input type {kind}")

    def get(self, kind: str, raw: int) -> Any:
        if kind == "bool":
            if raw not in (0, 1):
                raise HostCapabilityError("WASM_ABI", "invalid boolean word")
            return bool(raw)
        if kind == "u64":
            return raw % (2**64)
        if kind in ("u8", "u32", "i32"):
            return int(raw)
        if kind.startswith("["):
            close = kind.index("]")
            cap = int(kind[1:close])
            elem = kind[close + 1 :]
            if elem == "u8":
                mem_len = self.memory.data_len(self.store)
                if raw < 8 or raw % 8 != 0 or raw + cap > mem_len:
                    raise HostCapabilityError("WASM_ABI", "bad byte slice pointer")
                return list(self.memory.read(self.store, raw, raw + cap))
            return [self.get(elem, w) for w in self._load_words(raw, cap)]

        td = self.types[kind]
        tk = td["kind"]
        if tk == "scalar_nom":
            return self.get(td["base"], raw)
        if tk == "buf":
            used, data_ptr = self._load_words(raw, 2)
            cap = int(td["capacity"])
            elem = td["elem"]
            if used < 0 or used > cap:
                raise HostCapabilityError("WASM_ABI", f"buf used={used} exceeds capacity {cap}")
            if elem == "u8":
                mem_len = self.memory.data_len(self.store)
                if data_ptr < 8 or data_ptr % 8 != 0 or data_ptr + used > mem_len:
                    raise HostCapabilityError("WASM_ABI", "bad buf data pointer")
                return list(self.memory.read(self.store, data_ptr, data_ptr + used))
            full_items = self.get(f"[{cap}]{elem}", data_ptr)
            return full_items[:used]
        if tk == "record":
            fields = td["fields"]
            words = self._load_words(raw, len(fields))
            return {fn: self.get(ft, w) for (fn, ft), w in zip(fields, words, strict=True)}
        if tk == "adt":
            total_w = int(td["total_words"])
            words = self._load_words(raw, total_w)
            v_idx = int(words[0])
            variants = td["variants"]
            if v_idx < 0 or v_idx >= len(variants):
                raise HostCapabilityError("WASM_ABI", f"invalid ADT variant tag {v_idx}")
            v_info = variants[v_idx]
            if not v_info["fields"]:
                return {"variant": v_info["name"]}
            w_off = int(v_info["word_offset"])
            return {
                "variant": v_info["name"],
                "fields": {
                    fn: self.get(ft, words[w_off + i])
                    for i, (fn, ft) in enumerate(v_info["fields"])
                },
            }
        if tk == "outcome":
            is_err, ok_w, err_w = self._load_words(raw, 3)
            if is_err not in (0, 1):
                raise HostCapabilityError("WASM_ABI", "invalid outcome flag")
            if is_err == 0:
                return {"ok": self.get(td["ok_type"], ok_w)}
            return {"err": self.get(td["err_type"], err_w)}
        raise HostCapabilityError("WASM_ABI", f"unsupported output type {kind}")


def package_daj_wasm(
    entry_path: Path,
    entry_fn: str,
    pkg_out: Path,
    *,
    cache_dir: Path | None = None,
    fuel: int = DEFAULT_PKG_FUEL,
    max_io_bytes: int = DEFAULT_MAX_IO_BYTES,
) -> dict[str, Any]:
    """Compile `entry_path::entry_fn` via Stage-2 DAJ Wasm and emit `<stem>.wasm` + `<pkg_out>`."""
    from canonical_wasm import CanonicalWasmCompiler, resolve_module_dag_sources
    from domain_library import Catalogue
    from parser import parse
    from selfhost_bootstrap import compile_project_with_stage2

    if not pkg_out.name.endswith(".dajpkg.json") or ".." in pkg_out.name or pkg_out.name == ".dajpkg.json":
        raise HostCapabilityError("OUTPUT", "expected NAME.dajpkg.json")
    wasm_filename = pkg_out.name.removesuffix(".dajpkg.json") + ".wasm"
    wasm_out = pkg_out.parent / wasm_filename
    if pkg_out.exists() or wasm_out.exists():
        raise FileExistsError(str(pkg_out))
    if not 0 < fuel <= 2**64 - 1 or not 0 <= max_io_bytes <= 67_108_864:
        raise HostCapabilityError("BUDGET", "invalid execution budget")

    dag = resolve_module_dag_sources(entry_path)
    cat = Catalogue.load(entry_path, cache_dir=cache_dir)
    fn = cat.functions[entry_fn]
    if fn.pre:
        raise HostCapabilityError("ABI", "expose a total entry function that validates its inputs")
    grants = []
    buf_decls = {}
    for _, path, src in dag:
        for item in parse(src, fragment="module", domain=True).children:
            if item.tag == "grant" and path == entry_path.resolve():
                scope = item.children[0].value if item.children else ""
                grants.append({"cap": item.value, "scope": scope})
            elif item.tag == "buf_decl":
                buf_decls[item.value] = (int(item.children[0].value), item.children[1].value)

    # All conditions on external values must be enforced by the standalone decoder.
    def check_input(kind):
        if kind.startswith("["):
            check_input(kind.split("]", 1)[1])
        elif kind in buf_decls:
            check_input(buf_decls[kind][1])
        elif kind not in {"u8", "u32", "i32", "u64", "bool"}:
            dom = cat.types[kind]
            if dom.errors or dom.rule.op != "bool" or dom.rule.value != "true":
                raise HostCapabilityError("ABI", f"cannot validate external values of {kind}")
            if dom.base:
                check_input(dom.base)
            for _, field_kind in dom.fields:
                check_input(field_kind)

    for _, kind in fn.params:
        check_input(kind)
    with tempfile.TemporaryDirectory() as tmp:
        compiled = Path(tmp) / "module.wasm"
        comp_rep = compile_project_with_stage2(entry_path, entry_fn, cache_dir=cache_dir, wasm_out=compiled)
        if not comp_rep["ok"]:
            raise HostCapabilityError("COMPILE", str(comp_rep["error"]))
        if not comp_rep["matches_python_canonical_bit_for_bit"]:
            raise HostCapabilityError("PARITY", "Stage 2 output differs from canonical Wasm")
        wasm_bytes = compiled.read_bytes()
    if dag != resolve_module_dag_sources(entry_path):
        raise HostCapabilityError("COMPILE", "source changed while packaging")

    can_comp = CanonicalWasmCompiler([src for _, _, src in dag])
    sig = can_comp.fns[entry_fn]
    abi_types: dict[str, Any] = {}
    for tname, tdesc in can_comp.types.items():
        if tdesc.kind == "prim":
            continue
        if tname in buf_decls:
            bcap, belem = buf_decls[tname]
            abi_types[tname] = {"kind": "buf", "capacity": bcap, "elem": belem}
        elif tdesc.kind == "scalar_nom":
            abi_types[tname] = {"kind": "scalar_nom", "base": tdesc.elem_type}
        elif tdesc.kind == "record":
            abi_types[tname] = {"kind": "record", "fields": [[fn, ft] for fn, ft in tdesc.fields]}
        elif tdesc.kind == "adt":
            abi_types[tname] = {
                "kind": "adt",
                "total_words": tdesc.total_words,
                "variants": [
                    {"name": vn, "word_offset": wo, "fields": [[fn, ft] for fn, ft in vf]}
                    for vn, wo, vf in tdesc.variants
                ],
            }

    ret_abi_type = sig.ret_type
    if sig.err_type:
        ret_abi_type = f"Outcome__{sig.ret_type}__{sig.err_type}"
        abi_types[ret_abi_type] = {
            "kind": "outcome",
            "ok_type": sig.ret_type,
            "err_type": sig.err_type,
        }

    manifest = {
        "format": PACKAGE_FORMAT,
        "wasm_file": wasm_filename,
        "wasm_sha256": sha256(wasm_bytes).hexdigest(),
        "wasm_size_bytes": len(wasm_bytes),
        "linker": comp_rep["linker"],
        "compiler_stage2_sha256": comp_rep["compiler_stage2_sha256"],
        "matches_python_canonical_bit_for_bit": comp_rep["matches_python_canonical_bit_for_bit"],
        "entry_function": entry_fn,
        "modules_linked": comp_rep["modules_linked"],
        "grants": grants,
        "budgets": {
            "fuel": fuel,
            "max_memory_pages": DEFAULT_MAX_MEM_PAGES,
            "max_io_bytes": max_io_bytes,
        },
        "abi": {
            "params": [[pn, pt] for pn, pt in sig.params],
            "result": ret_abi_type,
            "types": abi_types,
        },
    }
    pkg_out.parent.mkdir(parents=True, exist_ok=True)
    with wasm_out.open("xb") as stream:
        stream.write(wasm_bytes)
    try:
        with pkg_out.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(manifest, stream, indent=2)
            stream.write("\n")
    except OSError:
        wasm_out.unlink()
        raise
    return manifest


def run_daj_package(
    pkg_path: Path,
    inputs: dict[str, Any] | None = None,
    *,
    base_dir: Path | None = None,
    file_inputs: dict[str, str] | None = None,
    write_output_to: str | None = None,
) -> dict[str, Any]:
    """Execute a packaged `.dajpkg.json` bundle inside Wasmtime with strict `CapJailHost` enforcement."""
    import wasmtime

    manifest = json.loads(pkg_path.read_text(encoding="utf-8"))
    if manifest.get("format") != PACKAGE_FORMAT:
        raise HostCapabilityError("BAD_MANIFEST", f"unsupported package format {manifest.get('format')!r}")

    wasm_name = manifest["wasm_file"]
    if "/" in wasm_name or "\\" in wasm_name or ".." in wasm_name or ":" in wasm_name:
        raise HostCapabilityError("BAD_MANIFEST", "wasm_file must be a plain basename")
    wasm_path = pkg_path.parent / wasm_name
    if _is_reparse_or_symlink(wasm_path) or not wasm_path.is_file() or not wasm_name.endswith(".wasm"):
        raise HostCapabilityError("BAD_MANIFEST", "expected an adjacent regular Wasm file")
    wasm_bytes = wasm_path.read_bytes()
    if len(wasm_bytes) != int(manifest["wasm_size_bytes"]):
        raise HostCapabilityError("INTEGRITY_MISMATCH", "wasm file size does not match manifest")
    actual_sha = sha256(wasm_bytes).hexdigest()
    if not hmac.compare_digest(actual_sha, str(manifest["wasm_sha256"])):
        raise HostCapabilityError("INTEGRITY_MISMATCH", "wasm SHA-256 does not match manifest")

    budgets = manifest["budgets"]
    fuel = int(budgets["fuel"])
    max_pages = int(budgets["max_memory_pages"])
    max_io = int(budgets["max_io_bytes"])
    if not 0 < fuel <= 2**64 - 1 or max_pages <= 0 or max_pages > DEFAULT_MAX_MEM_PAGES:
        raise HostCapabilityError("BAD_MANIFEST", "invalid manifest execution budgets")

    if (file_inputs or write_output_to is not None) and base_dir is None:
        raise HostCapabilityError("PERMISSION_DENIED", "file I/O requires an explicit --jail-dir")
    grants = [GrantSpec(g["cap"], g.get("scope", "")) for g in manifest.get("grants", [])]
    jail = CapJailHost(grants, base_dir=base_dir or pkg_path.parent, max_io_bytes=max_io)

    cfg = wasmtime.Config()
    cfg.consume_fuel = True
    engine = wasmtime.Engine(cfg)
    wasmtime.Module.validate(engine, wasm_bytes)
    mod = wasmtime.Module(engine, wasm_bytes)
    if len(mod.imports) != 0:
        raise HostCapabilityError("IMPORTS_FORBIDDEN", "DAJ Wasm package must have zero host imports")

    abi = manifest["abi"]
    params = {pn for pn, _ in abi["params"]}
    resolved_inputs = dict(inputs or {})
    files = file_inputs or {}
    if set(files) & set(resolved_inputs) or set(files) | set(resolved_inputs) != params:
        raise HostCapabilityError("INPUT", "supply each named parameter exactly once")
    for name, path in files.items():
        resolved_inputs[name] = jail.fs_read_bytes(path)
    try:
        arena = _StandaloneArena(mod, engine, abi, fuel, max_pages)
        arg_words = [arena.put(pt, resolved_inputs[pn]) for pn, pt in abi["params"]]
        raw_res = int(arena.exports["run"](arena.store, *arg_words))
    except wasmtime.Trap as exc:
        if exc.trap_code == wasmtime.TrapCode.OUT_OF_FUEL:
            raise HostCapabilityError("FUEL", "Wasm instruction budget exhausted") from exc
        trap_code = int(arena.exports["trap"].value(arena.store)) if "arena" in locals() else 0
        label = _TRAPS[trap_code] if 0 < trap_code < len(_TRAPS) else "WASM"
        raise HostCapabilityError(label, f"Wasm execution trapped ({label})") from exc

    decoded = arena.get(abi["result"], raw_res)
    used = int(arena.exports["arena_used"](arena.store))
    if write_output_to is not None:
        kind = abi["result"]
        payload_v = decoded
        if abi["types"].get(kind, {}).get("kind") == "outcome":
            if "err" in decoded:
                raise HostCapabilityError("DAJ_ERROR", f"no output written: {decoded['err']}")
            kind = abi["types"][kind]["ok_type"]
            payload_v = decoded["ok"]
        desc = abi["types"].get(kind, {})
        if (kind.startswith("[") and kind.endswith("]u8")) or (desc.get("kind") == "buf" and desc["elem"] == "u8"):
            out_bytes = bytes(payload_v)
        else:
            out_bytes = (json.dumps(decoded) + "\n").encode("utf-8")
        jail.fs_write_atomic(write_output_to, out_bytes)

    return {
        "ok": True,
        "entry_function": manifest["entry_function"],
        "wasm_sha256": actual_sha,
        "result": decoded,
        "arena_used_bytes": used,
        "io_quota_remaining_bytes": jail.quota_left,
    }


def add_run_arguments(run_pkg):
    run_pkg.add_argument("package", type=Path)
    run_pkg.add_argument("--inputs", type=Path, help="JSON object with arguments")
    run_pkg.add_argument("--jail-dir", type=Path, help="explicit root required for file I/O")
    run_pkg.add_argument("--file-input", action="append", metavar="PARAM=PATH")
    run_pkg.add_argument("--write-out", help="relative file to receive the result")
    run_pkg.add_argument("--json", action="store_true")


def command(args) -> int:
    import wasmtime

    try:
        return _command(args)
    except (HostCapabilityError, wasmtime.WasmtimeError, wasmtime.Trap) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _command(args) -> int:
    if args.command == "package":
        rep = package_daj_wasm(
            args.path,
            args.entry,
            args.out,
            cache_dir=getattr(args, "cache_dir", None),
            fuel=getattr(args, "fuel", DEFAULT_PKG_FUEL),
            max_io_bytes=getattr(args, "max_io_bytes", DEFAULT_MAX_IO_BYTES),
        )
        if getattr(args, "json", False):
            print(json.dumps(rep, indent=2))
        else:
            print(
                f"PACKAGED {args.path}::{args.entry} -> {args.out} + {rep['wasm_file']} "
                f"({rep['wasm_size_bytes']} B, sha256={rep['wasm_sha256'][:16]}, grants={len(rep['grants'])})."
            )
        return 0

    if args.command == "run-pkg":
        inp_dict = json.loads(args.inputs.read_text(encoding="utf-8")) if getattr(args, "inputs", None) else {}
        file_map: dict[str, str] = {}
        for item in getattr(args, "file_input", []) or []:
            k, sep, v = item.partition("=")
            if not sep:
                raise ValueError("--file-input must have shape param=rel/path")
            if k in file_map:
                raise HostCapabilityError("INPUT", "duplicate file parameter")
            file_map[k] = v
        rep = run_daj_package(
            args.package,
            inp_dict,
            base_dir=getattr(args, "jail_dir", None),
            file_inputs=file_map or None,
            write_output_to=getattr(args, "write_out", None),
        )
        if getattr(args, "json", False):
            print(json.dumps(rep, indent=2))
        else:
            print(json.dumps(rep["result"]))
        return 0

    raise ValueError(f"unsupported package command {args.command}")


if __name__ == "__main__":
    import argparse

    cli = argparse.ArgumentParser(description="Execute a trusted local DAJ Wasm package.")
    add_run_arguments(cli)
    cli.set_defaults(command="run-pkg")
    try:
        sys.exit(command(cli.parse_args()))
    except (OSError, ValueError, KeyError, TypeError, IndexError, ImportError) as exc:
        cli.error(str(exc))
