"""Stage 2 SMT-LIB export and independent DAJ replay of .dajcert arithmetic."""

import json
from pathlib import Path
import struct
import sys

from cert_checker import CertError, check_certificate
from library_io import distinct, read
from selfhost_bootstrap import load_selfhost_compiler_bundle, run_compiler_arena
from tree import At, Diagnostic


def _tool(mode: int, data: str | bytes, cache_dir: Path | None) -> bytes:
    bundle = load_selfhost_compiler_bundle(cache_dir=cache_dir)
    rep = run_compiler_arena(bundle.stage2_image.arena, bundle.catalogue, data, "", mode=mode)
    if not rep["ok"]:
        err = rep["error"]
        fields = err.get("fields", {})
        if mode == 3:
            raise CertError("E-CERT-FARKAS", f"DAJ kernel rejected witness: {err}")
        raise Diagnostic("UNSUPPORTED", At(fields.get("line", 1), fields.get("col", 1)),
                         f"Stage 2 SMT export failed ({err['variant']}). Use the full verifier for this source.")
    return rep["wasm_bytes"]


def emit_smt(source: str, *, cache_dir: Path | None = None) -> str:
    """Export one SMT-LIB check per claim. This is not a verification verdict."""
    return _tool(2, source, cache_dir).decode("ascii")


def encode_witness(rows) -> bytes:
    """DAJC v1 uses a weight, signed constant and signed coefficients per inequality."""
    names = sorted({name for _, lin in rows for name, _ in lin.coeffs})
    if not 1 <= len(rows) <= 64 or len(names) > 32:
        raise CertError("E-CERT-LIMIT", "witness exceeds DAJ replay capacity, use the exact checker")
    payload = bytearray(b"DAJC\x01")
    payload.extend((len(rows), len(names)))
    try:
        for weight, lin in rows:
            payload.extend(struct.pack("<Q", weight))
            coeff = lin.map_dict()
            for value in (lin.const, *(coeff.get(k, 0) for k in names)):
                payload.extend(struct.pack("<BQ", value < 0, abs(value)))
    except struct.error as exc:
        raise CertError("E-CERT-LIMIT", "witness exceeds u64, use the exact checker") from exc
    return bytes(payload)


def replay_certificate(cert, source: str, *, cache_dir: Path | None = None) -> dict:
    checked = 0

    def replay(rows):
        nonlocal checked
        answer = _tool(3, encode_witness(rows), cache_dir)
        margin = sum(weight * lin.const for weight, lin in rows)
        if answer != f"OK:{margin}\n".encode("ascii"):
            raise CertError("E-CERT-FARKAS", "DAJ and Python disagree on contradiction margin")
        checked += 1

    report = check_certificate(cert, source, check_farkas=replay)
    return {**report, "stage2_farkas_nodes": checked}


def command(args) -> int:
    if args.path is None:
        raise ValueError("source path required")
    source = read(args.path)
    try:
        if args.mode == "smt":
            output = emit_smt(source, cache_dir=args.cache_dir)
            if args.json:
                output = json.dumps({"smt2": output}) + "\n"
        else:
            if args.cert is None:
                raise Diagnostic("INPUT", At(1, 1), "selfhost check-cert requires --cert")
            cert = json.loads(read(args.cert), object_pairs_hook=distinct)
            output = json.dumps(replay_certificate(cert, source, cache_dir=args.cache_dir), indent=2) + "\n"
    except CertError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.out:
        with args.out.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(output)
    else:
        sys.stdout.write(output)
    return 0
