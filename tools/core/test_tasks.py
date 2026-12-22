"""Exercise checked launches and real worker interleavings without timing sleeps."""

from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from threading import Barrier, Event, Thread
import unittest
from unittest.mock import patch

from daj import main
from domain_lab import oracle
from domain_library import Catalogue
from domain_run import Machine
from library_io import read
from state_lab import MANIFEST as DOCUMENTS
from task_demo import SHOP, SOURCE, REQUESTS, batch, shutdown
from task_lab import controls, evaluate
from task_scope import Handler, compile_scope
from test_domain import build
from tree import Diagnostic


SOURCE_TEXT = read(SOURCE)
PRICE = dict(gross=597, discount=15)
ORDER = dict(quantity=3, unit=199, discount=15)


def pool(target="checkout", queue=2, workers=1, outcomes=4, name="orders"):
    return (f"@service(end) spawn {name} = {target}(queue: {queue}, "
            f"workers: {workers}, outcomes: {outcomes});")


def scope(*children, ms=1000):
    return f"scope shop(sched: Sched) drain_ms {ms} {{ {' '.join(children)} }}"


class Structured(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lib = Catalogue.load(SHOP)
        cls.plan = compile_scope(SOURCE_TEXT, cls.lib)

    def wait(self, task, predicate):
        with task.cv:
            self.assertTrue(task.cv.wait_for(lambda: predicate(task.status()), 5), task.status())

    def joined(self, owner):
        self.assertTrue(owner.clean)
        for task in owner.tasks.values():
            s = task.status()
            self.assertEqual(s.phase, "finished")
            self.assertTrue(s.joined)
            self.assertEqual((s.queued, s.active, s.waiting_input, s.waiting_reply), (0, 0, 0, 0))
            self.assertEqual(s.accepted, s.settled)
            self.assertEqual(s.accepted, s.collected)
            self.assertFalse(any(t.is_alive() for t in task.threads))

    def test_controls_cli_and_shutdown(self):
        controls(self.lib)
        mismatch = evaluate(SOURCE_TEXT.replace("spawn price", "spawn changed"), self.plan, self.lib)
        self.assertIn("Launch 2 name must be price", mismatch["reason"])
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["tasks", str(SOURCE), "--library", str(SHOP), "--inputs", str(REQUESTS)]), 0)
        report = json.loads(out.getvalue())
        self.assertTrue(report["clean"])
        self.assertEqual(report["results"]["price"][0]["value"], 507)
        self.assertEqual(report["results"]["orders"][2]["value"], {"err": "overflow"})
        for interrupt, counts in [(False, dict(completed=2, failed=4)),
                                  (True, dict(completed=1, failed=1, cancelled=4))]:
            result = shutdown(self.plan, interrupt)
            self.assertEqual(result["before"]["waiting_reply"], 2)
            self.assertEqual(result["before"]["queued"], 4)
            self.assertEqual(result["outcomes"], counts)
            self.assertTrue(result["after"]["joined"])

    def test_bad_launches_fail_before_threads(self):
        docs = Catalogue.load(DOCUMENTS)
        with patch.object(Thread, "start") as start:
            for text in (scope(pool(queue=0)), scope(pool(workers=17)), scope(pool(outcomes=4097)),
                         scope(pool(), pool()), scope(pool(name="end")), scope(pool("unknown")),
                         scope(pool(name="a", workers=16), pool(name="b", workers=16), "spawn c = checkout;"),
                         scope("spawn a = checkout(queue: 1, workers: 1, outcomes: 2);"),
                         scope("spawn a = checkout; join(a);"), scope(""), scope(pool(), ms=60001),
                         scope(pool()).replace("Sched", "Clock")):
                with self.subTest(text=text), self.assertRaises(Diagnostic):
                    compile_scope(text, self.lib)
            for operation in ("rename", "current"):
                with self.assertRaisesRegex(Diagnostic, "ISOLATION"):
                    compile_scope(scope(pool(operation)), docs)
            with self.assertRaisesRegex(Diagnostic, "INVALID"):
                self.plan.start(dict(price=dict(PRICE, discount=101)))
            self.assertRaises(ValueError, self.plan.start, {})
            start.assert_not_called()

    def test_handler_annotations_and_work_limit(self):
        spec = "@concurrent\n@nonblocking\nfn inc(x: i32) -> r: i32\n pre x < 2147483647\n post r == x + 1"
        lib = build("", (spec, "x + 1"))
        self.assertTrue(lib.records["inc"]["nonblocking"] and lib.records["inc"]["concurrent"])
        plan = compile_scope(scope(pool("inc")), lib)
        with plan.start({}) as owner:
            task = owner.tasks["orders"]
            with self.assertRaisesRegex(Diagnostic, "PRECONDITION"):
                task.offer(dict(x=2147483647))
            self.assertEqual(task.status().accepted, 0)
            self.assertEqual(task.offer(dict(x=-5)).kind, "accepted")
        self.assertEqual(owner.remaining["orders"][0].value, -4)
        for annotation in ("@concurrent", "@nonblocking"):
            with self.assertRaisesRegex(Diagnostic, "ISOLATION"):
                build("type Row = { n: u32 } valid true\ncap Db model rows: [1]Row",
                      (annotation + "\nfn f(s: &read Db) -> r: u32\n post true", "s.rows[0].n"))
        # Inject an oversized expression tree after verification to test the launch budget.
        fn = lib.functions["inc"]
        lib.functions["inc"] = replace(fn, body=replace(fn.body, args=(fn.body,) * 40000))
        with self.assertRaisesRegex(Diagnostic, "BOUND"):
            compile_scope(scope(pool("inc")), lib)

    def test_idle_latched_events_and_single_join(self):
        plan = compile_scope(scope(pool()), self.lib)
        for fired in ((), ("end",)):
            with plan.start({}, fired=fired) as owner:
                task = owner.tasks["orders"]
                if not fired:
                    self.wait(task, lambda s: s.waiting_input == 1)
                    self.assertRaises(ValueError, task.join)
                    self.assertIsNone(task.join(timeout=0))
                    owner.signal("alternate")
                    task.close_when("alternate")
                self.assertEqual(task.offer(ORDER).kind, "closed")
                self.assertEqual(task.join(timeout=5), ())
                self.assertRaises(ValueError, task.join)
                self.assertRaises(ValueError, task.collect)
            self.joined(owner)
            self.assertRaises(ValueError, owner.__enter__)

    def test_incremental_collection_ownership_and_order(self):
        plan = compile_scope(scope(pool("quote", outcomes=1)), self.lib)
        value = dict(line=ORDER.copy())
        with plan.start({}, blocked={"orders"}) as owner:
            task = owner.tasks["orders"]
            self.assertEqual(task.offer(value).sequence, 0)
            value["line"]["unit"] = 8
            self.wait(task, lambda s: s.waiting_reply == 1)
            self.assertIsNone(task.collect())
            self.assertRaises(ValueError, task.collect, None)
            task.resume_replies()
            self.wait(task, lambda s: s.settled == 1)
            full = task.offer(value)
            self.assertEqual(full.kind, "full")
            self.assertIs(full.returned, value)
            self.assertEqual(task.collect().value, oracle(3, 199, 15))
            self.assertEqual(task.offer(value).sequence, 1)
        self.assertEqual([o.value for o in owner.remaining["orders"]], [oracle(3, 8, 15)])
        self.joined(owner)

    def test_out_of_order_finish_cannot_skip_an_earlier_result(self):
        plan = compile_scope(scope(pool(workers=2, outcomes=2)), self.lib)
        run = Handler.run
        release = Event()

        def hold_first(self, value, cancel):
            if value["quantity"] == 3 and not release.wait(5):
                raise AssertionError("first job not released")
            return run(self, value, cancel)

        with patch.object(Handler, "run", hold_first), plan.start({}) as owner:
            task = owner.tasks["orders"]
            task.offer(ORDER)
            task.offer(dict(ORDER, quantity=0))
            try:
                self.wait(task, lambda s: s.active == s.settled == 1)
                self.assertIsNone(task.collect())
                self.assertEqual(task.offer(ORDER).kind, "full")
            finally:
                release.set()
            task.stop()
            self.wait(task, lambda s: s.phase == "finished")
            self.assertFalse(task.status().joined)
        self.assertEqual([o.kind for o in owner.remaining["orders"]], ["completed", "failed"])
        self.joined(owner)

    def test_large_batch_under_backpressure(self):
        items = [dict(quantity=i % 8, unit=i * 1000000, discount=i % 110) for i in range(1200)]
        report = batch(self.plan, {"orders": items, "price": PRICE})
        self.assertTrue(report["clean"])
        results = report["results"]["orders"]
        self.assertEqual([o["sequence"] for o in results], list(range(len(items))))
        self.assertEqual([o["value"] for o in results], [oracle(**v) for v in items])

    def test_racing_send_and_close_registration(self):
        plan = compile_scope(scope(pool()), self.lib)
        for _ in range(30):
            with plan.start({}) as owner:
                task = owner.tasks["orders"]
                start = Barrier(3, timeout=5)

                def signal():
                    start.wait()
                    owner.signal("later")

                def subscribe():
                    start.wait()
                    task.close_when("later")

                threads = [Thread(target=f) for f in (signal, subscribe)]
                for t in threads:
                    t.start()
                start.wait()
                reply = task.offer(ORDER)
                for t in threads:
                    t.join(5)
                    self.assertFalse(t.is_alive())
                self.assertEqual(task.status().cause, "later")
                self.assertEqual(task.offer(ORDER).kind, "closed")
            if reply.kind == "accepted":
                self.assertEqual(owner.remaining["orders"][0].value, oracle(**ORDER))
            else:
                self.assertEqual(reply.kind, "closed")
                self.assertIs(reply.returned, ORDER)
                self.assertEqual(owner.remaining["orders"], ())
            self.joined(owner)

    def test_interrupt_safe_point_and_deadline_protect_guaranteed_execution(self):
        # Gate directly after dispatch. Do not race the speed of a DAJ expression.
        run = Handler.run
        for handler, item in (("checkout", ORDER), ("discounted", PRICE)):
            ready = Event()

            def gate(self, value, cancel):
                ready.set()
                if not cancel.wait(5):
                    raise AssertionError("did not escalate")
                return run(self, value, cancel)

            plan = compile_scope(scope(pool(handler)), self.lib)
            with patch.object(Handler, "run", gate), replace(plan, drain_ms=0).start({}) as owner:
                task = owner.tasks["orders"]
                task.offer(item)
                self.assertTrue(ready.wait(5))
                task.offer(item)
            self.assertTrue(owner.escalated)
            active, queued = owner.remaining["orders"]
            self.assertEqual((queued.kind, queued.value), ("cancelled", item))
            self.assertEqual((active.kind, active.value), ("cancelled", item) if handler == "checkout"
                             else ("completed", 507))
            self.joined(owner)

    def test_failure_interrupts_siblings_and_preserves_parent_error(self):
        plan = compile_scope(scope(pool(), pool("discounted", name="other")), self.lib)
        with plan.start({}, blocked={"other"}) as owner:
            sibling = owner.tasks["other"]
            sibling.offer(PRICE)
            self.wait(sibling, lambda s: s.waiting_reply == 1)
            sibling.offer(PRICE)
            with patch.object(Machine, "run", side_effect=RuntimeError("simulated trap")):
                task = owner.tasks["orders"]
                task.offer(ORDER)
                self.wait(task, lambda s: s.settled == 1)
        self.assertEqual(owner.failure, ("trap", "orders", 0))
        self.assertEqual(owner.remaining["orders"][0].kind, "trapped")
        self.assertEqual([o.kind for o in owner.remaining["other"]], ["completed", "cancelled"])
        self.joined(owner)
        with self.assertRaisesRegex(RuntimeError, "parent error"):
            with plan.start({}) as owner:
                owner.tasks["orders"].offer(ORDER)
                raise RuntimeError("parent error")
        self.assertEqual(owner.failure[0], "parent")
        self.joined(owner)

    def test_broken_host_accounting_never_claims_clean_or_skips_other_joins(self):
        owner = self.plan.start({"price": PRICE})
        with self.assertRaisesRegex(ExceptionGroup, "unclean shutdown"):
            with owner:
                task = owner.tasks["orders"]
                task.offer(ORDER)
                task.stop()
                self.wait(task, lambda s: s.phase == "finished")
                task.results.clear()  # Deliberately violate the provider contract.
        self.assertFalse(owner.clean)
        self.assertTrue(owner.tasks["price"].joined)
        self.assertEqual(owner.remaining["price"][0].value, 507)

    def test_partial_launch_unwinds_before_dispatch(self):
        start = Thread.start
        owner = self.plan.start({"price": PRICE})

        def fail_last(thread):
            if "price" in thread.name:
                raise RuntimeError("launch failed")
            start(thread)

        with patch.object(Thread, "start", fail_last), self.assertRaisesRegex(RuntimeError, "launch failed"):
            with owner:
                self.fail("entered failed scope")
        self.assertEqual(owner.failure[0], "launch")
        for task in owner.tasks.values():
            self.assertTrue(task.joined)
            self.assertEqual(task.status().accepted, 0)
            self.assertFalse(any(t.is_alive() for t in task.threads))
