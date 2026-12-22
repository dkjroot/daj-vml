"""Run the same DAJ bytes on localhost and in a browser. Only built-in examples."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path

from library import Library
from library_io import distinct, manifest, read
from tree import Diagnostic
from wasm_build import build


HERE = Path(__file__).resolve().parent
EXAMPLES = HERE / "examples"
CASES = ("search", "first", "lower", "has", "sort", "selection", "minimum", "maximum")


def examples():
    library = Library(manifest(EXAMPLES / "library.toml"))
    images = {}
    for name in CASES:
        spec = "sort" if name == "selection" else name
        images[name] = build(read(EXAMPLES / f"{name}.daj"), read(EXAMPLES / f"{spec}.spec.daj"),
                             library=library if name in {"first", "has", "minimum", "maximum"} else None)
    return images


def outcome(run, inputs):
    try:
        return {"result": run(inputs)}
    except Diagnostic as error:
        return {"error": error.code}


def server(images, port=0):
    """No filesystem routing, cross-origin access, uploaded programs or persistent state."""
    files = {"/": ("text/html; charset=utf-8", (HERE / "wasm_lab.html").read_bytes()),
             "/loader.js": ("text/javascript", (HERE / "wasm_loader.js").read_bytes())}
    files.update({f"/{name}.wasm": ("application/wasm", image.binary) for name, image in images.items()})
    routes = {f"/compare/{name}": image for name, image in images.items()}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, mime, data):
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path in files:
                self.reply(*files[self.path])
            else:
                self.send_error(404)

        def do_POST(self):
            image = routes.get(self.path)
            if image is None or self.headers.get_content_type() != "application/json":
                return self.send_error(400)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    return self.send_error(413)
                inputs = json.loads(self.rfile.read(size), object_pairs_hook=distinct)
                if type(inputs) is not dict or any(type(v) is list and len(v) > 32 for v in inputs.values()):
                    return self.send_error(400)
            except (ValueError, RecursionError):
                return self.send_error(400)
            report = dict(core=outcome(image.reference, inputs), server=outcome(image.run, inputs),
                          sha256=image.digest)
            self.reply("application/json", json.dumps(report).encode())

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8099)
    args = parser.parse_args()
    with server(examples(), args.port) as host:
        print(f"Open http://127.0.0.1:{host.server_port}/  (Ctrl+C to stop)", flush=True)
        try:
            host.serve_forever()
        except KeyboardInterrupt:
            pass
