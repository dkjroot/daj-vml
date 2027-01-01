"""Hardened, DB-agnostic Layer 0 host capability shims (`tools/core/layer0/*.spec.daj`).

Security & zero-weakness rules:
  1. Every OS capability accessible to DAJ code MUST match a verified `.spec.daj` contract
     (`fs.spec.daj`, `net.spec.daj`, `solver.spec.daj`, `cli.spec.daj`) — zero vendor DBs
     or SQLite hard-coded in Layer 0.
  2. Capability handles can ONLY be minted for a compiled `Catalogue` that explicitly
     declares the matching top-level `grant` (`fs.read`, `fs.write`, `net.https`).
  3. Filesystem operations are handle-relative to a canonicalized directory root and reject
     absolute paths, `..` traversal, `.` segments, backslashes, Windows drive colons / NTFS
     ADS (`:`), NUL/control bytes, Windows reserved device names, and symlinks / Windows
     reparse points at every path component.
  4. Zero OS command-interpreter invocation, explicit byte quotas
     on every capability handle, and instant cascading revocation on `revoke()`.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import os
from pathlib import Path
import secrets
import stat
from typing import Callable

from domain_library import Catalogue
from one_wasm import Image


LAYER0_DIR = Path(__file__).resolve().parent / "layer0"

_WINDOWS_RESERVED_DEVICES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})

MAX_FS_BUF_BYTES = 4096
MAX_FS_PATH_BYTES = 128
MAX_NET_FRAME_BYTES = 2048
MAX_SMT_BUF_BYTES = 2048
MAX_CLI_BUF_BYTES = 1024
_O_BINARY = getattr(os, "O_BINARY", 0)


class Layer0SecurityError(Exception):
    """Raised when a host capability request violates grant gating or handle revocation."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = message


def make_daj_buf(raw_bytes: bytes, capacity: int) -> dict:
    """Pack Python `bytes` into a DAJ `buf Name[Cap] of u8` value (`{used, data}`)."""
    if len(raw_bytes) > capacity:
        raise ValueError(f"byte payload ({len(raw_bytes)}) exceeds buf capacity {capacity}")
    return {
        "used": len(raw_bytes),
        "data": list(raw_bytes) + [0] * (capacity - len(raw_bytes)),
    }


def extract_daj_buf(buf_val: dict, capacity: int) -> bytes:
    """Extract active `0..used` bytes from a DAJ `buf Name[Cap] of u8` value."""
    used = int(buf_val["used"])
    if not (0 <= used <= capacity):
        raise ValueError(f"corrupt DAJ buf.used={used} outside 0..{capacity}")
    data = buf_val["data"]
    if len(data) != capacity:
        raise ValueError(f"corrupt DAJ buf.data length={len(data)}, expected {capacity}")
    return bytes(int(b) & 0xFF for b in data[:used])


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    win_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(win_attrs & reparse_flag)


def validate_and_resolve_relpath(root_real: Path, rel_bytes: bytes) -> tuple[Path | None, str | None]:
    """Validate relative path bytes against `fs.spec.daj` rules and resolve safely under `root_real`.

    Returns `(resolved_target, None)` on success or `(None, fs_error_variant)` on rejection.
    """
    if not (1 <= len(rel_bytes) <= MAX_FS_PATH_BYTES):
        return None, "path_escaped"
    if rel_bytes[0] in (47, 92):  # '/' or '\'
        return None, "path_escaped"
    for idx, b in enumerate(rel_bytes):
        if b < 32 or b == 127 or b == 58 or b == 92:  # control, DEL, ':', '\'
            return None, "path_escaped"
        if b == 46 and idx + 1 < len(rel_bytes) and rel_bytes[idx + 1] == 46:
            return None, "path_escaped"
    if len(rel_bytes) == 1 and rel_bytes[0] == 46:
        return None, "path_escaped"
    try:
        rel_str = rel_bytes.decode("ascii")
    except UnicodeDecodeError:
        return None, "path_escaped"

    segments = rel_str.split("/")
    for seg in segments:
        if not seg or seg in {".", ".."}:
            return None, "path_escaped"
        stem_upper = seg.split(".", 1)[0].upper()
        if stem_upper in _WINDOWS_RESERVED_DEVICES:
            return None, "path_escaped"

    # Walk component-by-component checking symlinks and Windows reparse points.
    cur = root_real
    for seg in segments:
        cur = cur / seg
        if _is_reparse_or_symlink(cur):
            return None, "path_escaped"

    parent_real = cur.parent.resolve()
    if not parent_real.is_relative_to(root_real):
        return None, "path_escaped"
    final_candidate = parent_real / cur.name
    if final_candidate.exists():
        if _is_reparse_or_symlink(final_candidate):
            return None, "path_escaped"
        if not final_candidate.resolve().is_relative_to(root_real):
            return None, "path_escaped"
    return final_candidate, None


@dataclass
class _CapabilityToken:
    token_id: str = field(default_factory=lambda: secrets.token_hex(16))
    revoked: bool = False
    children: list["_CapabilityToken"] = field(default_factory=list)

    def ensure_active(self, cap_label: str) -> None:
        if self.revoked:
            raise Layer0SecurityError("E-CAP-REVOKED", f"{cap_label} handle has been revoked")

    def revoke(self) -> None:
        self.revoked = True
        for ch in self.children:
            ch.revoke()


class DirReadHandle:
    """Hardened read-only handle-relative directory capability (`fs.spec.daj` `DirRead`)."""

    def __init__(self, root: Path, *, byte_quota: int = 1_048_576, _token: _CapabilityToken | None = None):
        root_p = Path(root)
        if _is_reparse_or_symlink(root_p):
            raise Layer0SecurityError("E-SANDBOX-ROOT", "sandbox root cannot be a symlink or reparse point")
        self._root = root_p.resolve(strict=True)
        if not self._root.is_dir():
            raise Layer0SecurityError("E-SANDBOX-ROOT", "sandbox root must be an existing directory")
        if not (0 <= byte_quota <= 16_777_216):
            raise ValueError("byte_quota out of bounds")
        self._quota_left = int(byte_quota)
        self._token = _token or _CapabilityToken()

    @property
    def quota_left(self) -> int:
        return self._quota_left

    def revoke(self) -> None:
        self._token.revoke()

    def read_bytes(self, rel_path_buf: dict) -> dict:
        """Read up to `MAX_FS_BUF_BYTES` (`4096`) into an `FsBuf ! FsError`."""
        self._token.ensure_active("DirRead")
        rel_b = extract_daj_buf(rel_path_buf, MAX_FS_PATH_BYTES)
        target, err = validate_and_resolve_relpath(self._root, rel_b)
        if err is not None or target is None:
            return {"err": err or "path_escaped"}
        if not target.is_file():
            return {"err": "not_found"}
        try:
            st = target.stat()
            if st.st_size > MAX_FS_BUF_BYTES or st.st_size > self._quota_left:
                return {"err": "quota_exceeded"}
            raw = target.read_bytes()
        except PermissionError:
            return {"err": "permission_denied"}
        except OSError:
            return {"err": "io_fault"}
        if len(raw) > MAX_FS_BUF_BYTES or len(raw) > self._quota_left:
            return {"err": "quota_exceeded"}
        self._quota_left -= len(raw)
        return {"ok": make_daj_buf(raw, MAX_FS_BUF_BYTES)}


class DirWriteHandle(DirReadHandle):
    """Hardened read/write handle-relative directory capability (`fs.spec.daj` `DirWrite`)."""

    def attenuate_readonly(self) -> DirReadHandle:
        self._token.ensure_active("DirWrite")
        child_tok = _CapabilityToken()
        self._token.children.append(child_tok)
        return DirReadHandle(self._root, byte_quota=self._quota_left, _token=child_tok)

    def write_atomic(self, rel_path_buf: dict, payload_buf: dict) -> dict:
        """Atomically write `FsBuf` via sibling temp file + `fsync` + `os.replace` (`u32 ! FsError`)."""
        self._token.ensure_active("DirWrite")
        rel_b = extract_daj_buf(rel_path_buf, MAX_FS_PATH_BYTES)
        data_b = extract_daj_buf(payload_buf, MAX_FS_BUF_BYTES)
        target, err = validate_and_resolve_relpath(self._root, rel_b)
        if err is not None or target is None:
            return {"err": err or "path_escaped"}
        if len(data_b) > self._quota_left:
            return {"err": "quota_exceeded"}
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if _is_reparse_or_symlink(target.parent) or not target.parent.resolve().is_relative_to(self._root):
                return {"err": "path_escaped"}
            tmp_path = target.parent / f".daj_tmp_{secrets.token_hex(8)}"
            fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_BINARY, 0o600)
            try:
                os.write(fd, data_b)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_path, target)
        except PermissionError:
            return {"err": "permission_denied"}
        except OSError:
            return {"err": "io_fault"}
        self._quota_left -= len(data_b)
        return {"ok": len(data_b)}

    def append_frame(self, rel_path_buf: dict, frame_buf: dict) -> dict:
        """Append one bounded binary frame (`<= 4096` total file bytes) matching `fs_append_frame` (`u32 ! FsError`)."""
        self._token.ensure_active("DirWrite")
        rel_b = extract_daj_buf(rel_path_buf, MAX_FS_PATH_BYTES)
        frame_b = extract_daj_buf(frame_buf, MAX_FS_BUF_BYTES)
        target, err = validate_and_resolve_relpath(self._root, rel_b)
        if err is not None or target is None:
            return {"err": err or "path_escaped"}
        if len(frame_b) > self._quota_left:
            return {"err": "quota_exceeded"}
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            existing = target.read_bytes() if target.is_file() else b""
            if len(existing) + len(frame_b) > MAX_FS_BUF_BYTES:
                return {"err": "quota_exceeded"}
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_APPEND | _O_BINARY, 0o600)
            try:
                os.write(fd, frame_b)
            finally:
                os.close(fd)
        except PermissionError:
            return {"err": "permission_denied"}
        except OSError:
            return {"err": "io_fault"}
        self._quota_left -= len(frame_b)
        return {"ok": len(existing) + len(frame_b)}

    def sync_file(self, rel_path_buf: dict) -> dict:
        """Flush file bytes to durable storage (`bool ! FsError`)."""
        self._token.ensure_active("DirWrite")
        rel_b = extract_daj_buf(rel_path_buf, MAX_FS_PATH_BYTES)
        target, err = validate_and_resolve_relpath(self._root, rel_b)
        if err is not None or target is None:
            return {"err": err or "path_escaped"}
        if not target.is_file():
            return {"err": "not_found"}
        try:
            fd = os.open(str(target), os.O_RDWR | _O_BINARY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except PermissionError:
            return {"err": "permission_denied"}
        except OSError:
            return {"err": "io_fault"}
        return {"ok": True}


# A local peer may return a single frame, no frames (), or multiple
# fragmented frames. An empty frame b"" is distinct from an empty queue.
FrameResponder = Callable[[bytes], bytes | tuple[bytes, ...]]


class NetStreamHandle:
    """Hardened explicit-budget binary frame transport (`net.spec.daj` `NetStream`)."""

    def __init__(
        self,
        responder: FrameResponder | None = None,
        *,
        connected: bool = True,
        fault_mode: str = "none",
        byte_quota: int = 65_536,
    ):
        if fault_mode not in {"none", "timeout", "outcome_unknown"}:
            raise ValueError(f"unknown fault_mode {fault_mode!r}")
        self._responder = responder
        self._connected = bool(connected)
        self._fault_mode = fault_mode
        self._quota_left = int(byte_quota)
        self._rx_queue: deque[bytes] = deque()
        self.tx_history: list[bytes] = []
        self._token = _CapabilityToken()

    def revoke(self) -> None:
        self._token.revoke()

    @property
    def quota_left(self) -> int:
        self._token.ensure_active("NetStream")
        return self._quota_left

    def send_frame(self, frame_buf: dict) -> dict:
        self._token.ensure_active("NetStream")
        if not self._connected:
            return {"err": "disconnected"}
        raw = extract_daj_buf(frame_buf, MAX_NET_FRAME_BYTES)
        if len(raw) > self._quota_left:
            return {"err": "quota_exceeded"}
        if self._fault_mode == "timeout":
            return {"err": "timeout"}
        if self._fault_mode == "outcome_unknown":
            self._quota_left -= len(raw)
            self.tx_history.append(raw)
            return {"err": "outcome_unknown"}
        self._quota_left -= len(raw)
        self.tx_history.append(raw)
        if self._responder is not None:
            reply = self._responder(raw)
            frames = reply if isinstance(reply, tuple) else (reply,)
            if any(not isinstance(frame, bytes) or len(frame) > MAX_NET_FRAME_BYTES for frame in frames):
                raise ValueError("expected peer bytes within NetFrame capacity")
            self._rx_queue.extend(frames)
        return {"ok": len(raw)}

    def recv_frame(self, expected_max: int = MAX_NET_FRAME_BYTES) -> dict:
        self._token.ensure_active("NetStream")
        if not self._connected:
            return {"err": "disconnected"}
        if not (0 <= expected_max <= MAX_NET_FRAME_BYTES):
            raise ValueError("expected_max outside 0..2048")
        if expected_max > self._quota_left:
            return {"err": "quota_exceeded"}
        if self._fault_mode == "timeout" or not self._rx_queue:
            return {"err": "timeout"}
        if self._fault_mode == "outcome_unknown":
            return {"err": "outcome_unknown"}
        pkt = self._rx_queue.popleft()
        if len(pkt) > expected_max:
            return {"err": "quota_exceeded"}
        self._quota_left -= len(pkt)
        return {"ok": make_daj_buf(pkt, MAX_NET_FRAME_BYTES)}


class Layer0Host:
    """Grant-enforcing host capability broker binding verified DAJ modules to hardened Layer 0 handles."""

    @staticmethod
    def load_all_layer0_specs(*, cache_dir: Path | None = None) -> dict[str, Catalogue]:
        """Verify and load all canonical DB-agnostic Layer 0 `.spec.daj` contracts."""
        specs: dict[str, Catalogue] = {}
        for name in ("fs", "net", "solver", "cli"):
            spec_path = LAYER0_DIR / f"{name}.spec.daj"
            specs[name] = Catalogue.load(spec_path, cache_dir=cache_dir)
        return specs

    @staticmethod
    def open_dir_write(cat: Catalogue, sandbox_dir: Path, *, byte_quota: int = 1_048_576) -> DirWriteHandle:
        if not any(g.capability == "fs.write" for g in cat.grants):
            raise Layer0SecurityError(
                "E-UNGRANTED-CAP",
                "module lacks top-level 'grant fs.write \"...\"' declaration required for DirWrite",
            )
        return DirWriteHandle(sandbox_dir, byte_quota=byte_quota)

    @staticmethod
    def open_dir_read(cat: Catalogue, sandbox_dir: Path, *, byte_quota: int = 1_048_576) -> DirReadHandle:
        if not any(g.capability in {"fs.read", "fs.write"} for g in cat.grants):
            raise Layer0SecurityError(
                "E-UNGRANTED-CAP",
                "module lacks top-level 'grant fs.read \"...\"' declaration required for DirRead",
            )
        return DirReadHandle(sandbox_dir, byte_quota=byte_quota)

    @staticmethod
    def open_net_stream(
        cat: Catalogue,
        responder: FrameResponder | None = None,
        *,
        connected: bool = True,
        fault_mode: str = "none",
        byte_quota: int = 65_536,
    ) -> NetStreamHandle:
        if not any(g.capability == "net.https" for g in cat.grants):
            raise Layer0SecurityError(
                "E-UNGRANTED-CAP",
                "module lacks top-level 'grant net.https \"...\"' declaration required for NetStream",
            )
        return NetStreamHandle(
            responder,
            connected=connected,
            fault_mode=fault_mode,
            byte_quota=byte_quota,
        )


class VerifiedPureDajKvStore:
    """Executes the Z3-verified Wasm binaries of `pure_daj_db_client.daj` over a hardened `DirWriteHandle`."""

    def __init__(self, sandbox_dir: Path, *, wal_filename: str = "kv.wal", cache_dir: Path | None = None):
        self.client_cat = Catalogue.load(LAYER0_DIR / "pure_daj_db_client.daj", cache_dir=cache_dir)
        self.dir_handle = Layer0Host.open_dir_write(self.client_cat, sandbox_dir)
        self.wal_path_buf = make_daj_buf(wal_filename.encode("ascii"), MAX_FS_PATH_BYTES)
        self._encode_wasm = Image(self.client_cat, "wal_encode_single_frame")
        self._lookup_wasm = Image(self.client_cat, "wal_lookup_latest_kv")

    def put(self, key: int, val: int) -> dict:
        enc_res = self._encode_wasm.run({"key": key, "val": val})
        if "err" in enc_res:
            return enc_res
        app_res = self.dir_handle.append_frame(self.wal_path_buf, enc_res["ok"])
        if "err" in app_res:
            return app_res
        return self.dir_handle.sync_file(self.wal_path_buf)

    def get(self, key: int) -> dict:
        rd_res = self.dir_handle.read_bytes(self.wal_path_buf)
        if rd_res == {"err": "not_found"}:
            empty_buf = make_daj_buf(b"", MAX_FS_BUF_BYTES)
            return self._lookup_wasm.run({"log": empty_buf, "target_key": key})
        if "err" in rd_res:
            return rd_res
        return self._lookup_wasm.run({"log": rd_res["ok"], "target_key": key})
