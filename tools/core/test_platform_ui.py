"""Playwright Chromium verification for accessible chart controls and durable courier recovery UI."""

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from courier_adapter import SimulatedCourier
from desk import Programs, application
from webgpu_lab import chromium


@contextmanager
def running_desk(path: Path, programs: Programs, *, courier=False):
    with application(path, programs, courier=courier) as (host, desk):
        thread = Thread(target=host.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{host.server_port}/", desk
        finally:
            host.shutdown()
            thread.join()
    if not desk.workers.clean:
        raise AssertionError("unclean application shutdown")


class PlatformBrowserUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code = Programs()

    def test_accessible_chart_pointer_keyboard_aria_and_reduced_motion(self):
        with TemporaryDirectory() as folder, running_desk(Path(folder) / "o.sqlite", self.code) as (url, _), chromium() as b:
            page = b.new_page()
            page.set_default_timeout(7500)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(url)
            page.wait_for_selector("#connection.live")

            # Add two lines so we can verify keyboard scrubbing, pointer scrubbing, and line switching.
            page.get_by_text("A5 linen notebook").click()
            page.fill('[aria-label="Quantity 1"]', "2")
            page.click("#add")
            page.select_option('[aria-label="Product 2"]', "207")

            chart = page.locator("#chart")
            self.assertEqual(chart.get_attribute("role"), "slider")
            self.assertEqual(chart.get_attribute("aria-valuenow"), "0")
            self.assertIn("Line 2 · Brass page clips · 0% discount", page.inner_text("#chart-status"))

            # Keyboard scrubbing on #chart via verified ui_scrub.wasm!
            chart.focus()
            page.keyboard.press("ArrowRight")  # +5% -> 5%
            self.assertEqual(chart.get_attribute("aria-valuenow"), "5")
            self.assertEqual(page.input_value('[aria-label="Discount percent 2"]'), "5")

            page.keyboard.press("ArrowUp")  # +1% -> 6%
            self.assertEqual(chart.get_attribute("aria-valuenow"), "6")
            self.assertIn("6% discount", chart.get_attribute("aria-valuetext"))

            page.keyboard.press("ArrowLeft")  # -5% -> 1%
            self.assertEqual(chart.get_attribute("aria-valuenow"), "1")
            page.keyboard.press("ArrowLeft")  # clamped at 0%
            self.assertEqual(chart.get_attribute("aria-valuenow"), "0")

            page.keyboard.press("End")  # 100%
            self.assertEqual(chart.get_attribute("aria-valuenow"), "100")
            page.keyboard.press("Home")  # 0%
            self.assertEqual(chart.get_attribute("aria-valuenow"), "0")

            # Switch active line with PageUp to Line 1 and scrub via pointer click on upper bar!
            page.keyboard.press("PageUp")
            self.assertIn("Line 1 · A5 linen notebook", page.inner_text("#chart-status"))

            box = chart.bounding_box()
            self.assertIsNotNone(box)
            # Click at 40% width on the top bar (Line 1)
            page.mouse.click(box["x"] + box["width"] * 0.40, box["y"] + 8)
            pct_after_click = int(chart.get_attribute("aria-valuenow"))
            self.assertTrue(38 <= pct_after_click <= 42, f"expected ~40%, got {pct_after_click}%")
            self.assertEqual(page.input_value('[aria-label="Discount percent 1"]'), str(pct_after_click))

            # Verify prefers-reduced-motion compliance in both JS dataset and CSS transitions!
            self.assertEqual(chart.get_attribute("data-motion"), "full")
            page.emulate_media(reduced_motion="reduce")
            page.keyboard.press("ArrowRight")
            self.assertEqual(chart.get_attribute("data-motion"), "reduced")
            dur = page.evaluate("getComputedStyle(document.getElementById('chart')).transitionDuration")
            self.assertIn(dur, ("0.00001s", "1e-05s", "0s"))
            self.assertFalse(errors, errors)

    def test_courier_dropped_reply_shows_dispatch_unconfirmed_persists_across_restart_and_reconciles(self):
        broker = SimulatedCourier(mode="accept_then_drop_reply")
        with TemporaryDirectory() as folder, chromium() as b:
            db_path = Path(folder) / "orders.sqlite"
            page = b.new_page()
            page.set_default_timeout(7500)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))

            # Session 1: place order, mark packed, click "Book courier" -> broker books #9001 then drops reply!
            with running_desk(db_path, self.code, courier=broker) as (url, _):
                page.goto(url)
                page.wait_for_selector("#connection.live")
                page.get_by_text("A5 linen notebook").click()
                page.click("#place")
                page.get_by_role("button", name="Mark packed", exact=True).click()
                page.get_by_role("button", name="Book courier", exact=True).wait_for()
                page.get_by_role("button", name="Book courier", exact=True).click()

                # UI must display "Dispatch unconfirmed", hide "Book courier", and expose "Check courier"!
                page.locator(".courier-unknown").filter(has_text="Dispatch unconfirmed").wait_for()
                self.assertEqual(page.get_by_role("button", name="Book courier", exact=True).count(), 0)
                self.assertEqual(page.get_by_role("button", name="Check courier", exact=True).count(), 1)
                self.assertEqual(broker.bookings, [(1, 9001)])
                self.assertEqual(broker.sent_requests, [("book", 1)])

            # Session 2: restart server on the exact same SQLite DB & broker; reload browser!
            with running_desk(db_path, self.code, courier=broker) as (url2, _):
                page.goto(url2)
                page.wait_for_selector("#connection.live")
                # Durable outcome_unknown persisted across restart with ZERO duplicate book calls!
                page.locator(".courier-unknown").filter(has_text="Dispatch unconfirmed").wait_for()
                self.assertEqual(page.get_by_role("button", name="Book courier", exact=True).count(), 0)
                self.assertEqual(broker.sent_requests, [("book", 1)])

                # Reconcile via read-only courier query ("Check courier") -> settles to #9001!
                page.get_by_role("button", name="Check courier", exact=True).click()
                page.locator(".courier-booked").filter(has_text="Courier booked · #9001").wait_for()
                self.assertEqual(page.get_by_role("button", name="Check courier", exact=True).count(), 0)
                self.assertEqual(page.get_by_role("button", name="Book courier", exact=True).count(), 0)
                self.assertEqual(broker.bookings, [(1, 9001)])
                self.assertEqual(broker.sent_requests, [("book", 1), ("query", 1)])
                self.assertFalse(errors, errors)


if __name__ == "__main__":
    unittest.main()
