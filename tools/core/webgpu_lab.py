"""Measure upload, compute and readback together on a verified thumbnail."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
from statistics import median
import sys

from gpu import compare
from gpu_reduce import compile_reduction
from kernel import verify_map
from library_io import read
from wgsl_emit import WIDTH

HERE = Path(__file__).parent
KERNELS = HERE / "examples/kernels"


def program(name):
    return verify_map(read(KERNELS / (name + ".daj")), read(KERNELS / (name + ".spec.daj")))


def assets():
    light = compile_reduction(read(KERNELS / "light.daj"))
    return dict(shaders=dict(luma=program("luma").shader, light=light.shader),
                config=dict(width=WIDTH, divisor=light.divisor, limit=min(4096, light.limit)))


@contextmanager
def chromium():
    from playwright.sync_api import sync_playwright
    os.environ.pop("BROWSER_CHANNEL", None)
    with sync_playwright() as pw:
        args = ["--enable-gpu"]
        if sys.platform == "win32":
            args.append("--use-angle=d3d11")
        browser = pw.chromium.launch(args=args)
        try:
            yield browser
        finally:
            browser.close()


def thumbnail(n=4096):
    return [[(x*i + offset) % 256 for i in range(n)] for x, offset in [(7, 3), (17, 4), (23, 255)]]


def measure():
    channels = thumbnail()
    kernel = program("luma")
    inputs = dict(zip(("red", "green", "blue"), channels))
    _, native = compare(kernel, inputs, gpu=True)
    expected = [(77*r + 150*g + 29*b + 128)//256 for r, g, b in zip(*channels)]
    if native["result"] != expected:
        raise AssertionError("incorrect thumbnail")
    with chromium() as browser:
        page = browser.new_page()
        page.route("**/*", lambda r: r.fulfill(content_type="text/html", body="local"))
        page.goto("http://127.0.0.1/")
        page.add_script_tag(content=read(HERE / "gpu_web.js"))
        result = page.evaluate("""async ([assets, data]) => {
          const gpu = await gpuExecutor(assets.shaders, assets.config);
          const timings = [], reductions = [];
          let bytes;
          try {
            for (let i=0; i<11; i++) {
              const y = await gpu.dispatch("luma", data);
              if (y.values.some((v,j) => v !== Math.floor(
                  (77*data[0][j]+150*data[1][j]+29*data[2][j]+128)/256))) throw Error("bad luma");
              const light = await gpu.dispatch("light", [y.values]);
              if (i) { timings.push(y.ms); reductions.push(light.ms); }
              bytes = y.bytes + light.bytes;
            }
            for (const n of [0,1,63,64,65,4095,4096]) {
              const xs = Array(n).fill(255);
              const y = await gpu.dispatch("luma", [xs,xs,xs]);
              if (y.values.length !== n || y.values.some(v => v!==255)) throw Error("partial group");
              await gpu.dispatch("light", [xs]);
            }
            let refused = 0;
            for (const xs of [[-1],[1.5],[256],Array(4097).fill(1)]) {
              try { await gpu.dispatch("light", [xs]); } catch { refused++; }
            }
            if (refused !== 4) throw Error("unchecked bytes");
            return {vendor: gpu.vendor, architecture: gpu.architecture, timings, reductions, bytes};
          } finally { gpu.close(); }
        }""", [assets(), channels])
    return dict(native=native["adapter"], vendor=result["vendor"], architecture=result["architecture"],
                bytes=result["bytes"], repeats=len(result["timings"]),
                map_ms=round(median(result["timings"]), 3), sum_ms=round(median(result["reductions"]), 3))


if __name__ == "__main__":
    print(json.dumps(measure(), indent=2))
