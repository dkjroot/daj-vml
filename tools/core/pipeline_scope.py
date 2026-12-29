"""Multi-stage task pipelines, static wait-graph cycle & sender-retention prover, ordered collectors, and `par_eval`."""

from collections import deque
from copy import deepcopy
from dataclasses import dataclass
from threading import Condition, Thread

from tree import At, Diagnostic


@dataclass(frozen=True)
class WaitEdge:
    waiter: str
    awaited: str
    reason: str


def prove_wait_graph_acyclic(
    nodes: list[str],
    edges: list[WaitEdge],
    *,
    nonblocking_nodes: set[str] | None = None,
    open_senders_on_join: list[tuple[str, str, str]] | None = None,
) -> dict:
    """Prove every internal wait descends in a common well-founded order (`language.md` §11.5).

    `open_senders_on_join`: triples `(parent, joined_worker, unsealed_channel)` where `parent` calls
    blocking `join(joined_worker)` while still holding an open sender that `joined_worker` drains!
    That induces `joined_worker -> parent` alongside `parent -> joined_worker`, forming a wait cycle!
    """
    nonblocking_nodes = nonblocking_nodes or set()
    all_edges = list(edges)

    for parent, worker, ch_name in (open_senders_on_join or []):
        all_edges.append(WaitEdge(parent, worker, f"join({worker})"))
        all_edges.append(WaitEdge(worker, parent, f"receive({ch_name}) waits for {parent} to close sender"))

    for e in all_edges:
        if e.waiter in nonblocking_nodes:
            raise Diagnostic(
                "E-NONBLOCKING-WAIT",
                At(1, 1),
                f"@nonblocking component '{e.waiter}' cannot perform blocking wait '{e.reason}' on '{e.awaited}'",
            )
        if e.waiter not in nodes or e.awaited not in nodes:
            raise Diagnostic("E-UNKNOWN-WAIT", At(1, 1), f"wait edge references undeclared task {e}")

    adj: dict[str, list[tuple[str, str]]] = {n: [] for n in nodes}
    indeg: dict[str, int] = {n: 0 for n in nodes}
    for e in all_edges:
        adj[e.waiter].append((e.awaited, e.reason))
        indeg[e.awaited] += 1

    # Kahn's topological sort + cycle witness extraction
    q = deque(n for n in nodes if indeg[n] == 0)
    topo: list[str] = []
    while q:
        u = q.popleft()
        topo.append(u)
        for v, _ in adj[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)

    if len(topo) != len(nodes):
        # Prune downstream sinks (outdegree 0 within remaining) so every node left has >= 1 outgoing edge in remaining!
        remaining = set(nodes) - set(topo)
        while True:
            sinks = [u for u in remaining if not any(v in remaining for v, _ in adj[u])]
            if not sinks:
                break
            remaining.difference_update(sinks)
        start = sorted(remaining)[0]
        visited_idx: dict[str, int] = {}
        path: list[str] = []
        cur = start
        while cur not in visited_idx:
            visited_idx[cur] = len(path)
            path.append(cur)
            cur = next(v for v, _ in adj[cur] if v in remaining)
        cycle = path[visited_idx[cur]:] + [cur]
        raise Diagnostic(
            "E-WAIT-CYCLE",
            At(1, 1),
            f"blocking wait cycle detected: {' -> '.join(cycle)}",
        )

    rank = {n: len(topo) - idx for idx, n in enumerate(topo)}
    for e in all_edges:
        assert rank[e.waiter] > rank[e.awaited]
    return {"acyclic": True, "order": topo, "ranks": rank, "edges_checked": len(all_edges)}


def par_eval(fn_left, arg_left, fn_right, arg_right) -> tuple[object, object]:
    """`par(f(x), g(y))`: run pure work on owned deep-copied inputs concurrently, returning results in argument order!"""
    owned_l = deepcopy(arg_left)
    owned_r = deepcopy(arg_right)
    box: list[object] = [None, None]
    errs: list[BaseException | None] = [None, None]

    def run_side(idx: int, fn, val):
        try:
            box[idx] = fn(val)
        except BaseException as exc:  # noqa: BLE001
            errs[idx] = exc

    t0 = Thread(target=run_side, args=(0, fn_left, owned_l))
    t1 = Thread(target=run_side, args=(1, fn_right, owned_r))
    t0.start()
    t1.start()
    t0.join()
    t1.join()
    if errs[0] is not None:
        raise errs[0]
    if errs[1] is not None:
        raise errs[1]
    return box[0], box[1]


class BoundedChannel:
    """Bounded FIFO channel with indivisible admission, close latch, and accounting (`accepted == queued + active + settled`)."""

    def __init__(self, name: str, capacity: int):
        if not 1 <= capacity <= 1024:
            raise ValueError("capacity must be 1..1024")
        self.name = name
        self.capacity = capacity
        self._cond = Condition()
        self._queue: deque[tuple[int, object]] = deque()
        self._sealed = False
        self.accepted = 0
        self.active = 0
        self.settled = 0

    def snapshot(self) -> dict:
        with self._cond:
            queued = len(self._queue)
            assert self.accepted == queued + self.active + self.settled
            return {
                "name": self.name,
                "sealed": self._sealed,
                "accepted": self.accepted,
                "queued": queued,
                "active": self.active,
                "settled": self.settled,
            }

    def offer(self, item: object, *, seq: int | None = None) -> dict:
        with self._cond:
            if self._sealed:
                return {"status": "closed", "returned": item}
            if len(self._queue) >= self.capacity:
                return {"status": "full", "returned": item}
            assigned = self.accepted if seq is None else seq
            self.accepted += 1
            self._queue.append((assigned, deepcopy(item)))
            self._cond.notify()
            return {"status": "accepted", "seq": assigned}

    def seal(self):
        with self._cond:
            self._sealed = True
            self._cond.notify_all()

    def take(self) -> tuple[int, object] | None:
        with self._cond:
            while not self._queue and not self._sealed:
                self._cond.wait()
            if not self._queue:
                return None
            item = self._queue.popleft()
            self.active += 1
            return item

    def mark_settled(self):
        with self._cond:
            self.active -= 1
            self.settled += 1
            self._cond.notify_all()


class SequenceOrderedCollector:
    """Collects out-of-order worker completions and releases them strictly in admission order (`seq = 0, 1, ...`)."""

    def __init__(self, max_outcomes: int):
        self.max_outcomes = max_outcomes
        self._cond = Condition()
        self._pending: dict[int, object] = {}
        self._next_seq = 0
        self.collected: list[object] = []

    def put(self, seq: int, value: object):
        with self._cond:
            self._pending[seq] = deepcopy(value)
            while self._next_seq in self._pending:
                self.collected.append(self._pending.pop(self._next_seq))
                self._next_seq += 1
            self._cond.notify_all()


class TwoStagePipeline:
    """Producer -> Stage1 pool -> internal BoundedChannel -> Stage2 pool -> SequenceOrderedCollector.

    Enforces:
    1. Static wait-graph acyclicity before launch,
    2. Pipeline-ordered drain on exit (seal Stage 1 -> join Stage 1 -> seal Stage 2 -> join Stage 2 -> collect all),
    3. Accounting invariant `accepted == queued + active + settled` on both channels!
    """

    def __init__(self, stage1_fn, stage2_fn, *, workers1: int = 2, workers2: int = 2, capacity: int = 32):
        # Verify wait graph before launching any thread!
        prove_wait_graph_acyclic(
            ["owner", "stage1", "stage2", "collector"],
            [
                WaitEdge("owner", "stage1", "join(stage1) after sealing ch1"),
                WaitEdge("owner", "stage2", "join(stage2) after stage1 seals ch2"),
                WaitEdge("stage1", "stage2", "forward to ch2"),
                WaitEdge("stage2", "collector", "deliver sequenced outcome"),
            ],
        )
        self.ch1 = BoundedChannel("ch1", capacity)
        self.ch2 = BoundedChannel("ch2", capacity)
        self.collector = SequenceOrderedCollector(capacity * 4)
        self._stage1_fn = stage1_fn
        self._stage2_fn = stage2_fn
        self._t1 = [Thread(target=self._worker1) for _ in range(workers1)]
        self._t2 = [Thread(target=self._worker2) for _ in range(workers2)]
        self._started = False
        self.clean = False

    def start(self):
        for t in (*self._t1, *self._t2):
            t.start()
        self._started = True
        return self

    def submit(self, item: object) -> dict:
        return self.ch1.offer(item)

    def _worker1(self):
        while True:
            job = self.ch1.take()
            if job is None:
                return
            seq, payload = job
            try:
                mid = self._stage1_fn(payload)
                # Internal channel capacity >= accepted batch; block-free handoff
                res = self.ch2.offer(mid, seq=seq)
                if res["status"] != "accepted":
                    raise RuntimeError(f"downstream channel unexpectedly {res['status']}")
            finally:
                self.ch1.mark_settled()

    def _worker2(self):
        while True:
            job = self.ch2.take()
            if job is None:
                return
            seq, mid = job
            try:
                out = self._stage2_fn(mid)
                self.collector.put(seq, out)
            finally:
                self.ch2.mark_settled()

    def close_and_drain(self) -> list[object]:
        """Drain pipeline from producers toward consumers (`language.md` §11.4): never cut downstream before upstream finishes!"""
        # 1. Seal external input channel first
        self.ch1.seal()
        # 2. Wait for all Stage 1 producers to drain and hand off to Stage 2
        for t in self._t1:
            t.join()
        # 3. Now that last producer closed, seal Stage 2 channel and join Stage 2
        self.ch2.seal()
        for t in self._t2:
            t.join()
        s1 = self.ch1.snapshot()
        s2 = self.ch2.snapshot()
        self.clean = (
            s1["queued"] == 0 and s1["active"] == 0 and s1["accepted"] == s1["settled"]
            and s2["queued"] == 0 and s2["active"] == 0 and s2["accepted"] == s1["accepted"]
            and len(self.collector.collected) == s1["accepted"]
            and not any(t.is_alive() for t in (*self._t1, *self._t2))
        )
        if not self.clean:
            raise RuntimeError("unclean pipeline shutdown")
        return list(self.collector.collected)
