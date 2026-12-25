"""Cross-profile calls, asymmetric upgrades and deliberately invalid edits."""

import json
import unittest

from discovery_lab import fixture, ORDERS, check, FILES
from domain_library import Catalogue
from library_io import read
from test_domain import build
from tree import Diagnostic
from unified import discover, index


class Linked(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = fixture()
        cls.lib = Catalogue.load(ORDERS / "linked.toml", pure=cls.base.pure, previous=cls.base)

    def test_discovery(self):
        lib = self.lib
        interfaces = index(lib)
        self.assertFalse(interfaces["sort"]["mixed_callable"])
        self.assertEqual(interfaces["search"]["replacement"], "first")
        with self.assertRaisesRegex(Diagnostic, "DEPRECATED"):
            lib.run("search", {"xs": [], "key": 3})
        hits = discover(lib, interfaces["search"]["spec"])
        self.assertEqual((hits[0]["name"], hits[0]["relationship"]), ("first", "stronger"))
        self.assertEqual(lib.run("first_price", json.loads(read(ORDERS / "prices.json"))), {"some": 199})
        self.assertEqual(lib.records["quote"]["proof"], "reused")
        self.assertEqual(lib.records["first_price"]["proof"], "checked")
        self.assertNotIn("body", interfaces["first_price"])

    def test_multifile(self):
        edits = {k: dict(source=read(ORDERS / (k + ".daj")), review=self.lib.records[k]["review"]) for k in FILES}
        self.assertEqual(check(self.base, "text", json.dumps(edits))["imports"]["first_price"], ["lower"])
        for row in edits.values():
            row["source"] = "{" + row["source"].split("{", 1)[1]
        check(self.base, "body", json.dumps(edits))
        edits["first_price"]["source"] = edits["first_price"]["source"].replace(" and keys[i] == key", "")
        with self.assertRaises(Diagnostic):
            check(self.base, "body", json.dumps(edits))

    def test_pure_candidates_for_mixed_queries(self):
        for query, names in (
            ("fn ordered_copy[n](xs: [n]i32) -> r: [n]i32\n post sorted(r)", {"sort"}),
            ("fn pick[n](xs: [n]i32) -> r: i32\n pre n > 0\n post contains(xs, r)", {"minimum", "maximum"}),
        ):
            matches = discover(self.lib, query)
            self.assertLessEqual(names, {r["name"] for r in matches if r["status"] == "compatible"}, matches)

    def test_upgrade(self):
        weak = "fn inc(x: u32) -> r: u32\n pre x < 100\n post r > x"
        better = "fn next_value(x: u32) -> r: u32\n pre x < 101\n post r == x + 1"
        previous = build("", (weak, "x + 1"))
        other = build("", (better, "x + 1"))
        review = dict(decision="private", reason="fixture", parts="addition")
        sources = {**previous.raw, **other.raw}
        reviews = {k: review for k in sources}
        current = Catalogue("", sources, reviews, previous=previous)
        self.assertEqual(current.records["inc"]["replacement"], "next_value")
        successor = Catalogue("", sources, reviews, previous=current)
        self.assertEqual(successor.find(weak)[0]["name"], "next_value")
        self.assertEqual(successor.records["inc"]["replacement"], "next_value")
        self.assertEqual(discover(current, better.replace("101", "102"))[0]["gap"], "precondition")
        same = weak.replace("inc", "same_inc").replace("x < 100", "x <= 99")
        with self.assertRaisesRegex(Diagnostic, "REUSE"):
            Catalogue("", {**previous.raw, "same_inc": (same, same + "\n{ x + 1 }")},
                      dict(inc=review, same_inc=review), previous=previous)
        spec = "fn use_inc(x: u32, y: u32) -> r: u32\n pre x < 100\n post r > x"
        with self.assertRaisesRegex(Diagnostic, "A better way"):
            Catalogue("", dict(sources, use_inc=(spec, spec + "\n{ inc(x) }")),
                      dict(reviews, use_inc=review), previous=previous)

    def test_nominal_upgrade(self):
        lib = build("type Id = u32 valid it > 0")
        with self.assertRaisesRegex(ValueError, "nominal"):
            Catalogue("type Id = u32 valid true", {}, dict(Id=lib.records["Id"]["review"]), previous=lib)
