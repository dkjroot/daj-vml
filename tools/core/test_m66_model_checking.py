"""Milestone 66: Bounded finite-state `model` checks written in DAJ (`daj check --model`),
porting `tools/tasks/lifecycle.py` to DAJ with exact reachable-state equivalence and
shortest-trace detection on a seeded out-of-order outcome-release bug.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import unittest
from contextlib import redirect_stdout

import daj
from fmt import format_source
from grammar import DAJ_GBNF, accepts_daj_v0, validate_gbnf
from library_io import read
from model_check import check_models_in_source

TASKS_DIR = Path(__file__).resolve().parent.parent / "tasks"
if str(TASKS_DIR) not in sys.path:
    sys.path.append(str(TASKS_DIR))
from lifecycle import Worker  # noqa: E402


def _explore_python_reference_lifecycle() -> set:
    """Exhaustively explore `tools/tasks/lifecycle.py` `Worker.start(2, outcomes=3)` with max 3 jobs."""
    todo = [Worker.start(2, outcomes=3)]
    seen = set()
    while todo:
        state = todo.pop()
        if state in seen:
            continue
        seen.add(state)
        next_states = [state.stop(), state.interrupt(), state.signal(), state.close_when()]
        if len(state.jobs) < 3:
            offered, res, _ = state.offer(42)
            if res == "accepted":
                next_states.append(offered)
        if not state.joined:
            collected, _ = state.collect()
            next_states.append(collected)
            joined, _ = state.join()
            next_states.append(joined)
        next_states.extend(after for _, after in state.steps())
        for nxt in next_states:
            if nxt not in seen:
                todo.append(nxt)
    return seen


class BoundedModelCheckingTests(unittest.TestCase):

    def test_ported_daj_lifecycle_model_matches_python_reference_state_count_and_cli(self):
        model_path = Path(__file__).resolve().parent / "examples" / "models" / "task_lifecycle.daj"
        src = read(model_path)
        self.assertTrue(validate_gbnf(DAJ_GBNF)["valid"])
        self.assertEqual(src, format_source(src))
        self.assertTrue(accepts_daj_v0(src))

        # 1. Compare reachable state space against hand-written Python `tools/tasks/lifecycle.py`!
        py_states = _explore_python_reference_lifecycle()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = daj.main(["check", str(model_path), "--model", "--json"])
        self.assertEqual(rc, 0)
        rep = json.loads(buf.getvalue())
        self.assertEqual(rep["status"], "holds_within_bounds")
        self.assertFalse(rep["counts_as_unbounded_proof"])
        m_rep = rep["models"][0]
        self.assertEqual(m_rep["model"], "TaskLifecycle")
        self.assertEqual(m_rep["bounds"], {"max_queue": 2, "max_outcomes": 3, "max_jobs": 3})
        self.assertIn("max_queue=2, max_outcomes=3, max_jobs=3", m_rep["bounds_summary"])
        # Exact bijection with Python lifecycle.py state space!
        self.assertEqual(m_rep["states_explored"], len(py_states))
        self.assertGreater(m_rep["transitions_explored"], m_rep["states_explored"])
        self.assertIn("clean_join_three_jobs", m_rep["goals_reached"])

    def test_seeded_out_of_order_outcome_release_bug_yields_shortest_trace(self):
        model_path = Path(__file__).resolve().parent / "examples" / "models" / "task_lifecycle.daj"
        src = read(model_path)

        # Seeded bug: allow `can_collect` to release outcome capacity whenever *any* uncollected job
        # (`s.collected` OR a later cancelled/settled job `s.collected + 1`) has settled, advancing
        # `collected` out of FIFO admission order while `jobs[s.collected]` is still `working`!
        buggy_can_collect = (
            "fn can_collect(s: WorkerState) -> r: bool\n"
            "  post r => s.collected < s.admitted\n"
            "{\n"
            "  let head_done: bool = s.collected < s.admitted and s.jobs[s.collected] >= 6 and s.jobs[s.collected] <= 10;\n"
            "  let next_done: bool = s.collected + 1 < s.admitted and s.jobs[s.collected + 1] >= 6 and s.jobs[s.collected + 1] <= 10;\n"
            "  not s.joined and (head_done or next_done)\n"
            "}"
        )
        orig_can_collect = (
            "fn can_collect(s: WorkerState) -> r: bool\n"
            "  post r == (not s.joined and s.collected < s.admitted and s.jobs[s.collected] >= 6 and s.jobs[s.collected] <= 10)\n"
            "{\n"
            "  not s.joined and s.collected < s.admitted and s.jobs[s.collected] >= 6 and s.jobs[s.collected] <= 10\n"
            "}"
        )
        self.assertIn(orig_can_collect, src)
        buggy_src = src.replace(orig_can_collect, buggy_can_collect)

        rep_bug = check_models_in_source(buggy_src, module_name="task_lifecycle_buggy")
        self.assertEqual(rep_bug["status"], "failed")
        m_bug = rep_bug["models"][0]
        self.assertEqual(m_bug["status"], "invariant_violated")
        self.assertEqual(m_bug["failed_invariant"], "fifo_admission_collection")
        # Exact shortest 5-step trace:
        # 1. owner_offer (job 0 queued)
        # 2. worker_dispatch (job 0 working/guaranteed)
        # 3. owner_offer (job 1 queued)
        # 4. owner_interrupt (job 0 still live, job 1 cancelled -> settled out of order!)
        # 5. owner_collect (buggy out-of-order release while job 0 is still live!)
        self.assertEqual(m_bug["trace_steps"], 5)
        steps_taken = [entry["step"] for entry in m_bug["shortest_trace"]]
        self.assertEqual(steps_taken[0], "init")
        self.assertEqual(steps_taken[-1], "owner_collect")
        self.assertEqual(len(steps_taken), 6)


if __name__ == "__main__":
    unittest.main()
