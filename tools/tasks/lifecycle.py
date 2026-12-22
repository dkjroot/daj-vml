"""Finite reference model of one DAJ queue owner, one worker and its scope.

Each method is one indivisible step. Job indices are admission order. The
history is retained for inspection, not a proposed runtime representation.
There are no threads, timers, I/O or scheduler assumptions in this model.
"""
from dataclasses import dataclass, replace

LIVE = ("working", "waiting", "guaranteed", "committing")
SETTLED = ("completed", "failed", "cancelled", "trapped", "recovery")
PHASES = ("running", "draining", "interrupting", "closing", "finished")


@dataclass(frozen=True)
class Worker:
    capacity: int
    outcomes: int
    phase: str = "running"
    jobs: tuple[str, ...] = ()
    cause: str = ""
    registered: bool = False
    fired: bool = False
    joined: bool = False
    collected: int = 0

    @classmethod
    def start(cls, capacity, *, outcomes=3, registered=False, fired=False):
        if any(type(n) is not int or n < 1 for n in (capacity, outcomes)):
            raise ValueError("reserve queue and outcome capacity before launch")
        worker = cls(capacity, outcomes, registered=registered, fired=fired)
        return worker.stop("condition") if registered and fired else worker

    def status(self):
        waiting = None
        if "waiting" in self.jobs:
            waiting = "reply"
        elif self.phase == "running" and all(job in SETTLED for job in self.jobs):
            waiting = "input"
        return (self.phase, self.jobs.count("queued"),
                sum(job in LIVE for job in self.jobs), self.cause, waiting)

    def offer(self, value):
        """Only acceptance transfers the value. The model retains its index."""
        if self.phase != "running":
            return self, "closed", value
        if self.jobs.count("queued") == self.capacity or len(self.jobs) - self.collected == self.outcomes:
            return self, "full", value
        return replace(self, jobs=self.jobs + ("queued",)), "accepted", None

    def collect(self):
        if self.joined:
            raise ValueError("join right already consumed")
        if self.collected == len(self.jobs) or self.jobs[self.collected] not in SETTLED:
            return self, None
        return replace(self, collected=self.collected + 1), self.jobs[self.collected]

    def stop(self, reason="owner"):
        if self.phase != "running":
            return self
        return replace(self, phase="draining", cause=reason)

    def signal(self):
        if self.phase != "running":
            return self
        state = replace(self, fired=True)
        return state.stop("condition") if state.registered else state

    def close_when(self):
        if self.phase != "running":
            return self
        state = replace(self, registered=True)
        return state.stop("condition") if state.fired else state

    def interrupt(self):
        if self.phase not in ("running", "draining"):
            return self
        jobs = tuple("cancelled" if job == "queued" else job for job in self.jobs)
        return replace(self, jobs=jobs, phase="interrupting", cause=self.cause or "interrupt")

    def _set(self, i, job):
        return replace(self, jobs=self.jobs[:i] + (job,) + self.jobs[i + 1:])

    def steps(self):
        """All enabled worker steps, independent of any owner's next action."""
        active = next((i for i, job in enumerate(self.jobs) if job in LIVE), None)
        if active is not None:
            job = self.jobs[active]
            if job == "guaranteed":
                yield "finish", self._set(active, "completed")
            elif job == "committing":
                yield "committed", self._set(active, "completed")
                yield "aborted", self._set(active, "failed")
                yield "handoff", self._set(active, "recovery")
            elif self.phase == "interrupting":
                yield "safe point", self._set(active, "cancelled")
                yield "finish", self._set(active, "completed")
                yield "failure", self._set(active, "failed")
                yield "trap", self._set(active, "trapped")
            elif job == "waiting":
                # A drain wakes the wait. The adapter must settle it within
                # the shutdown budget, either with a reply or with a timeout.
                yield "reply", self._set(active, "completed")
                yield "timeout", self._set(active, "failed")
            else:
                if self.phase == "running":
                    yield "wait", self._set(active, "waiting")
                yield "finish", self._set(active, "completed")
                yield "failure", self._set(active, "failed")
                yield "commit", self._set(active, "committing")
                yield "trap", self._set(active, "trapped").stop("trap").interrupt()
        elif "queued" in self.jobs:
            i = self.jobs.index("queued")
            yield "dispatch", self._set(i, "working")
            yield "admit guarantee", self._set(i, "guaranteed")
        elif self.phase in ("draining", "interrupting"):
            yield "close", replace(self, phase="closing")
        elif self.phase == "closing":
            yield "cleanup", replace(self, phase="finished")

    def join(self):
        if self.joined:
            raise ValueError("join right already consumed")
        if self.phase != "finished":
            return self, None
        return replace(self, joined=True), self.jobs[self.collected:]
