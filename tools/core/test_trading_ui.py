"""Playwright Chromium E2E tests for the Verified Paper-Trading Bot browser Wasm dashboard."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from trading_desk import SimulatedPaperBroker, TradingPrograms, trading_application
from webgpu_lab import chromium


@contextmanager
def running_trading_desk(db_path: Path, programs: TradingPrograms, *, broker: SimulatedPaperBroker):
    with trading_application(db_path, programs=programs, broker=broker) as (host, desk):
        thread = Thread(target=host.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{host.server_port}/", desk
        finally:
            host.shutdown()
            thread.join()


class PaperTradingBrowserUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.programs = TradingPrograms()

    def test_collar_slider_reduced_motion_and_durable_outcome_unknown_restart_reconciliation(self):
        broker = SimulatedPaperBroker(mode="accept_then_drop_reply")
        with TemporaryDirectory() as tmp, chromium() as browser:
            db_path = Path(tmp) / "trading_ui.sqlite"
            page = browser.new_page()
            page.set_default_timeout(7500)
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            # Session 1: verify Wasm boot, keyboard/pointer collar slider, reduced-motion, and dropped broker reply!
            with running_trading_desk(db_path, self.programs, broker=broker) as (url, _):
                page.goto(url)
                page.wait_for_selector("#connection.live")

                slider = page.locator("#collar-slider")
                self.assertEqual(slider.get_attribute("role"), "slider")
                self.assertEqual(slider.get_attribute("aria-valuenow"), "200")
                self.assertEqual(slider.get_attribute("data-motion"), "full")

                slider.focus()
                page.keyboard.press("ArrowRight")  # 200 -> 250 bps
                self.assertEqual(slider.get_attribute("aria-valuenow"), "250")
                page.keyboard.press("ArrowDown")  # 250 -> 240 bps
                self.assertEqual(slider.get_attribute("aria-valuenow"), "240")

                # Emulate prefers-reduced-motion: verified trading_ui_scene.wasm sets anim_ms == 0 -> data-motion="reduced"
                page.emulate_media(reduced_motion="reduce")
                page.keyboard.press("ArrowLeft")  # 240 -> 190 bps
                self.assertEqual(slider.get_attribute("aria-valuenow"), "190")
                self.assertEqual(slider.get_attribute("data-motion"), "reduced")
                dur = page.evaluate("getComputedStyle(document.getElementById('collar-slider')).transitionDuration")
                self.assertIn(dur, ("0s", "0.00001s", "1e-05s"))

                # Stage a 2-lot BTC-USD market BUY order and submit to broker (which fills #7001 then drops reply)
                page.fill("#qty", "2")
                page.click("#stage-btn")
                page.get_by_role("button", name="Send to broker", exact=True).wait_for()
                page.get_by_role("button", name="Send to broker", exact=True).click()

                page.locator(".status-unknown").filter(has_text="Outcome unknown · reply lost").wait_for()
                self.assertEqual(page.get_by_role("button", name="Send to broker", exact=True).count(), 0)
                self.assertEqual(page.get_by_role("button", name="Reconcile with broker", exact=True).count(), 1)
                self.assertEqual(broker.fills, [(1, 7001)])

            # Session 2: restart HTTP server on the same SQLite DB & reload page -> durable outcome_unknown preserved!
            with running_trading_desk(db_path, self.programs, broker=broker) as (url2, _):
                page.goto(url2)
                page.wait_for_selector("#connection.live")
                page.locator(".status-unknown").filter(has_text="Outcome unknown · reply lost").wait_for()
                self.assertEqual(page.get_by_role("button", name="Send to broker", exact=True).count(), 0)
                self.assertEqual(broker.requests, [("submit", 1)])

                # Reconcile read-only with broker -> settles to Filled · #7001!
                page.get_by_role("button", name="Reconcile with broker", exact=True).click()
                page.locator(".status-filled").filter(has_text="Filled · #7001").wait_for()
                self.assertEqual(broker.fills, [(1, 7001)])
                self.assertEqual(broker.requests, [("submit", 1), ("query", 1)])

                # Move BTC-USD mark to $64,500.00 (6,450,000 cents) -> +$1,000.00 unrealized PnL rendered via Wasm!
                page.fill("#btc-mark", "6450000")
                page.click("#update-mark-btn")
                page.locator("#metric-pnl").filter(has_text="$1,000.00").wait_for()
                self.assertFalse(errors, errors)


if __name__ == "__main__":
    unittest.main()
