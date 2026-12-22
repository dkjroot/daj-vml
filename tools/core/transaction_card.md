# Single-store transactions, revision 1

- `@transactional spec Shelf` selects the transaction provider for an
  existing capability. `@atomic(s)` needs exclusive access to that store.
  Put exactly one expression in the outer body, `atomic &s { ... }`.
  Inside use ordinary DAJ block rules, including a final expression.
  Use the same variable s for staged reads and writes. Call ordinary
  helpers on it. No nested atomic block or transaction entry point.
- The changes list includes `s.audit`. The provider appends exactly one
  audit event on a fresh success. It publishes every staged change and
  the decision together. An escaping checked error, including a propagated
  error from try, discards all staged changes before checking postconditions.
  Each individual write still needs permission and a valid row.
- `@idempotent(key)` also needs `s.receipts[key]` in changes and a nominal
  u64 input named key. The provider handles all audit and receipt work.
  Never access them in the body. Never write your own retry loop. Use only
  the supplied helpers and constructs. The fresh call satisfies the DAJ
  postconditions. The host separately handles protocol outcomes.
- Keys are scoped to this store, caller and operation for the store lifetime.
  The first admitted attempt binds all arguments. Different payloads under
  that key fail. Replay a terminal result (including a domain error) before
  checking current state. Replay returns the original result with no new
  effects. A conflict, cancellation or restart abort allows a fresh attempt
  with the same arguments. Overlapping attempts cannot both publish.
- Each attempt has a separate transaction identity. Commit and rollback
  consume their handle even if the reply is lost. After an unknown outcome
  resolve the transaction identity. A missing decision proves nothing.
  Never finalise twice. A retry is a separate explicit client action.
- Plain `@idempotent` on pure T to T requires that the first result be a
  legal input and applying the function again leaves that result unchanged.
