# DAJ scope trial, revision 1

Use Rust-style DAJ. A scope source contains one declaration. The grammar
below uses uppercase placeholders for names and decimal integers. The
literal type name Sched is fixed. Replace placeholders with the requested
values. Do not output Markdown or comments when writing source.

```text
scope NAME(AUTHORITY: Sched) drain_ms MILLISECONDS {
  spawn JOB = FUNCTION;
  @service(EVENT)
  spawn POOL = FUNCTION(queue: Q, workers: W, outcomes: R);
}
```

- Include only the requested launches in the requested order. Mix and
  repeat the two forms freely. The host supplies the arguments separately.
  A plain spawn runs one job then ends. Every pool requires a close event.
  No detached workers, user-defined waits, joins or loops in this file.
- Names start with a lowercase letter. The authority, scope, task handles
  and events have distinct names except that services may share an event.
  Use only verified, pure, owned-value handlers. Even a read-only store
  loan is forbidden. These handlers qualify for @concurrent and @nonblocking.
  Both are checked function annotations. Neither goes on a spawn.
- Q counts waiting jobs only (1 to 1024), W workers (1 to 16), and R
  outstanding results (1 to 4096). At most 32 workers including single jobs.
  The scope exit drain budget is 0 to 60000 ms. Every successful send
  reserves an outcome until collected. A full queue or exhausted outcome
  budget returns full with the original input. After sealing it returns closed.
  Accepted equals queued plus active plus settled, including collected results.
- Close events latch, even before registration. Stop seals and drains.
  Interrupt seals, returns each queued input as cancelled and requests
  cancellation at safe points in checked work. A dispatched guaranteed
  call must finish. An already computed reply survives interruption.
  Neither stop nor interrupt can reopen admission. A timed-out join
  retains the join right. On scope exit stop all children, escalate to
  interruption at the drain deadline and join every child before returning.
- Function rules for reading questions only. Signed literals on either
  side get context from a typed operand. An explicit constant like i32(-5)
  must fit the named type even in a clause. For a checked atomic failure
  a postcondition observes the entry state. Changing only local review
  text leaves a version 2 store's code pin intact.
