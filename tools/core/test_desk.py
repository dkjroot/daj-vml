"""End-to-end local shop, including restart, idempotency and a real browser."""

from contextlib import closing, contextmanager
from copy import deepcopy
import http.client
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from desk import application, Programs, Rejected, SOURCE
from desk_lab import baseline, evaluate, trial
from domain_library import Catalogue
from tree import Diagnostic
from webgpu_lab import chromium


@contextmanager
def running(path, programs):
    with application(path, programs) as (host, desk):
        thread = Thread(target=host.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{host.server_port}/", desk
        finally:
            host.shutdown()
            thread.join()
    if not desk.workers.clean:
        raise AssertionError("unclean application shutdown")


def order(snapshot):
    return dict(snapshot=snapshot, reference="Station Road",
                items=[dict(sku=105, quantity=2, discount=10), dict(sku=207, quantity=1, discount=0)],
                expected=[dict(gross=2590, total=2331), dict(gross=650, total=650)])


class Shop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code = Programs()
        cls.sample = order(cls.code.library.snapshot)

    def test_workflow_trial_types(self):
        _, prompt = trial(self.code, "advance")
        self.assertIn("\ntype Stage = u8 valid it <= 3\ntype Closed = closed\n\nOld source\n", prompt)
        self.assertNotIn("ReceiptError", prompt)

    def test_order_lifecycle(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "orders.sqlite"
            with running(path, self.code) as (_, desk):
                for changed in (dict(sku=106), dict(quantity=False), dict(quantity=0),
                                dict(quantity=2**32-1), dict(discount=101), dict(unit=1)):
                    data = deepcopy(self.sample)
                    data["items"][1].update(changed)
                    with self.assertRaises(Rejected):
                        desk.apply("place", "a"*16, data)
                for data in (dict(self.sample, expected=[]), dict(self.sample, snapshot="old")):
                    with self.assertRaises(Rejected):
                        desk.apply("place", "a"*16, data)
                self.assertEqual(desk.list(), [])
                self.assertEqual(desk.apply("place", "a"*16, self.sample), {"id":1})
                self.assertEqual(desk.list()[0]["total"], 2981)
                with self.assertRaisesRegex(Rejected, "different data"):
                    desk.apply("place", "a"*16, dict(self.sample, reference="B"))
                change = dict(id=1, version=1, cancel=False)
                desk.apply("change", "b"*16, change)
                with self.assertRaisesRegex(Rejected, "changed"):
                    desk.apply("change", "c"*16, change)
            with running(path, self.code) as (_, desk):
                desk.apply("place", "a"*16, self.sample)
                desk.apply("change", "b"*16, change)
                self.assertEqual(len(desk.list()), 1)
                self.assertEqual(desk.list()[0]["stage"], 1)
                desk.apply("change", "c"*16, dict(change, version=2))
                with self.assertRaisesRegex(Rejected, "closed"):
                    desk.apply("change", "d"*16, dict(change, version=3, cancel=True))
                self.assertEqual(desk.list()[0]["stage"], 2)
                order32 = dict(self.sample, items=self.sample["items"]*16, expected=self.sample["expected"]*16)
                desk.apply("place", "e"*16, order32)
                desk.apply("change", "f"*16, dict(id=2, version=1, cancel=True))
                self.assertEqual(desk.list()[0]["stage"], 3)
                self.assertEqual(desk.list()[0]["total"], 16*2981)

    def test_policy_and_dependency(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "recursive.toml"
            path.write_text('base="recursive.toml"\ntypes="missing"\ncomponent=[]\n[review]\n',
                            encoding="utf-8", newline="\n")
            with self.assertRaisesRegex(Diagnostic, "CYCLE"):
                Catalogue.sources(path)
        policy, upgrade = baseline(self.code)
        self.assertEqual(policy["cases"], 8)
        self.assertEqual(upgrade["cases"], 15)
        self.assertEqual(upgrade["reused"], 11)
        self.assertEqual(upgrade["checked"], ["checkout", "confirm", "discounted", "first_quote", "max_gross",
                                              "quote", "quote_lines"])

    def test_no_partial_receipt_or_action(self):
        with TemporaryDirectory() as folder, running(Path(folder) / "o.sqlite", self.code) as (_, desk):
            token = "r"*16
            for change in ({"total": False}, {"total": 2331.0}, {"total": 2591}, {"note": "unexpected"}):
                bad = deepcopy(self.sample)
                bad["expected"][0].update(change)
                with self.assertRaises(Rejected):
                    desk.apply("place", token, bad)
            wrong = deepcopy(self.sample)
            wrong["expected"].reverse()  # Same total, wrong products.
            with self.assertRaisesRegex(Rejected, "preview differs"):
                desk.apply("place", token, wrong)
            with patch.object(desk, "jobs", return_value=[{"ok": row} for row in wrong["expected"]]):
                with self.assertRaisesRegex(RuntimeError, "price disagreement"):
                    desk.apply("place", token, self.sample)
            self.assertEqual(desk.list(), [])
            desk.apply("place", token, self.sample)
            receipt, = desk.list()
            self.assertEqual([receipt[k] for k in ("units", "gross", "total", "saved")], [3, 3240, 2981, 259])

    def test_capacity_change_reaches_both_hosts(self):
        types, sources, reviews = Catalogue.sources(SOURCE / "book.toml")
        sources["capacity"] = tuple(s.replace(" 32", " 1") for s in sources["capacity"])
        app = Programs(Catalogue(types, sources, reviews, pure=self.code.library.pure))
        with TemporaryDirectory() as folder, running(Path(folder) / "o.sqlite", app) as (url, desk), chromium() as b:
            page = b.new_page()
            page.goto(url)
            page.get_by_text("A5 linen notebook").click()
            self.assertTrue(page.is_disabled("#add"))
            self.assertFalse(page.is_disabled("#place"))
            with self.assertRaisesRegex(Rejected, "number of lines"):
                desk.apply("place", "m"*16, order(app.library.snapshot))
            page.click("#place")
            page.wait_for_selector(".s0")
            self.assertEqual(desk.list()[0]["units"], 1)

    def test_loopback(self):
        with TemporaryDirectory() as folder, running(Path(folder) / "o.sqlite", self.code) as (url, desk):
            for origin in ("https://example.invalid", url[:-1]):
                with closing(http.client.HTTPConnection(url[7:-1], timeout=3)) as client:
                    client.request("POST", "/place", '{"foo":0,"foo":1}',
                                   {"Content-Type":"application/json", "Origin":origin})
                    self.assertEqual(client.getresponse().status, 403 if origin.startswith("https") else 400)
            self.assertEqual(desk.list(), [])

    def test_no_gpu(self):
        with TemporaryDirectory() as folder, running(Path(folder) / "o.sqlite", self.code) as (url, _), chromium() as b:
            page = b.new_page()
            page.add_init_script("Object.defineProperty(navigator, 'gpu', {value: undefined})")
            page.goto(url)
            page.get_by_text("A5 linen notebook").click()
            page.locator("#engine").filter(has_text="CPU chart").wait_for()
            self.assertEqual(page.inner_text("#total"), "£12.95")
            page.click("#place")
            page.wait_for_selector(".s0")
            page.on("dialog", lambda d: d.accept())
            page.get_by_text("Cancel order", exact=True).click()
            page.wait_for_selector(".s3")

    def test_stock_and_lost_reply(self):
        code = Programs(stock=True)
        with TemporaryDirectory() as folder, running(Path(folder) / "orders.sqlite", code) as (url, desk), chromium() as b:
            page = b.new_page()
            page.set_default_timeout(7500)
            page.goto(url)
            label = page.locator("#stock-105")
            label.filter(has_text="12 left").wait_for()
            page.get_by_text("A5 linen notebook").click()
            page.fill('[aria-label="Quantity 1"]', "13")
            page.click("#place")
            page.locator("#notice").filter(has_text="Not enough stock").wait_for()
            self.assertEqual(desk.list(), [])
            page.fill('[aria-label="Quantity 1"]', "12")

            def lose(route):
                self.assertEqual(route.fetch().status, 200)
                route.abort("failed")

            page.route("**/place", lose, times=1)
            page.click("#place")
            page.click("#retry")
            label.filter(has_text="Sold out").wait_for()
            self.assertEqual(len(desk.list()), 1)
            page.on("dialog", lambda dialog: dialog.accept())
            page.get_by_text("Cancel order", exact=True).click()
            label.filter(has_text="12 left").wait_for()
            page.reload()
            page.wait_for_selector(".s3")
            label.filter(has_text="12 left").wait_for()

    def test_changed_policy_reaches_browser_and_worker(self):
        old = self.code.library.raw["advance"][1]
        body = old.replace("u8(stage) >= 2", "u8(stage) >= 2 or (cancel and u8(stage) == 1)")
        app = Programs(evaluate(self.code, "advance", body, return_library=True))
        with TemporaryDirectory() as folder, running(Path(folder) / "o.sqlite", app) as (url, desk), chromium() as b:
            desk.apply("place", "a"*16, order(app.library.snapshot))
            desk.apply("change", "b"*16, dict(id=1, version=1, cancel=False))
            with self.assertRaisesRegex(Rejected, "closed"):
                desk.apply("change", "c"*16, dict(id=1, version=2, cancel=True))
            page = b.new_page()
            page.goto(url)
            page.click("summary")
            self.assertEqual(page.get_by_text("Cancel order").count(), 0)
            page.get_by_role("button", name="Dispatch", exact=True).click()
            page.wait_for_selector(".s2")

    def test_browser(self):
        with TemporaryDirectory() as folder, running(Path(folder) / "o.sqlite", self.code) as (url, desk), chromium() as b:
            page = b.new_page()
            page.set_default_timeout(6500)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(url)
            page.wait_for_selector("#connection.live")
            page.fill("#reference", "Station Road")
            page.get_by_text("A5 linen notebook").click()
            page.fill('[aria-label="Quantity 1"]', "2")
            page.fill('[aria-label="Discount percent 1"]', "10")
            page.click("#add")
            page.select_option('[aria-label="Product 2"]', "207")
            page.locator("#engine").filter(has_text="WebGPU").wait_for()
            self.assertEqual(page.inner_text("#total"), "£29.81")
            page.click("#place")
            page.get_by_text("Mark packed").click()
            page.get_by_role("button", name="Dispatch", exact=True).click()
            page.wait_for_selector(".s2")
            page.reload()
            page.wait_for_selector(".s2")
            self.assertEqual(desk.list()[0]["stage"], 2)
            page.set_viewport_size({"width":375,"height":800})
            page.click("summary")
            page.get_by_text("Copy to draft").click()
            self.assertEqual(page.inner_text("#total"), "£29.81")
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            page.fill('[aria-label="Quantity 2"]', "4294967295")
            self.assertTrue(page.is_disabled("#place"))
            self.assertEqual(page.inner_text("#total"), "—")
            self.assertFalse(errors, errors)

    def test_lost_http_reply_reuses_exact_request(self):
        with TemporaryDirectory() as folder, running(Path(folder) / "o.sqlite", self.code) as (url, desk), chromium() as b:
            page = b.new_page()
            page.set_default_timeout(7000)
            page.goto(url)
            page.get_by_text("A5 linen notebook").click()
            for endpoint, button, stage in (("place", "Place order", 0), ("change", "Mark packed", 1)):
                sends = []

                def lose_first(route):
                    request = route.request
                    sends.append((request.headers["x-request-id"], request.post_data))
                    if len(sends) == 1:
                        self.assertEqual(route.fetch().status, 200)
                        route.abort("failed")
                    else:
                        route.continue_()

                page.route("**/" + endpoint, lose_first)
                page.get_by_role("button", name=button).click()
                page.wait_for_selector("#retry")
                self.assertEqual(desk.list()[0]["stage"], stage)
                self.assertTrue(page.is_disabled("#place"))
                page.click("#retry")
                page.wait_for_selector(f".s{stage}")
                self.assertEqual(len(sends), 2)
                self.assertEqual(*sends)
                self.assertTrue(page.is_hidden("#retry"))
            row, = desk.list()
            self.assertEqual(row["version"], 2)
