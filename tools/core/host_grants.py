"""Host capability grant manifests, attenuable handles (`DirHandle`, `RevocableCap`), splittable budgets, WASI WIT, and `.dajpack` bundles."""

from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import re

from templates import RelPath, parse_rel_path, resolve_in_dir_handle
from tree import At, Diagnostic


@dataclass(frozen=True)
class GrantRequest:
    capability: str  # "fs.read" | "fs.write" | "net.https" | "clock" | "gpu"
    scope: str = ""  # e.g., "config/" or "api.example.com"


_GRANT_RE = re.compile(
    r'^\s*grant\s+(fs\.read|fs\.write|net\.https|clock|gpu)(?:\s+"([^"\r\n]+)")?\s*$'
)


def parse_grant_manifest(source: str) -> tuple[tuple[GrantRequest, ...], str]:
    """Extract leading `grant ...` capability requests from an entry module (`language.md` §7.3)."""
    grants: list[GrantRequest] = []
    rest_lines: list[str] = []
    in_header = True
    for line_no, raw in enumerate(source.splitlines(), 1):
        stripped = raw.split("#", 1)[0].strip()
        if in_header and not stripped:
            continue
        if in_header and stripped.startswith("grant "):
            m = _GRANT_RE.match(stripped)
            if not m:
                raise Diagnostic("E-GRANT-SYNTAX", At(line_no, 1), f"invalid grant declaration: {raw.strip()!r}")
            cap, scope = m.group(1), m.group(2) or ""
            if cap in {"fs.read", "fs.write", "net.https"} and not scope:
                raise Diagnostic("E-GRANT-SCOPE", At(line_no, 1), f"{cap} requires an explicit quoted scope")
            if cap in {"clock", "gpu"} and scope:
                raise Diagnostic("E-GRANT-SCOPE", At(line_no, 1), f"{cap} takes no scope string")
            grants.append(GrantRequest(cap, scope))
        else:
            in_header = False
            rest_lines.append(raw)
    return tuple(grants), "\n".join(rest_lines) + ("\n" if rest_lines else "")


class DirHandle:
    """Attenuable, single-owner (`once`) directory capability handle (`language.md` §7.2)."""

    def __init__(self, root: Path, mode: str = "read", *, _revoked_flag: list[bool] | None = None):
        if mode not in {"read", "write"}:
            raise ValueError(f"invalid DirHandle mode {mode!r}")
        self._root = root.resolve()
        self._mode = mode
        self._consumed = False
        self._revoked = _revoked_flag if _revoked_flag is not None else [False]

    @property
    def mode(self) -> str:
        return self._mode

    def _check_live(self):
        if self._revoked[0]:
            raise Diagnostic("E-CAP-REVOKED", At(1, 1), "capability handle was revoked by parent scope")
        if self._consumed:
            raise Diagnostic("E-ONCE-CAP", At(1, 1), "DirHandle is a use-once capability and was already moved/consumed")

    def move(self) -> "DirHandle":
        """Move ownership (`once`): original handle becomes unusable (`E-ONCE-CAP`)."""
        self._check_live()
        self._consumed = True
        return DirHandle(self._root, self._mode, _revoked_flag=self._revoked)

    def read_only(self) -> "DirHandle":
        """Narrow `write` -> `read` (consuming the wider handle). Never widens!"""
        self._check_live()
        self._consumed = True
        return DirHandle(self._root, "read", _revoked_flag=self._revoked)

    def widen_to_write(self):
        """Capabilities can NEVER be widened (`language.md` §7.2)."""
        raise Diagnostic("E-CAP-WIDEN", At(1, 1), "capabilities can be narrowed (read_only, subdir) but never widened")

    def subdir(self, relative: str) -> "DirHandle":
        """Attenuate directory handle to a confined subdirectory, consuming the parent handle."""
        self._check_live()
        rel: RelPath = parse_rel_path(relative.rstrip("/"))
        target = resolve_in_dir_handle(self._root, rel)
        self._consumed = True
        return DirHandle(target, self._mode, _revoked_flag=self._revoked)

    def read_text(self, relative: str) -> str:
        self._check_live()
        rel = parse_rel_path(relative)
        target = resolve_in_dir_handle(self._root, rel)
        return target.read_text(encoding="utf-8")

    def write_text(self, relative: str, content: str):
        self._check_live()
        if self._mode != "write":
            raise Diagnostic("E-CAP-DENIED", At(1, 1), "Dir[read] handle forbids writes")
        rel = parse_rel_path(relative)
        target = resolve_in_dir_handle(self._root, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))


class Revoker:
    def __init__(self, flag: list[bool]):
        self._flag = flag

    def revoke(self):
        self._flag[0] = True


def make_revocable_dir(handle: DirHandle) -> tuple[DirHandle, Revoker]:
    """Wrap a `DirHandle` in `Revocable[Dir]` returning `(delegated_handle, parent_revoker)`."""
    handle._check_live()
    handle._consumed = True
    shared_flag = [False]
    return DirHandle(handle._root, handle._mode, _revoked_flag=shared_flag), Revoker(shared_flag)


class BudgetTrap(Exception):
    def __init__(self, resource: str, requested: int, remaining: int):
        self.resource = resource
        self.requested = requested
        self.remaining = remaining
        super().__init__(f"{resource} budget exhausted (requested {requested}, remaining {remaining})")


@dataclass
class ResourceBudget:
    """Splittable capability resource budgets (`Alloc`, `Fuel`, `Gpu`, `Spawn`, `language.md` §7.4)."""

    alloc_bytes: int
    fuel: int
    gpu_bytes: int = 0
    gpu_dispatches: int = 0
    spawn_slots: int = 0
    used_alloc: int = field(default=0, init=False)
    used_fuel: int = field(default=0, init=False)
    used_gpu_bytes: int = field(default=0, init=False)
    used_gpu_dispatches: int = field(default=0, init=False)

    def charge_alloc(self, n_bytes: int):
        rem = self.alloc_bytes - self.used_alloc
        if n_bytes > rem:
            raise BudgetTrap("Alloc", n_bytes, rem)
        self.used_alloc += n_bytes

    def charge_fuel(self, steps: int):
        rem = self.fuel - self.used_fuel
        if steps > rem:
            raise BudgetTrap("Fuel", steps, rem)
        self.used_fuel += steps

    def charge_gpu(self, buf_bytes: int, dispatches: int = 1):
        rem_b = self.gpu_bytes - self.used_gpu_bytes
        rem_d = self.gpu_dispatches - self.used_gpu_dispatches
        if buf_bytes > rem_b:
            raise BudgetTrap("Gpu.bytes", buf_bytes, rem_b)
        if dispatches > rem_d:
            raise BudgetTrap("Gpu.dispatches", dispatches, rem_d)
        self.used_gpu_bytes += buf_bytes
        self.used_gpu_dispatches += dispatches

    def split(self, *, alloc_bytes: int, fuel: int, gpu_bytes: int = 0,
              gpu_dispatches: int = 0, spawn_slots: int = 0) -> "ResourceBudget":
        """Carve a child task budget out of this parent budget; child can never amplify parent resources!"""
        self.charge_alloc(alloc_bytes)
        self.charge_fuel(fuel)
        if gpu_bytes or gpu_dispatches:
            self.charge_gpu(gpu_bytes, gpu_dispatches)
        if spawn_slots + 1 > self.spawn_slots:
            raise BudgetTrap("Spawn", spawn_slots + 1, self.spawn_slots)
        self.spawn_slots -= (spawn_slots + 1)
        return ResourceBudget(alloc_bytes, fuel, gpu_bytes, gpu_dispatches, spawn_slots)


def run_isolated_subtask(parent_budget: ResourceBudget, child_quota: dict, fn) -> dict:
    """Run a child task in its own region; on BudgetTrap, reclaim region wholesale and return checked trap outcome!"""
    child_budget = parent_budget.split(**child_quota)
    try:
        val = fn(child_budget)
        # Reclaim unused fuel/alloc back to parent on clean exit
        unused_alloc = child_budget.alloc_bytes - child_budget.used_alloc
        unused_fuel = child_budget.fuel - child_budget.used_fuel
        parent_budget.used_alloc -= unused_alloc
        parent_budget.used_fuel -= unused_fuel
        parent_budget.spawn_slots += 1
        return {"status": "ok", "value": val, "region_reclaimed_bytes": child_budget.used_alloc}
    except BudgetTrap as trap:
        # Task unwinds safely: its entire region (`child_budget.alloc_bytes` carved from parent) is reclaimed wholesale!
        reclaimed = child_budget.used_alloc
        parent_budget.used_alloc -= child_budget.alloc_bytes
        parent_budget.spawn_slots += 1
        return {
            "status": "trapped",
            "trap": trap.resource,
            "requested": trap.requested,
            "remaining": trap.remaining,
            "region_reclaimed_bytes": reclaimed,
        }


def enforce_host_grants(requested: tuple[GrantRequest, ...], host_approved: set[tuple[str, str]]) -> dict:
    """Verify every requested capability grant is approved by the host runner before entry."""
    denied = [
        {"capability": g.capability, "scope": g.scope}
        for g in requested
        if (g.capability, g.scope) not in host_approved
    ]
    if denied:
        raise Diagnostic(
            "E-GRANT-DENIED",
            At(1, 1),
            f"host denied capability grant(s): {denied}",
        )
    return {
        "granted": [{"capability": g.capability, "scope": g.scope} for g in requested],
        "pure_compute_only": len(requested) == 0,
    }


def emit_wasi_wit(package_name: str, grants: tuple[GrantRequest, ...], exports: list[tuple[str, list[tuple[str, str]], str]]) -> str:
    """Emit a standard WASI component-model WIT world matching exact capability grants and verified exports."""
    wit_type = {"bool": "bool", "u8": "u8", "u32": "u32", "i32": "s32", "u64": "u64"}
    imports: list[str] = []
    seen_imp: set[str] = set()
    for g in grants:
        imp = {
            "fs.read": "import wasi:filesystem/types@0.2.0; // read-only handle",
            "fs.write": "import wasi:filesystem/types@0.2.0; // read-write handle",
            "net.https": f"import wasi:http/outgoing-handler@0.2.0; // host={g.scope}",
            "clock": "import wasi:clocks/monotonic-clock@0.2.0;",
            "gpu": "import wasi:webgpu/webgpu@0.1.0;",
        }[g.capability]
        if imp not in seen_imp:
            seen_imp.add(imp)
            imports.append(f"  {imp}")

    exp_lines = []
    for fn_name, params, res_t in exports:
        p_s = ", ".join(f"{k.replace('_', '-')}: {wit_type.get(t, 'u64')}" for k, t in params)
        r_s = wit_type.get(res_t, "u64")
        exp_lines.append(f"  export {fn_name.replace('_', '-')}: func({p_s}) -> {r_s};")

    body = "\n".join(imports + exp_lines)
    return f"package daj:{package_name}@0.1.0;\n\nworld {package_name}-world {{\n{body}\n}}\n"


def build_dajpack(package_name: str, wasm_binary: bytes, grants: tuple[GrantRequest, ...], wit_text: str) -> bytes:
    """Build a hermetic, reproducible `.dajpack` bundle (bit-identical across repeated builds)."""
    manifest = {
        "format": "dajpack.v1",
        "package": package_name,
        "grants": [{"capability": g.capability, "scope": g.scope} for g in grants],
        "wit": wit_text,
        "wasm_sha256": sha256(wasm_binary).hexdigest(),
        "wasm_hex": wasm_binary.hex(),
    }
    return (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
