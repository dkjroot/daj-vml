"""Local Designer–LLM Spec Studio & 2D Free-Form Order Marker Workbench (`daj studio`).

Implements Milestone 51 (`vision/platform.md` §§2, 3, 4.1, 4.2):
  - Drives the interactive 2D order marker surface via Z3-verified `app_update.wasm`
    and `app_view.wasm` (`app_arch.py`), enforcing `propose`-mode non-submission,
    pending broker-ack truth (`accepted_badge == broker_confirmed`), reduced-motion
    zero-animation (`anim_ms == 0`), and cross-modal visual/accessibility parity
    (`visual_pending == a11y_pending`, `visual_pct == a11y_pct`).
  - Exposes live body-free catalogue interface inspection (`<= 25%` token ratio),
    `daj explain` + `daj review` + `@plane` badges, zero-Z3 `.dajcert` proof
    certificate verification, designer `spec_revision` approval, and DAJ-in-DAJ
    self-hosted expression compilation in one local offline browser workbench.
"""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Lock
import time
from typing import Any

from app_arch import build_verified_mv_architecture
from stdlib_lib import STDLIB_MANIFEST
from tool_server import TOOLS, ToolServer


HERE = Path(__file__).resolve().parent

DEFAULT_TYPES_SRC = "type Percent = u8 valid 0 <= it <= 100\n"
DEFAULT_SPEC_SRC = (
    "@shared\n"
    "@guaranteed\n"
    "fn clamp_fee(raw: u32, cap: Percent) -> r: u32\n"
    "  pre raw <= 10000\n"
    "  post r <= u32(u8(cap)) and r <= raw\n"
)
DEFAULT_IMPL_SRC = (
    "@shared\n"
    "@guaranteed\n"
    "fn clamp_fee(raw: u32, cap: Percent) -> r: u32\n"
    "  pre raw <= 10000\n"
    "  post r <= u32(u8(cap)) and r <= raw\n"
    "{\n"
    "  let limit: u32 = u32(u8(cap));\n"
    "  min(raw, limit)\n"
    "}\n"
)


class StudioWorkbench:
    def __init__(self):
        self.lock = Lock()
        self.mv = build_verified_mv_architecture()
        self.update_wasm = self.mv["update_wasm"]
        self.view_wasm = self.mv["view_wasm"]
        self.tools = ToolServer(default_catalogue=STDLIB_MANIFEST)
        self.model: dict[str, Any] = {
            "proposed_pct": 15,
            "committed_pct": 10,
            "dragging": False,
            "submitted": False,
            "broker_confirmed": False,
            "release_mode": 0,  # 0 = propose only, 1 = submit on release
        }
        self.presentation_mode: int = 0  # 0=pointer, 1=keyboard, 2=screen_reader, 3=reduced_motion
        self.submit_log: list[dict[str, Any]] = []
        self.approvals: list[dict[str, Any]] = []

    def _render_scene(self) -> tuple[dict[str, Any], float]:
        t0 = time.perf_counter()
        scene = self.view_wasm.run({"m": self.model, "mode": self.presentation_mode})
        ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return scene, ms

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            scene, wasm_ms = self._render_scene()
            iface = self.tools.call_tool("daj_view", {"catalogue": str(STDLIB_MANIFEST)})
            return {
                "model": dict(self.model),
                "presentation_mode": self.presentation_mode,
                "scene": scene,
                "wasm_ms": wasm_ms,
                "submit_count": len(self.submit_log),
                "mcp_tool_count": len(TOOLS),
                "interface_view": iface,
                "starter": {
                    "types": DEFAULT_TYPES_SRC,
                    "spec": DEFAULT_SPEC_SRC,
                    "impl": DEFAULT_IMPL_SRC,
                },
            }

    def dispatch_event(self, kind: int, target_pct: int,
                       presentation_mode: int | None = None) -> dict[str, Any]:
        kind = max(0, min(3, int(kind)))
        target_pct = max(0, min(100, int(target_pct)))
        with self.lock:
            if presentation_mode is not None:
                self.presentation_mode = max(0, min(3, int(presentation_mode)))
            # When starting a new drag after a prior confirmed order, clear broker_confirmed
            base_model = dict(self.model)
            if kind == 0 and base_model["broker_confirmed"]:
                base_model["broker_confirmed"] = False
            t0 = time.perf_counter()
            out = self.update_wasm.run({
                "m": base_model,
                "e": {"kind": kind, "target_pct": target_pct},
            })
            emit_submit = bool(out["emit_submit"])
            self.model = {
                "proposed_pct": int(out["proposed_pct"]),
                "committed_pct": int(out["committed_pct"]),
                "dragging": bool(out["dragging"]),
                "submitted": bool(out["submitted"]),
                "broker_confirmed": bool(out["broker_confirmed"]),
                "release_mode": int(out["release_mode"]),
            }
            if emit_submit:
                self.submit_log.append({
                    "proposed_pct": self.model["proposed_pct"],
                    "release_mode": self.model["release_mode"],
                })
            scene = self.view_wasm.run({"m": self.model, "mode": self.presentation_mode})
            wasm_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return {
                "model": dict(self.model),
                "presentation_mode": self.presentation_mode,
                "scene": scene,
                "emit_submit": emit_submit,
                "submit_count": len(self.submit_log),
                "wasm_ms": wasm_ms,
            }

    def set_release_mode(self, release_mode: int) -> dict[str, Any]:
        rm = 1 if int(release_mode) == 1 else 0
        with self.lock:
            self.model = {**self.model, "release_mode": rm}
            scene, wasm_ms = self._render_scene()
            return {
                "model": dict(self.model),
                "presentation_mode": self.presentation_mode,
                "scene": scene,
                "submit_count": len(self.submit_log),
                "wasm_ms": wasm_ms,
            }

    def set_presentation_mode(self, mode: int) -> dict[str, Any]:
        pm = max(0, min(3, int(mode)))
        with self.lock:
            self.presentation_mode = pm
            scene, wasm_ms = self._render_scene()
            return {
                "model": dict(self.model),
                "presentation_mode": self.presentation_mode,
                "scene": scene,
                "submit_count": len(self.submit_log),
                "wasm_ms": wasm_ms,
            }

    def cancel_proposal(self) -> dict[str, Any]:
        with self.lock:
            if not self.model["submitted"]:
                self.model = {
                    **self.model,
                    "proposed_pct": self.model["committed_pct"],
                    "dragging": False,
                }
            scene, wasm_ms = self._render_scene()
            return {
                "model": dict(self.model),
                "presentation_mode": self.presentation_mode,
                "scene": scene,
                "submit_count": len(self.submit_log),
                "wasm_ms": wasm_ms,
            }

    def explain_spec(self, spec_source: str, impl_source: str) -> dict[str, Any]:
        exp = self.tools.call_tool("daj_explain", {"source": spec_source})
        planes = self.tools.call_tool("daj_planes", {"source": impl_source})
        canon = self.tools.call_tool("daj_canon", {"source": impl_source})
        return {
            "english": exp["english"],
            "planes": planes["functions"],
            "canonical": canon,
        }

    def verify_and_certify(self, spec_source: str, impl_source: str,
                           types_source: str = DEFAULT_TYPES_SRC) -> dict[str, Any]:
        cert_rep = self.tools.call_tool("daj_certify", {
            "source": impl_source,
            "against": spec_source,
            "types_source": types_source,
        })
        return cert_rep

    def approve_revision(self, spec_source: str, note: str = "") -> dict[str, Any]:
        record = self.tools.call_tool("daj_approve", {
            "source": spec_source,
            "catalogue": str(STDLIB_MANIFEST),
            "note": note or "Designer approved in Spec Studio",
        })
        with self.lock:
            self.approvals.append(record)
        return record

    def run_bootstrap_expr(self, expr: str, params: list[str], cases: list[dict]) -> dict[str, Any]:
        return self.tools.call_tool("daj_bootstrap", {
            "expr": expr,
            "params": params,
            "cases": cases,
        })


@contextmanager
def studio_application(port: int = 0):
    bench = StudioWorkbench()
    assets = {
        "/": ("text/html; charset=utf-8", (HERE / "studio.html").read_bytes()),
        "/studio.css": ("text/css; charset=utf-8", (HERE / "studio.css").read_bytes()),
        "/studio.js": ("application/javascript; charset=utf-8", (HERE / "studio.js").read_bytes()),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path in assets:
                ctype, data = assets[self.path]
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if self.path == "/api/init":
                self._send_json(200, bench.snapshot())
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            try:
                if self.path == "/api/event":
                    res = bench.dispatch_event(
                        body["kind"],
                        body.get("target_pct", bench.model["proposed_pct"]),
                        body.get("presentation_mode"),
                    )
                    self._send_json(200, res)
                    return
                if self.path == "/api/release_mode":
                    self._send_json(200, bench.set_release_mode(body["release_mode"]))
                    return
                if self.path == "/api/presentation_mode":
                    self._send_json(200, bench.set_presentation_mode(body["mode"]))
                    return
                if self.path == "/api/cancel":
                    self._send_json(200, bench.cancel_proposal())
                    return
                if self.path == "/api/explain":
                    self._send_json(200, bench.explain_spec(body["spec"], body["impl"]))
                    return
                if self.path == "/api/certify":
                    self._send_json(200, bench.verify_and_certify(
                        body["spec"], body["impl"], body.get("types", DEFAULT_TYPES_SRC)
                    ))
                    return
                if self.path == "/api/approve":
                    self._send_json(200, bench.approve_revision(body["spec"], body.get("note", "")))
                    return
                if self.path == "/api/bootstrap":
                    self._send_json(200, bench.run_bootstrap_expr(
                        body["expr"], body.get("params", []), body.get("cases", [])
                    ))
                    return
                self._send_json(404, {"error": "unknown endpoint"})
            except Exception as exc:
                self._send_json(400, {"error": type(exc).__name__, "message": str(exc)})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    try:
        yield server, bench
    finally:
        server.server_close()


def command(args) -> int:
    with studio_application(port=args.port) as (server, _):
        print(f"DAJ Spec Studio running on http://127.0.0.1:{server.server_port}/ (Ctrl+C to stop)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
