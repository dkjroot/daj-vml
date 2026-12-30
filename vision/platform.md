# DAJ: the application platform

Status: draft vision, December 2026. The local order desk, Spec Studio and
paper-trading bot exercise parts of the proposed application platform.

This document describes how whole applications are built on DAJ: the
designer–LLM workflow, application architecture, UI, persistence, external
services, recovery, access rules, testing and module discovery. For the
thesis and roadmap, see the [overview](vision.md). For the language itself,
see [language.md](language.md).

Almost everything here is **libraries and tools written in DAJ**, built on
the six core features in [language.md section 9](language.md#9-core-features-for-applications):
capability state models, frames, atomic blocks, guarded data, specs as
separate artefacts, and tests with simulated capabilities. The rule from the
overview applies: if a promise can be checked using existing language
features, it belongs here, not in the language.

---

## 1. Platform pillars and targets

|Pillar|Target|
|-|-|
|Faithful to the approved spec|Check and approve a standalone DAJ spec before an implementation exists. Verify an original and a replacement implementation independently against that same revision.|
|Whole applications|An agent builds a usable application slice from its UI through persistent state to an external service adapter in DAJ, including recovery from an interrupted operation. The order dashboard in the [roadmap](vision.md#5-roadmap) is the first demonstration.|
|Game-style web UIs|DAJ can express a bespoke animated interaction on a free-form surface and equally capable keyboard, screen-reader and reduced-motion alternatives governed by the same application rules.|
|Responsive in use|On stated hardware, drag an order marker while chart updates arrive. Measure input-to-visible-response latency, 95th and 99th percentile frame times, and missed refresh deadlines at the target refresh rate, with all guarantees enforced.|
|Non-experts can steer it|A designer who doesn't read DAJ can approve a spec, understand each consequential decision put to them, and see in previews what they approved.|

### The order desk boundary

The [working example](../tools/core/README.md#verified-receipts) separates
the shop rules from the authority to perform I/O.

| Decision or action | Owner today |
|-|-|
| May a draft accept another line or be submitted? | DAJ `capacity` runs on both sides. |
| What does each item cost? | The host supplies catalogue data. The server runs DAJ search and pricing. The browser gets an independent price preview from the same quotation code. |
| Do all three views of the order agree? | DAJ `confirm` checks the server price, preview and worker quotes in order. A discrepancy on one line blocks the receipt even if the sums agree. |
| What totals can be shown or persisted? | DAJ `summarise` computes units, gross, net and savings. A valid totals record reconciles gross with net plus savings. |
| May this order be packed, dispatched or cancelled? | DAJ `advance` determines the available actions and checks the requested transition. |
| Has this request succeeded before? | The host looks up the token. DAJ `replay` compares the saved and incoming commands and returns fresh, replay or conflict. |
| Which version can be written? | DAJ `revise` checks creation, missing rows, stale versions and overflow. The atomic `record` stages the stage, version and total. |
| Which products change? | In stock mode the mapping selects the receipt lines. DAJ `adjust` checks and computes each new balance. |
| Who can publish a change? | The generated SQLite plan writes the order, selected balances, action receipt and audit event in a single transaction. DAJ `same_words` checks the order and both log readbacks. The runtime checks each stock key and count. |

The browser loads the type layout and validators emitted with each supported
module. It handles DOM input, presentation and device access. The server
decodes requests, binds product IDs to the trusted catalogue, dispatches
jobs, maps checked failures and decides when to invoke the database.
The database, adapters, compiler, solver and runtimes remain trusted.
A passing proof for a DAJ function cannot establish that its host called
it with the correct data or published only its approved result.

The [persistence runtime](../tools/core/storage_runtime.py) takes a SQLite write
reservation before looking up a token. Each fresh command selects one
order. Version zero represents an absent row. A present row must have
a positive u32 version. An update also names the expected version in
the SQL predicate and must affect exactly one row. A transaction must
account for three row changes plus one per distinct adjusted product
on its fresh connection. A second writer
uses a separate connection and observes the committed decision.

The [stock desk](../tools/core/README.md#reserve-stock) seeds a separate
database once. Each refresh reads orders and availability in one snapshot.
Counts on screen can go stale. The locked transaction decides whether
there is enough stock. It reads each required key once, accumulates
repeated lines in memory and guards the update with the original count.
The audit event includes each changed key and its old and new counts.
The runtime checks the workflow result against the actual cancellation
flag. Replaying a successful command bypasses the entire fold. A failed
reservation leaves the token free for a later attempt.

The adapter projects the selected row into the [Book model](../tools/core/examples/desk/book.daj).
The approval supplies the amount on creation. The workflow supplies
the target stage on update. Variable-length lines, keys and timestamps
are outside the projection. Before commit, the adapter reads back the
order ID, stage, version and full receipt, the token, command and reply,
and the token and audit event. The creation timestamp belongs to SQLite.
The comparison uses length-prefixed UTF-8 packed into little-endian u32
words with zero padding. The length distinguishes trailing zero bytes.
This is exact comparison under the trusted encoder and row selection.

The [declaration](core.md#declarative-persistence) determines the
physical names, field bindings and protected data. The compiler prepares
the generated statements against a temporary schema. SQLite's authoriser
checks reads, updated columns and table inserts at preparation time and
again on the live database. Statements use bound values and fresh
preparation. SQLite reports an insert at table granularity. The plan
checker separately checks the ordered insert columns. It also checks
which filters are required. SQLite's authoriser cannot establish row
identity or the meaning of a predicate.

The [shop layer](../tools/core/order_store.py) still decodes the command,
approves the initial document, selects the order key and supplies the
workflow target. The runtime takes the old state from the locked select
and the new state from the compiled atomic entry. A transaction must
finish its list, replay or complete write sequence. An incomplete write
rolls back. The SQL renderer, value codecs, plan interpreter, SQLite and
the connection setup remain trusted. Schema creation and layout metadata
are provider operations outside the application statement sets.

A private metadata table pins the layout and model type revision.
Stock mode also pins the line projection, adjustment and workflow revisions.
The runtime checks physical definitions and the pin under the transaction
lock. The [legacy allowlist](../tools/core/examples/desk/legacy.json)
recognises the previous order desk schemas by their normalised table
definitions and the original mapping. Opening an older shop can add
the missing audit table and the pin. No historical event is invented.
Unknown schemas or changed layouts require an explicit migration.

The browser keeps the outstanding command and token in memory until a
reply arrives. It offers an explicit retry after a transport failure.
Closing or reloading the tab loses that pending command. The server
retains successful decisions in the local database. Process termination
tests cover the two sides of commit with SQLite synchronous mode FULL.
Power failure, faulty storage and hostile changes to the database are
outside those tests.

## 2. The designer–LLM workflow

The designer describes the job in their own words. The LLM turns that request
into a formal spec, explains the whole spec in plain English, and highlights
choices that affect what the application will do. Where a choice involves a
consequential trade-off, the LLM explains the alternatives and asks the
designer to decide. Once the designer approves the spec, the LLM writes DAJ
that implements it.

```
describe ─► draft spec ─► explain + decisions ─► preview ─► approve revision
                ▲                                               │
                └──────────── designer revises ◄────────────────┤
                                                                ▼
                               implement ─► verify ─► test ─► release
```

1. **Describe.** The designer says what they want in ordinary language.
2. **Draft the spec.** The LLM writes a `spec` module ([language.md 9.5](language.md#95-specs-and-implementations)):
   data types with their validation rules, operations with contracts and
   frames, access rules, recovery rules, examples.
3. **Explain and decide.** `daj explain` renders the spec mechanically. The
   LLM writes the designer-facing explanation on top, checks it against the
   mechanical rendering, and pairs rules with examples. Before approval,
   [probe the spec](language.md#84-examples-and-spec-checks) for outcomes
   the designer may have overlooked. If the same failed rename can legally
   leave either the old title or the new one, show both states. Record the
   decision in the spec or its approved examples and rerun the checks.
   An example alone never excludes the other outcome. Consequential
   choices become explicit questions, each with the alternatives and what
   they mean in practice ("when the broker doesn't reply, should the app
   assume the order failed, or show it as unknown until you check?").
4. **Preview.** The designer tries working previews and simulated runs,
   including the awkward cases: slow services, lost replies, restarts.
5. **Approve.** `daj approve` records the spec revision the designer signed
   off.
6. **Implement and verify.** Resolve each required component against the
   library ([section 9](#9-module-discovery-and-registration)). The LLM
   writes and repairs only the missing parts until `daj verify` reports
   conformance to the approved revision.
7. **Test and release.** End-to-end tests with simulated services cover what
   the spec only partly describes. The release report says what was proved,
   under which assumptions, and what was only tested.

When the designer changes their mind, the spec changes first, producing a
new revision for approval. Implementations that still satisfy it stay; those
that don't fail verification on the cases where the old and new rules
differ.

**Where confidence comes from.** The designer judges intent with help
from the LLM and the tools ([overview](vision.md#3-the-confidence-model)). The
platform's job is to make that judgement small and well-supported: the
floor holds regardless, the verifier checks conformance, and the remaining
question, "is this what I meant?", is asked about a short spec with examples
and previews rather than thousands of lines of code.

### 2.1 From design decisions to DAJ rules

The designer and LLM refine the spec together until the relevant choices
have a formal meaning. DAJ must be able to express the resulting rules,
check an implementation against them and report exactly which rule failed.
The surrounding tools handle the conversation, plain-English review,
interactive previews and sign-off. Different tools can use the same DAJ spec
and verifier.

An application rule can span several calls and a restart. A broker can
accept an order just before its acknowledgement is lost. The chosen recovery
policy has to say which durable states and observations permit another
submission. An agent should be able to encode that rule, state any guarantees
it needs from the broker, and show a failing sequence of events if its
implementation submits again contrary to the rule. That's expressible with
the language's capability models and traces: the rule is a property of the
broker's `sent` trace and the store's state across the restart.

## 3. Application architecture

DAJ applications use one architecture, so that application behaviour is
pure, verifiable code and every effect is visible:

```
        ┌──────── events (input, replies, timers) ◄──── host capabilities
        ▼
   update(model, event) -> model, commands          (pure)
        │                      │
        ▼                      ▼
   view(model, time) -> scene   perform(command, &caps)   (frames say what each may do)
        │                      │
        ▼                      ▼
   host surface + accessibility tree     store, broker, network …
```

- **`update` is pure.** It takes the current model and an event and returns
  the new model and a list of commands. All the application's rules about
  behaviour live here, where they're easiest to verify.
- **`view` is pure.** It turns the model (and the current frame time, for
  animation) into a scene: drawing, layout and an accessibility tree.
- **`perform` runs commands** through capabilities. Each command handler has
  a frame, so "submitting a change sends exactly one order and touches
  nothing else" is checked, not hoped for.
- **Restart is just `init`.** The model is rebuilt from durable state, and
  recovery rules are contracts on `init` together with the store's model.

This makes UI rules verifiable. "Releasing the marker only proposes a price
and never submits" is a postcondition on `update`:

```daj
fn update(m: Model, e: Event) -> next: Model, cmds: []Command
  post e is released and m.release_mode == propose
       => not any c in cmds: c is submit_change(_, _)
  post all o in next.orders: o.submitted and not o.resolved => o.pending
```

The same `update` drives every presentation (pointer, keyboard, screen
reader, reduced motion), so the rule holds for all of them at once.

### 3.1 Application workers and shutdown

A web server is a useful test of the [task lifecycle](language.md#112-one-lifecycle).
The [shop demo](../tools/core/README.md#close-a-busy-shop) exercises the
queue and shutdown parts of this example with a simulated reply wait.
The listener and network protocol below are still design goals.
Give the application root one HTTP listener service, a bounded request
queue and a fixed maximum number of workers. Each request is a finite
job. Parse and compute on owned values. Use the narrowest capability
needed to publish the result. Keep the application's model under one
owner. Workers send it results labelled with the request and model
revision, so a late reply cannot overwrite a newer edit.

1. **Start.** Reserve space for work, responses and cleanup. Register
   the application close event before enabling the listener. If startup
   fails partway, interrupt and join the children already started.
2. **Accept.** Limit request size, queue depth, concurrent handlers and
   outstanding responses. On overload, refuse the request explicitly.
   A client disconnect wakes its handler and triggers the declared
   cancellation policy. It doesn't undo a submitted change.
3. **Stop.** On application close, stop accepting new requests, including
   requests on existing connections. Seal the queue at the admission
   boundary. Resolve the last arrival against that boundary exactly once.
   Wake idle workers and let accepted requests finish. Keep response and
   recovery services alive until the workers have handed off their results.
4. **Interrupt.** At the drain deadline, cancel unstarted work and wake
   blocked handlers. Allow admitted guarantees and bounded cleanup to
   complete. Record any unresolved external decision durably before
   releasing the capability required to recover it.
5. **Join.** Collect the listener, workers and remaining services in
   dependency order. Inspect every result. Release shared host resources
   only after their last user has joined.

Report job outcomes separately from shutdown. A failed request or a
durably recorded recovery obligation can coexist with a clean shutdown.
A live child, unaccounted request or failed hand-off cannot. The
application must report an unclean exit in those cases.

A long-running service can't make the application impossible to close.
For example, a host adapter that may block forever on a disconnected
client without any way to wake it cannot back this listener. Reject
that binding before launch. The same rule applies to a UI worker
waiting for a reply from an event loop that is about to stop.

## 4. User interfaces

### 4.1 A blank 2D surface

Designing a DAJ web UI should feel like having a blank 2D surface to work on.
The designer and agent can place, draw and animate things wherever the
interaction calls for them. Each application can develop its own visual
language. A text field can behave exactly as a web user expects alongside a
chart where objects have weight and respond continuously to a person's hand.
The surface describes creative freedom; the renderer is an implementation
choice.

On the trading chart, picking up an order marker makes it lift. It follows
the pointer as the person moves it and animates down when released. A crane
and a hand are two motifs the designer might try. The designer also decides
what release means: it could submit the change or leave a proposed price
ready for confirmation. Once a change is submitted, it stays visibly pending
until the broker reports an outcome. Finishing the landing animation can't
mark a price as accepted, because acceptance is a broker event in `update`,
not something `view` can decide.

### 4.2 Every way of using it matters equally

Design each way of using the application on its own terms. A screen-reader
user might select the order from a list, hear its current price, enter an
exact replacement and hear the outcome. That can be a complete design in its
own right. The test is whether the person has equally good control over the
order and can tell what happened. The same care applies to keyboard navigation
and reduced motion: selection, proposed price and pending status must remain
perceptible with movement reduced. Ordinary web interactions such as selecting
text still work.

Rules about what must be perceptible are contracts on `view` ("every pending
order appears as pending in the accessibility tree"), checked for every
presentation mode.

### 4.3 What the host provides

The UI library is DAJ. The host supplies a small set of capabilities:

|Capability|Provides|
|-|-|
|`Surface`|Draw shapes, text, images and layers; measure text; present a frame.|
|`Input`|Pointer, touch, keyboard and text-input events, with focus and IME support.|
|`Access`|Publish an accessibility tree and receive assistive-technology actions.|
|`Frames`|Frame timing for animation, and the user's reduced-motion preference.|

On the web these map to canvas or WebGPU plus DOM accessibility; natively to
the platform's windowing, input and accessibility APIs. The precise set is an
open question.

## 5. Persistence

### 5.1 Stores and frames

Durable data lives in store capabilities whose models describe what's stored
([language.md 9.1](language.md#91-capability-state-models)). Every operation
that changes durable state declares its frame
([language.md 9.2](language.md#92-frames-what-an-operation-may-change)).
Omission means preservation for state and prohibition for effects, on
success and on failure, including work done by helpers or delegated tasks.

For example, a rename contract might allow changes to the selected document's
title and modification time and one audit append for that document. Clearing
its body, renaming a second document or sending an email would each violate
the contract. Local scratch data is free to change. The frame says what is
permitted; a postcondition can require the new title and the audit entry on
success.

### 5.2 Atomic actions

The [SQLite exercise](../tools/core/README.md#interrupt-a-rename)
implements the [single-store protocol](core.md#single-store-transactions).
It validates the generation of the whole store, so two independent row
updates can conflict. The resulting conservative conflicts are acceptable
for this experiment. Finer validation must still cover every read used
to make a decision.

An action that changes durable state requires [`@atomic`](language.md#93-atomic-blocks)
by default. Its implementation can use an `atomic` block over one
[`@transactional` store](language.md#97-transactional-modules).
A rename publishes the title, version, audit entry and any request receipt
together. On ordinary failure none is published. An application that
intentionally permits partial progress needs a different explicit contract.

The store supplies `begin`, `commit`, `rollback` and `resolve`.
After a lost commit reply, retain the transaction identity and show
the outcome as unknown until the durable decision is established.
Rolling back a new transaction can't undo a previous commit.
A change spanning two independent stores requires a recovery workflow
with visible intermediate outcomes. Sending a notification is a separate
operation even if the intent to send was recorded atomically.

### 5.3 Stale-write protection

An update derived from a prior read of versioned data is conditional by
default. Its contract ties the expected version to the object read. The store
compares that version and applies the update as one atomic operation. If the
stored version has changed, the update leaves it intact and returns a
conflict the caller must handle. A merge or unconditional overwrite requires
an explicit policy in the application spec.

This needs no new syntax: the store's `put_if` operation and its model
express the relationship between the earlier read, the state at commit, the
permitted change and each possible result. The store supplies the atomic
primitive; the application defines what a merge means for its data. Document
formats, database schemas and merge algorithms can all evolve without
changing Core DAJ.

### 5.4 Schema changes

Stored data outlives versions of the app. A migration is an ordinary DAJ
operation from the old model to the new one, with a contract: every old value
maps to a valid new value (the new type's validation rule is a proof
obligation), and the migration's frame covers only the data it converts. A
release that changes a stored type without a verified migration doesn't
build.

## 6. External services and recovery

### 6.1 Retries need a guarantee

A caller, adapter or runtime may automatically repeat an effectful request
only when the operation's contract guarantees that repeating that same
logical request is safe under the conditions of the retry. The runtime never
retries on its own. Those conditions still apply after restart. Two
deliberately separate requests can have identical arguments, so repeat-safety
is about request identity, not argument equality.

For a rename with [`@idempotent(request)`](language.md#98-idempotence),
scope the key to the caller and operation. Bind it to the payload. Atomically
check and record its outcome with the title and audit entry. Enforce
uniqueness even if two workers see no receipt at first. Receipts for a
committed edit must be consulted before applying the version check again.

For example, a rename from version 7 commits version 8 and loses its
reply. A second editor then commits version 9. Replaying the first
request returns its receipt for version 8, leaves version 9 intact and
appends no audit entry. A new request based on version 7 conflicts.
Reusing the old key for another title fails. If the retention period
has ended, the client must reconcile the request before starting a
fresh one. Releasing protected data still requires [current
authorisation](#7-access-rules).

The first provider retains request bindings and decisions for the
store's lifetime. It records a terminal application rejection in the
retry metadata so a stale request cannot become a successful one later.
The protected documents and audit stay unchanged on rejection.
Cancellation and a rejected commit attempt have no terminal application
answer. A new attempt with the same payload may proceed after resolution.
This policy needs a retention and reconciliation design before supporting
expiry or migration.

### 6.2 Outcome unknown is an outcome

An external effect such as a broker order is governed by the guarantees of
the service receiving it. If acceptance is uncertain and the service offers
no way to deduplicate or resolve the request, the adapter returns an explicit
`outcome_unknown` variant, and the error rules of the language
([language.md 6.8](language.md#68-errors-cant-be-ignored)) force the
application to handle it. A timeout alone establishes neither failure nor
permission to resend.

### 6.3 Adapters

An adapter (for a broker, a payment service, an API) is a DAJ library that
wraps a network capability. It constructs requests, validates replies into
validated types, tracks what the application knows about each request, and
exposes a capability interface with its own model. The adapter's proof shows
that its operations match that model, given the service's documented
guarantees, which are stated as explicit assumptions in the report.

## 7. Access rules

The application spec defines who may do what with which data. The language
supplies one enforceable mechanism, guarded data
([language.md 9.4](language.md#94-guarded-data)); the platform supplies policy
libraries and patterns on top.

**Possessing a capability isn't permission.** Given a rule that only a
document's owner may read it, a handler serving Alice must establish that she
may receive the particular document selected. Possessing the capability to
query the store establishes only that the query itself is permitted.

**The restriction follows the information.** It flows through function calls,
derived values, task messages, storage and outputs. A title copied into a
search result, a count computed from private documents, and a log message
chosen by a branch on protected data can each disclose information. Each
release to a recipient needs a decision under the policy. When authorisation
depends on runtime facts, a checked decision must precede disclosure. Missing
evidence denies the operation safely. Any intentional release of a less
restricted result (an aggregate count, say) needs an explicit rule in the
spec.

**Recheck at disclosure by default.** Suppose Alice is allowed to export a
document when the request enters a queue. If the owner revokes her access
before the worker releases the file, the worker must withhold it. A retry is
another attempt at disclosure and follows the same rule. If the worker can't
establish current authority, the export fails safely. The host's release
operation orders disclosure and revocation so an intervening revocation can't
be missed.

**Exceptions are explicit.** An authorisation may survive revocation only
under an explicit application rule, for example allowing an accepted export
of a particular document version to finish for its original recipient. That
rule authorises only the disclosure it describes.

**At the edge of the system,** the spec states what data may leave, who may
receive it, and what the application must trust the recipient to enforce.
DAJ enforces the part of the path it controls.

## 8. Testing applications

Proofs come first; tests cover particular cases, integrations, and behaviour
the spec only partly describes ([language.md 9.6](language.md#96-tests)).

- **Unit tests** reproduce specific cases, such as a decoder failure using
  the exact bytes that triggered it.
- **End-to-end tests** exercise the built application through its ordinary
  interfaces with simulated capabilities. For the order dashboard: submit a
  change through the UI, delay the simulated broker reply, restart, and check
  what the user sees, what's stored and which requests the adapter sends.
- **Simulated services** come from capability models, so they behave exactly
  as the proofs assume, and they can be told to misbehave in the ways the
  model allows (drop a reply, accept late, return a conflict).
- **Concurrency and recovery tests** pause two workers between checking
  a request key and committing, drop the winning reply, then replay
  after restart. Check the final state, audit count and each caller's
  outcome. Cancel once before commit and once while its reply is in
  flight. Exercise [application shutdown](#31-application-workers-and-shutdown)
  with an empty queue, a full queue, a blocked response and a last arrival
  racing the close event. Every accepted request needs a final outcome.
  Verify that no child survives the scope.

Reports separate what was proved, and under which assumptions, from which
test cases ran and what environment they exercised. A passing test is
evidence for its observed case. An unproved mandatory access rule still
blocks release whatever the tests say.

## 9. Module discovery and registration

The [local Core library](../tools/core/README.md#use-verified-components)
implements the first part of this design for pure functions. It searches
by required declaration, checks substitutions, pins revisions and rejects
copies. The [Core rules](core.md#verified-composition) define what the
prototype can enforce. Effects, capabilities and deployment properties
below belong to the wider design.

The [Stage 0 evaluation kit](../tools/stage0/README.md) tests the decision
to reuse a component before there is a registry. Each reuse exercise
supplies its entire catalogue, including argument and result types.
The reader must be able to check a call from that interface alone.
For instance, `earliest` distinguishes any matching position from the
first match. A reader checks the chosen
contract, caller obligations and the steps that close the gap. This
cannot establish search quality, registration or enforcement at release.

DAJ provides a module discovery service and a small discovery skill an LLM
can load on demand. The skill searches by the task the agent needs to perform
and the contract it needs to satisfy. The service returns a shortlist with
each module's purpose, relevant exports, contract summary, required
capabilities and exact revision. The agent requests the full interface only
for promising candidates. A search hit is a lead; the selected contract must
satisfy the calling code's obligations.

**Choose by contract first.** Filter by required behaviour, parameter
modes, effects, resource bounds, permitted waits and execution target.
An operation that requires atomic publication can't use a candidate
that merely returns a checked error on partial success. Where the caller
allows failure, a stronger, infallible implementation can be used if its
results and all other obligations fit.

For otherwise suitable candidates, favour verified `@guaranteed`,
`@atomic` and `@idempotent` properties, especially for core components.
Show the relevant scope, such as the transaction domain or replay window.
Prefer a candidate that preserves every useful guarantee of another and
adds one without imposing stronger assumptions. Leave incomparable
choices visible. A counter increment shouldn't score badly for lacking
a law that would change its meaning. A claim that depends on a host
contract only applies on hosts that meet it.

**Reuse is a release requirement.** Every imported component must resolve
to a registered revision, including private dependencies. A project can
keep local types, functions and implementation details without turning
each of them into a separately distributed module. The unit of reuse
is a behaviour with a contract another caller can rely on.

**Consideration is mandatory. Sharing is optional.** A model must check
for an existing definition, consider the reusable pieces inside a change
and account for every new type and operation. Include validation rules
and error sets. Decide which pieces belong together. Give a reason for
keeping each private or proposing it for sharing. A small piece may be
specific to one customer, duplicate an existing capability, make a poor
interface on its own or require private dependencies. Record those
decisions locally. A candidate enters a local review list only.
Start private. A candidate needs an independent use for its exact
semantics and a review of every dependency. If a smaller, generalised
operation could be shared, suggest it separately and keep the original
implementation private.

Give the authoring agent a second job here. Look for a useful contract
that can stand alone with public types and synthetic examples. Search
for it, verify a missing piece locally and make the application use it.
For example, counters and sequence numbers both need an increment that
reports overflow. Neither needs to know about a document's title or
the service's conflict rules. Seed the common library from reviewed
examples like this. Track reuse by independent callers and avoid quotas
for nominations. A private project still benefits from a local catalogue
even if nothing ever leaves it.

The review boundary includes names, descriptions, formulas, examples,
tests, dependencies and the review itself. Nothing goes to an external
catalogue, search service or model without authorisation. Before approving
an export, review the entire dependency graph, rights and disclosure
risks. A useful public abstraction may need a fresh specification with
synthetic examples and a separate proof. Do not automatically promote a
private dependency because a public candidate refers to it.

The [validated catalogue](core.md#validated-data-and-checked-failures)
requires a decision and reason for each new definition and an assessment
of smaller pieces for each operation. It records private dependencies.
It checks completeness of that record. The author and reviewer remain
responsible for its substance.

1. **Reuse.** Start with the required contract. Check the local index for
   that contract and search for other candidates that could satisfy it.
   The caller must establish the candidate's preconditions. Every outcome
   it allows must meet the caller's requirements, including errors, changes,
   capabilities and where the code can run. If a verified match exists,
   import its exact revision.
2. **Compose.** If there is a gap, use existing parts to close it. Verify
   the composition against its own contract, register it and import it.
   The next caller can use that contract without opening the parts.
3. **Extend the library.** Write new code only for the remaining behaviour.
   Record the gap, verify the new component and register it before its
   first use. A genuinely different implementation of the same operation
   belongs under the existing contract. For instance, a GPU implementation
   can serve a deployment the host-only version can't.

Take a sorted list with several entries for the same key. The
[search example](language.md#4-the-language-at-a-glance) lets a caller
answer “is it there?” straight away. It can't promise the first match.
Suppose the library already has a lower bound operation. It returns the
first position whose key is at least the requested key, or the length
of the list. Call it, check the position is in bounds and then compare
the key there. That gives a first-match search even with duplicates.
Register the resulting first-match operation once. Both the server and
the UI can then import it. On `[2, 2, 5]`, a result of index 1 for key 2
satisfies the original search contract and fails the new one.

**Keep one current recommendation for each capability.** Compare the
whole proposed catalogue before admitting changes. A stronger search
can replace an older one when it accepts all the old inputs, meets all
the old obligations and improves at least one. Compare resource bounds,
targets, effects and other required properties wherever the contract
specifies them. A faster implementation of the same contract can become
the next revision of the same entry after review of the evidence.
Unmeasured performance stays unknown. Two incomparable operations can
both meet a third, less demanding request. Show that choice to the
designer. Manifest order, popularity and a solver timeout cannot settle it.

**Deprecation requires action.** When publishing a library, migrate affected
callers inside that library in the same update. Client applications can
keep using their pinned release. They do not hold up publication. When
adopting the new library they must replace deprecated calls before their
own code can pass verification. Run the same upgrade check locally, on changes
and when a new catalogue arrives, even if no application source changed.
AI maintainers should propose the verified migration at the first such
opportunity. In authorised CI this means opening a draft MR or PR.
Keep the approved specifications fixed. Show the old and new pins,
changed calls and any choices left open by the old contracts. A proof
of substitution can still allow a different answer on duplicates.
Flag blocked upgrades promptly for a designer. Never weaken a contract
or change deployed behaviour unannounced just to get a green build.

**Look inside submissions.** When a smaller operation has a useful
independent contract, look it up first. If missing, extract it, give it
its own specification and verification, and make the original caller use
it. Start with repeated computations and recognisable existing bodies.
Review the proposed boundary and its purpose. A repeated calculation in
one scope might only need a local binding. The current Core recognises a
[limited set of patterns](core.md#catalogue-admission-and-upgrades).

**What can the tools enforce?** Check new registrations against a pinned
snapshot of the configured library. Require a record of the search,
selected revisions and outstanding differences. Reject renamed copies
by normalised Core identity and reject a new standalone definition when
the same contract already has a usable implementation. Check any proposed
substitution by proof. Flag plausible matches that remain unresolved.
A search with no hits says only what that search found. The tools can't
guarantee that nobody anywhere has written equivalent code or that no
combination of existing components could do the job.

Local discovery and registration must work offline. Publishing private
modules or sending project context to an external service requires the
designer's authorisation.

## 10. Hard problems and honest risks

- **The explanation can drift from the spec.** A fluent summary could omit
  the condition that decides whether an order is retried. `daj explain` gives
  a mechanical reference to check against, and the review can be exercised by
  changing a formal condition and checking that the explanation changes with
  it. The designer is still the one who decides whether the spec says what
  they mean.
- **Non-experts can't judge every decision.** Some trade-offs (consistency
  vs availability, retry semantics) are hard to explain. Good defaults that
  fail safe, plus previews of the awkward cases, matter more than complete
  explanations.
- **UI scope is large.** Text input, IME, accessibility and layout are big
  areas. The platform should lean on host facilities for these and keep the
  verified part to application behaviour.
- **Service guarantees are assumptions.** An adapter's proofs rest on what
  the service documents. Reports list those assumptions so they're visible.
- **Policy complexity.** Real access rules (sharing, groups, delegation) get
  complicated quickly. Policy libraries need to keep common cases simple.

## 11. Open questions

1. **Host UI primitives.** Which display, input and accessibility
   capabilities should the host expose on Windows, Linux and the web, and at
   what level (drawing primitives vs native widgets)?
2. **Policy library design.** Which policy patterns (ownership, sharing,
   roles, delegation) belong in the standard platform library, and how are
   combined policies written?
3. **Spec presentation.** How should `daj explain` and the LLM's explanation
   be presented together so a non-expert can see where they agree?
4. **Preview fidelity.** How close to the real app must previews be for
   designer approval to be meaningful, especially for animation and timing?
5. **Migrations across many versions.** Chain migrations, or require a direct
   migration from every supported old version?
6. **Registry trust.** Who may publish to a shared registry, and how are
   contract-level conflicts between versions of a module surfaced?
