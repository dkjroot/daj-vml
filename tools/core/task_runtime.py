"""Trusted scheduler for a checked, flat DAJ scope. No application callbacks."""

from collections import deque
from dataclasses import dataclass
from threading import Condition, Event, Thread
from time import monotonic


class Cancelled(Exception):
    """Raised by the interpreter only at cancellable safe points."""


@dataclass(frozen=True)
class Outcome:
    sequence: int
    kind: str
    value: object


@dataclass(frozen=True)
class Offer:
    kind: str
    sequence: int | None = None
    returned: object = None


@dataclass(frozen=True)
class Status:
    phase: str
    cause: str
    queued: int
    active: int
    settled: int
    accepted: int
    collected: int
    waiting_input: int
    waiting_reply: int
    joined: bool


class Task:
    """The scope condition serialises control, dispatch and accounting only."""

    def __init__(self, owner, plan, blocked):
        self.owner, self.plan = owner, plan
        self.cv = owner.cv
        self.conditions = {plan.event} if plan.event else set()
        self.phase, self.cause = "created", ""
        self.pending = deque()
        self.results = {}
        self.accepted = self.collected = self.active = 0
        self.waiting_input = self.waiting_reply = 0
        self.blocked = blocked
        self.cancel = Event()
        self.threads = []
        self.live = 0
        self.joined = False

    def status(self):
        with self.cv:
            return Status(self.phase, self.cause, len(self.pending), self.active,
                          self.collected + len(self.results), self.accepted, self.collected,
                          self.waiting_input, self.waiting_reply, self.joined)

    def _admit(self, value):
        sequence = self.accepted
        self.pending.append((sequence, value))
        self.accepted += 1
        self.cv.notify_all()
        return Offer("accepted", sequence)

    def offer(self, value):
        # Snapshot and check before the admission decision. Never trust an
        # earlier status sample or let aliases into a worker's input.
        owned = self.plan.handler.prepare(value)
        with self.cv:
            if self.phase != "running":
                return Offer("closed", returned=value)
            if (len(self.pending) == self.plan.queue
                    or self.accepted - self.collected == self.plan.outcomes):
                return Offer("full", returned=value)
            return self._admit(owned)

    def close_when(self, event):
        with self.cv:
            if self.phase == "running":
                self.conditions.add(event)
                if event in self.owner.fired:
                    self.stop(event)

    def stop(self, cause="owner"):
        with self.cv:
            if self.phase == "running":
                self.phase, self.cause = "draining", cause
                self.cv.notify_all()

    def interrupt(self, cause="interrupt"):
        with self.cv:
            if self.phase in ("running", "draining"):
                self.phase, self.cause = "interrupting", self.cause or cause
                self.cancel.set()
                while self.pending:
                    seq, value = self.pending.popleft()
                    self.results[seq] = Outcome(seq, "cancelled", value)
                self.cv.notify_all()

    def resume_replies(self):
        with self.cv:
            self.blocked = False
            self.cv.notify_all()

    def _take(self):
        with self.cv:
            while not self.pending and self.phase == "running":
                self.waiting_input += 1
                self.cv.notify_all()
                try:
                    self.cv.wait_for(lambda: self.pending or self.phase != "running")
                finally:
                    self.waiting_input -= 1
            if not self.pending:
                return None
            self.active += 1
            return self.pending.popleft()

    def _work(self):
        try:
            while (job := self._take()) is not None:
                seq, value = job
                try:
                    kind, answer = self.plan.handler.run(value, self.cancel)
                    outcome = Outcome(seq, kind, answer)
                except Cancelled:
                    outcome = Outcome(seq, "cancelled", value)
                except BaseException as exc:
                    outcome = Outcome(seq, "trapped", type(exc).__name__)
                with self.cv:
                    if outcome.kind == "trapped":
                        self.owner.interrupt("trap", self.plan.name, seq)
                    elif self.blocked and self.phase == "running":
                        # Simulated transport. On seal, bypass it and return
                        # the actual result to the owner via its reserved slot.
                        self.waiting_reply += 1
                        self.cv.notify_all()
                        try:
                            self.cv.wait_for(lambda: not self.blocked or self.phase != "running")
                        finally:
                            self.waiting_reply -= 1
                    self.active -= 1
                    self.results[seq] = outcome
                    self.cv.notify_all()
        finally:
            with self.cv:
                self.live -= 1
                if not self.live:
                    self.phase = "closing"
                    self.conditions.clear()
                    self.blocked = False
                    # Logical cleanup is complete. Join still waits for the
                    # underlying threads to return before releasing resources.
                    self.phase = "finished"
                self.cv.notify_all()

    def collect(self, timeout=0):
        """Consume the oldest outcome. Never wait for an unsubmitted job."""
        with self.cv:
            if self.joined:
                raise ValueError("already joined")
            if self.collected == self.accepted:
                return None
            # A blocking collect with a held reply may depend on the owner.
            if timeout is None and self.blocked and self.phase == "running":
                raise ValueError("release replies or seal before waiting")
            self.cv.wait_for(lambda: self.collected in self.results or self.joined
                             or self.collected == self.accepted, timeout)
            if self.joined:
                raise ValueError("already joined")
            outcome = self.results.pop(self.collected, None)
            if outcome is not None:
                self.collected += 1
                self.cv.notify_all()
            return outcome

    def join(self, timeout=None):
        with self.cv:
            if self.joined:
                raise ValueError("join right already consumed")
            if self.phase == "created":
                raise ValueError("scope has not started")
            if self.phase == "running" and timeout is None:
                raise ValueError("seal the service before a blocking join")
        until = None if timeout is None else monotonic() + timeout
        for thread in self.threads:
            thread.join(None if until is None else max(0, until - monotonic()))
            if thread.is_alive():
                return None
        with self.cv:
            if self.joined:
                raise ValueError("join right already consumed")
            if (self.phase != "finished" or self.pending or self.active
                    or len(self.results) + self.collected != self.accepted):
                raise RuntimeError("unclean shutdown: missing job outcomes")
            remaining = tuple(self.results[i] for i in range(self.collected, self.accepted))
            self.results.clear()
            self.collected = self.accepted
            self.joined = True
            self.cv.notify_all()
            return remaining


class Scope:
    """One trusted Sched owner. Start and join belong to that owner alone."""

    def __init__(self, plan, inputs, *, fired=(), blocked=()):
        self.plan = plan
        self.cv = Condition()
        self.fired = set(fired)
        blocked = set(blocked)
        self.tasks = {p.name: Task(self, p, p.name in blocked) for p in plan.tasks}
        self.failure = None
        self.escalated = self.started = self.clean = False
        self.remaining = {}
        finite = {p.name for p in plan.tasks if not p.event}
        if type(inputs) is not dict or inputs.keys() != finite or blocked - self.tasks.keys():
            raise ValueError("supply exactly the finite job inputs and known blocked reply names")
        self.initial = {k: self.tasks[k].plan.handler.prepare(v) for k, v in inputs.items()}

    def __enter__(self):
        # Workers cannot dispatch until every launch has succeeded and all
        # initial conditions have been installed under this same lock.
        with self.cv:
            if self.started:
                raise ValueError("a scope cannot restart")
            self.started = True
            try:
                for name, task in self.tasks.items():
                    task.phase = "running"
                    for i in range(task.plan.workers):
                        thread = Thread(target=task._work, name=f"daj-{name}-{i}", daemon=False)
                        thread.start()
                        task.threads.append(thread)
                        task.live += 1
                    if task.plan.event and task.plan.event in self.fired:
                        task.stop(task.plan.event)
                for name, value in self.initial.items():
                    task = self.tasks[name]
                    task._admit(value)
                    task.stop("finite")
                self.initial.clear()
            except BaseException:
                for task in self.tasks.values():
                    if not task.live:
                        task.phase = "finished"
                self.interrupt("launch")
                # Release the control lock while waiting for worker teardown.
                self.cv.wait_for(lambda: not any(t.live for t in self.tasks.values()))
                for task in self.tasks.values():
                    task.join()
                raise
        return self

    def signal(self, event):
        with self.cv:
            self.fired.add(event)
            for task in self.tasks.values():
                if event in task.conditions:
                    task.stop(event)

    def interrupt(self, cause="interrupt", task=None, sequence=None):
        with self.cv:
            if cause in ("trap", "parent", "launch") and self.failure is None:
                self.failure = (cause, task, sequence)
            for child in self.tasks.values():
                child.interrupt(cause)

    def __exit__(self, exc_type, exc, traceback):
        with self.cv:
            if exc_type is not None:
                self.interrupt("parent")
            for task in self.tasks.values():
                task.stop("scope")
            if not self.cv.wait_for(lambda: not any(t.live for t in self.tasks.values()),
                                    self.plan.drain_ms / 1000):
                self.escalated = True
                self.interrupt("deadline")
        errors = []
        for name, task in self.tasks.items():
            if not task.joined:
                try:
                    self.remaining[name] = task.join()
                except RuntimeError as error:
                    # A broken host invariant must not skip unrelated joins.
                    errors.append(error)
        if errors:
            if exc is not None:
                raise BaseExceptionGroup("unclean shutdown", [exc, *errors])
            raise ExceptionGroup("unclean shutdown", errors)
        self.clean = True
