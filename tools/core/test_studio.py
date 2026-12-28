"""Playwright Chromium E2E verification for Designer–LLM Spec Studio & 2D Order Marker Workbench."""

from __future__ import annotations

from contextlib import contextmanager
from threading import Thread
import unittest

from studio import studio_application
from webgpu_lab import chromium


@contextmanager
def running_studio():
    with studio_application(port=0) as (server, bench):
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/", bench
        finally:
            server.shutdown()
            thread.join(timeout=5)


class StudioBrowserTests(unittest.TestCase):

    def test_order_marker_propose_vs_submit_keyboard_a11y_and_spec_studio(self):
        with running_studio() as (url, _), chromium() as browser:
            page = browser.new_page()
            page.set_default_timeout(10000)
            errors: list[str] = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(url)
            page.wait_for_selector("#studio-ready.live")

            surface = page.locator("#marker-surface")
            self.assertEqual(surface.get_attribute("role"), "slider")
            self.assertEqual(surface.get_attribute("aria-valuenow"), "15")
            self.assertEqual(page.inner_text("#mcp-badge"), "MCP: 21 tools")

            # 1. Pointer drag & drop in 'propose' mode (0) updates proposed% WITHOUT submitting!
            box = surface.bounding_box()
            self.assertIsNotNone(box)
            target_x = box["x"] + box["width"] * 0.60
            target_y = box["y"] + box["height"] * 0.50
            page.mouse.move(box["x"] + box["width"] * 0.15, target_y)
            page.mouse.down()
            page.mouse.move(target_x, target_y)
            page.mouse.up()
            page.wait_for_function("document.getElementById('submit-count').textContent === '0' && Number(document.getElementById('marker-surface').getAttribute('aria-valuenow')) >= 55")
            self.assertEqual(page.inner_text("#submit-count"), "0")
            self.assertIn("Drafting proposal", page.inner_text("#order-status"))

            # 2. Keyboard navigation (`Home`, `ArrowRight` +5%, `ArrowUp` +1%) + reduced-motion 0ms parity
            surface.focus()
            page.keyboard.press("Home")
            page.wait_for_function("document.getElementById('marker-surface').getAttribute('aria-valuenow') === '0'")
            page.keyboard.press("ArrowRight")
            page.wait_for_function("document.getElementById('marker-surface').getAttribute('aria-valuenow') === '5'")
            page.keyboard.press("ArrowUp")
            page.wait_for_function("document.getElementById('marker-surface').getAttribute('aria-valuenow') === '6'")
            self.assertEqual(page.inner_text("#parity-pct"), "6% / 6%")

            page.select_option("#presentation-mode", "3")
            page.wait_for_function("document.getElementById('parity-anim').textContent === '0 ms'")
            self.assertEqual(page.inner_text("#parity-anim"), "0 ms")

            # 3. Confirm & Submit -> Pending broker confirmation (NOT accepted!) -> Broker Ack -> Accepted!
            page.click("#confirm-submit")
            page.wait_for_function("document.getElementById('submit-count').textContent === '1'")
            self.assertEqual(page.inner_text("#parity-pending"), "true == true")
            self.assertEqual(page.inner_text("#parity-accepted"), "false")
            self.assertIn("Pending broker confirmation", page.inner_text("#order-status"))

            page.click("#broker-ack")
            page.wait_for_function("document.getElementById('parity-accepted').textContent === 'true'")
            self.assertIn("Accepted by broker at 6%", page.inner_text("#order-status"))

            # 4. Designer–LLM Spec Studio: Explain, Zero-Z3 `.dajcert` certification, Approval, & DAJ-in-DAJ Bootstrap!
            page.click("#btn-certify")
            page.wait_for_function("document.getElementById('studio-verdict').textContent.includes('CERTIFIED clamp_fee')")
            self.assertIn("solver_used=false", page.inner_text("#studio-verdict"))

            page.click("#btn-approve")
            page.wait_for_function("document.getElementById('approval-badge').textContent.includes('Approved spec_revision:')")

            page.click("#btn-bootstrap")
            page.wait_for_function("document.getElementById('boot-output').textContent.includes('fixed_point_verified')")
            self.assertIn('"byte_identical": true', page.inner_text("#boot-output"))
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
