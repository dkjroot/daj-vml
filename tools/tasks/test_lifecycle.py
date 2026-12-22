"""Check every reachable ordering within the small model's bounds."""
import unittest

from lifecycle import LIVE, PHASES, SETTLED, Worker


def step(state, name):
    return dict(state.steps())[name]


class Lifecycle(unittest.TestCase):
    def test_full_and_closed_return_ownership(self):
        worker = Worker.start(1)
        item = object()
        accepted, result, returned = worker.offer(item)
        self.assertEqual((result, returned), ("accepted", None))
        self.assertEqual(accepted.offer(item), (accepted, "full", item))
        sealed = accepted.stop()
        self.assertEqual(sealed.offer(item), (sealed, "closed", item))
        self.assertEqual(sealed.status(), ("draining", 1, 0, "owner", None))
        self.assertEqual(sealed.interrupt().jobs, ("cancelled",))

    def test_outcome_space_is_reserved_before_acceptance(self):
        self.assertRaises(ValueError, Worker.start, 0)
        self.assertRaises(ValueError, Worker.start, 1, outcomes=0)
        worker = Worker.start(1, outcomes=1).offer(1)[0]
        worker = step(step(worker, "dispatch"), "finish")
        self.assertEqual(worker.status()[1:3], (0, 0))
        self.assertEqual(worker.offer(2), (worker, "full", 2))
        self.assertEqual(step(step(worker.stop(), "close"), "cleanup").join()[1], ("completed",))
        worker, result = worker.collect()
        self.assertEqual(result, "completed")
        self.assertEqual(worker.collect(), (worker, None))
        worker, result, _ = worker.offer(2)
        self.assertEqual(result, "accepted")
        self.assertEqual(step(step(worker.interrupt(), "close"), "cleanup").join()[1], ("cancelled",))

    def test_close_registration_cannot_miss_signal(self):
        worker = Worker.start(1)
        at_start = Worker.start(1, registered=True, fired=True)
        self.assertEqual(worker.signal().close_when(), at_start)
        self.assertEqual(worker.close_when().signal(), at_start)
        self.assertEqual(at_start.offer(7)[1:], ("closed", 7))
        self.assertEqual(list(worker.steps()), [])  # empty, still open
        self.assertEqual(step(worker.stop("producer"), "close").phase, "closing")

    def test_control_wakes_a_waiter_with_a_full_queue(self):
        idle = Worker.start(1)
        self.assertEqual(idle.status()[-1], "input")
        active = step(idle.offer(1)[0], "dispatch")
        waiting = step(active, "wait").offer(2)[0]
        self.assertEqual(waiting.status()[-1], "reply")
        self.assertEqual(waiting.offer(3)[1], "full")
        self.assertEqual(step(waiting.stop(), "timeout").jobs, ("failed", "queued"))
        self.assertEqual(step(waiting.interrupt(), "safe point").jobs,
                         ("cancelled", "cancelled"))

    def test_stop_drains_and_join_waits_for_cleanup(self):
        queued = Worker.start(1).offer(7)[0]
        active = step(queued.stop(), "dispatch")
        closing = step(step(active, "finish"), "close")
        self.assertEqual(closing.join(), (closing, None))
        done = step(closing, "cleanup")
        joined, results = done.join()
        self.assertEqual(results, ("completed",))
        self.assertRaises(ValueError, joined.join)

    def test_interrupt_preserves_guarantee_and_uncertain_commit(self):
        queued = Worker.start(1).offer(1)[0]
        ordinary = step(queued, "dispatch")
        guaranteed = step(queued, "admit guarantee")
        committing = step(ordinary, "commit")
        self.assertEqual(step(ordinary.interrupt(), "safe point").jobs, ("cancelled",))
        self.assertEqual(step(guaranteed.interrupt(), "finish").jobs, ("completed",))
        self.assertEqual(step(committing.interrupt(), "handoff").jobs, ("recovery",))
        self.assertEqual(step(ordinary, "finish").interrupt().jobs, ("completed",))
        self.assertEqual(step(ordinary.offer(2)[0], "trap").jobs, ("trapped", "cancelled"))

    def test_interleavings(self):
        # One worker, two waiting slots, three accepted jobs at most.
        # Failed offers, reads and repeated signals are stuttering steps.
        todo = [Worker.start(2)]
        seen = set()
        while todo:
            state = todo.pop()
            if state in seen:
                continue
            seen.add(state)
            phase, queued, active, _, waiting = state.status()
            settled = sum(job in SETTLED for job in state.jobs)
            self.assertEqual(len(state.jobs), queued + active + settled)
            self.assertLessEqual(active, 1)
            self.assertLessEqual(queued, state.capacity)
            if phase != "running":
                self.assertEqual(waiting, "reply" if "waiting" in state.jobs else None)
            if phase in ("closing", "finished"):
                self.assertEqual(queued + active, 0)
            if phase == "interrupting":
                self.assertEqual(queued, 0)
            self.assertEqual(state.stop().stop(), state.stop())
            self.assertEqual(state.interrupt().stop(), state.interrupt())
            self.assertEqual(state.interrupt().interrupt(), state.interrupt())
            if state.registered and state.fired:
                self.assertNotEqual(phase, "running")

            control = [state.stop(), state.interrupt(), state.signal(), state.close_when()]
            offered, result, _ = state.offer(42)
            if phase != "running":
                self.assertEqual(result, "closed")
            elif queued >= 2 or len(state.jobs) - state.collected >= 3:
                self.assertEqual(result, "full")
            else:
                self.assertEqual(result, "accepted")
                self.assertEqual(offered.jobs, (*state.jobs, "queued"))
            if len(state.jobs) < 3:
                control.append(offered)
            if not state.joined:
                collected, result = state.collect()
                if result is not None:
                    self.assertEqual(result, state.jobs[state.collected])
                control.append(collected)
                joined, outcomes = state.join()
                self.assertEqual(outcomes is not None, phase == "finished")
                control.append(joined)

            moves = list(state.steps())
            if phase not in ("running", "finished"):
                self.assertTrue(moves, state)
            for action, after in moves:
                if action in ("dispatch", "admit guarantee"):
                    self.assertIn(phase, ("running", "draining"))
                    self.assertIn(after.jobs[state.jobs.index("queued")], LIVE)
                if phase != "running":
                    self.assertLess(remaining(after), remaining(state))
            for after in control + [child for _, child in moves]:
                self.assertGreaterEqual(PHASES.index(after.phase), PHASES.index(phase))
                if after is not offered:
                    self.assertEqual(len(after.jobs), len(state.jobs))
                if phase != "running":
                    self.assertLessEqual(remaining(after), remaining(state))
                for i, old in enumerate(state.jobs):
                    if old in SETTLED:
                        self.assertEqual(after.jobs[i], old)
                if after not in seen:
                    todo.append(after)
        self.assertTrue(any(state.joined and len(state.jobs) == 3 for state in seen))


def remaining(state):
    """Upper bound on worker steps after admission closes."""
    costs = {"queued": 3, "working": 2, "committing": 1, "guaranteed": 1, "waiting": 1}
    cleanup = {"closing": 1, "finished": 0}.get(state.phase, 2)
    return cleanup + sum(costs.get(job, 0) for job in state.jobs)
