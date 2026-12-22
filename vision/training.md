# DAJ: training a local model

Status: draft vision, December 2026. The Stage 0 kit and a limited symbolic checker are available. Training remains future work.

This document describes how to teach DAJ to a local model: a LoRA adapter on
an open-weight model, trained on one consumer GPU from data that the DAJ
toolchain produces and checks. For the language itself see
[language.md](language.md); for who DAJ is for and the overall roadmap see the
[overview](vision.md).

The reference hardware is a single NVIDIA RTX 3090 with 24 GB of memory.
Everything here (data generation, training, evaluation and inference) runs
on that machine unless the user explicitly decides otherwise.

---

## 1. Why train at all

The reference card ([language.md 16.1](language.md#161-the-primer-then-training))
gets a model started, but it has limits:

- Every prompt pays for the card, up to 16k tokens, before any work starts.
- A base model's habits come from the languages it was trained on. It reaches
  for methods, exceptions, `null` and implicit conversions, and the
  compiler has to talk it out of each one.
- Small local models follow a long reference less reliably than frontier
  models do, and small local models are exactly what a private, free
  workflow needs.

An adapter moves the syntax, the core names, the idioms and the common
repairs out of the prompt and into the model. **The goal is a local model
on one consumer GPU that, with no card in its prompt, finishes more DAJ
tasks with a verified result than the same base model does with the card,
and uses fewer tokens doing it.**

Training doesn't replace the verifier. The floor
([vision.md section 3](vision.md#3-the-confidence-model)) holds whatever
model wrote the code. A better model just reaches a verified program in
fewer rounds.

## 2. What fits on a 24 GB card

LoRA trains a small set of extra weights alongside a frozen model. QLoRA
keeps the frozen model in 4-bit form, which is what makes mid-sized models
fit on one card. Rough figures, to be measured on the real setup:

|Base model size|Method|Fits on 24 GB?|Notes|
|-|-|-|-|
|7–8B|QLoRA, or 16-bit LoRA|Comfortably with QLoRA; 16-bit is tight|Fast iteration, longer training contexts (8k–16k tokens). The size for notation experiments.|
|14B|QLoRA|Yes, with gradient checkpointing|Contexts around 4k–8k. Probably the best balance of quality and speed for the main adapter.|
|32B|QLoRA|Only just, with short contexts and small batches|Slow. Worth trying once the data pipeline is proven.|
|70B and up|—|No|Out of scope for one card.|

**The base model** is an open-weight code model in the 7–14B range, chosen
by running the DAJ benchmark (language.md
[16.5](language.md#165-how-models-write-daj-is-measured-not-assumed)) with
the card on the candidates available at the time. Its licence must allow
fine-tuning and sharing the adapter.

**The tokeniser comes with the base model.** A LoRA can't cheaply add new
tokens: that means training the embedding and output layers as well, which
costs far more memory and data. So DAJ's names and notation have to be cheap
in the tokenisers of the base models people actually run, which is why the
naming rules in
[language.md 5.5](language.md#55-names-are-chosen-for-token-cost) measure
those tokenisers rather than assuming a DAJ-specific one.

## 3. Where the data comes from

The DAJ toolchain is the data engine. Every example either passes
verification or carries the compiler's own diagnosis of what's wrong with
it, so no example depends on someone's opinion of whether the code is right.

|Kind|What the model sees|What it learns to produce|
|-|-|-|
|Seed programs|Task description|The hand-written standard library, examples, reference-card samples and benchmark solutions.|
|Task to spec|A plain-English request|A standalone spec with contracts, examples and open questions.|
|Spec to implementation|An approved spec|An implementation that verifies against it.|
|Repairs|A broken program and its diagnostics|The fix.|
|Changes|A verified program and a change request|A patch that verifies against the updated spec.|
|Explanations|A spec|The plain-English summary a designer would review (the `daj explain` style).|
|Tool use|A task and the compiler's tool server|A sequence of queries, edits and verification calls that ends in a verified program.|

**Repair data is cheap and plentiful.** Take a verified program and break it
on purpose: an off-by-one bound, a missing `case` arm, a dropped error
variant, a deleted loop invariant, an unhandled `none`, a near-miss library
name (`length` for `len`). The compiler produces the real diagnostic, and
the original program is the answer. That gives as many repair examples as
there are programs and mutations. They train the skill the vibe-coding loop
leans on most: reading a DAJ diagnostic and fixing the cause.

**Generated programs are kept only if they verify** against a fixed target
contract. Some things are thrown out even when they verify, because they
would teach the model to game the checks:

- a contract weakened from the one the task set;
- a `check` added where the verifier was expected to prove the property;
- `valid true` on a type whose data clearly has constraints;
- a test changed to match wrong behaviour.

**Names lean on the lexicon.** Generation prompts and hand-written seed
programs prefer words from the naming lexicon
([language.md 5.5](language.md#55-names-are-chosen-for-token-cost)) when a
lexicon word says what a value is. A clear name is never swapped for a
vaguer one just because it's cheaper. The corpus also grows the lexicon's
word filter, which starts out counting words in Python code.

**Held-out tasks stay held out.** Benchmark tasks never enter training.
Deduplication works on the Core hash of each definition (language.md
[15.2](language.md#152-content-addressed-code)) plus a near-duplicate check,
so a renamed copy of a benchmark solution can't leak in.

**Every example records where it came from:** hand-written, generated (by
which model and version), or mutated (from which program, by which
mutation), plus the toolchain version that checked it.

## 4. The corpus is stored in Core form

The corpus is stored as Core DAJ with its contracts, examples and structured
diagnostics, not as surface text. It's rendered to `.daj` text when a
training set is built.

- **Notation changes don't throw data away.** Until the grammar freezes,
  names and notation will change. Re-rendering the corpus is cheap;
  regenerating and re-verifying it isn't.
- **Test the benefit of familiarity before training.** Start with the
  Rust-style candidate. Render the same Core programs in the original
  notation for comparison. Give the same base model a matching reference
  card for each run. Record first-attempt success and how often it reaches
  for Rust features that DAJ excludes.
- **Repeat with paired adapters.** Train one small adapter per notation
  on the same examples. Compare verified completions and total tokens per
  success on the same held-out tasks once the verifier is available.
  This separates what the model already knew from what it learned during
  training. See the [trial design](language.md#165-how-models-write-daj-is-measured-not-assumed).
- **Diagnostics are rendered the same way** from their structured form, so
  a reworded error message doesn't make old repair examples stale.

## 5. The training loop

1. **Supervised fine-tuning** on the seed programs and the verified
   generated data. This teaches syntax, names, idioms and the common
   repairs.
2. **Expert iteration.** The adapter attempts tasks from the training pool.
   Attempts that verify against the fixed contract are added to the data,
   and the adapter is retrained. Each round the model learns from its own
   best work, with the verifier deciding what counts as best.
3. **Reinforcement learning, later.** The verifier is a reward that's hard to
   fool, because the contract is fixed and weakening it scores nothing. The
   reward is verified completion, minus a cost for tokens and repair rounds.
   Runtime `check`s and possible traps count against it, as they do in the
   benchmark. On one 3090 this is realistic only for the smaller models and
   shorter tasks, so it waits until expert iteration stops improving.

Some general instruction data is mixed into every round, so the model can
still talk to a designer in plain English and explain what it built.

## 6. Tools

|Job|Tools|Notes|
|-|-|-|
|Training|Unsloth, or Hugging Face PEFT with TRL|Unsloth is the faster QLoRA route on a single GPU; PEFT and TRL are the general-purpose route.|
|Serving|llama.cpp or Ollama, with the adapter in GGUF form; vLLM on Linux|llama.cpp also supports GBNF grammars, so generation can be held to valid DAJ syntax using the grammar the language publishes (language.md [5.1](language.md#51-principles), principle 7).|
|Data and evaluation|The DAJ toolchain: query server, verifier, benchmark harness|Talks to the local model server over its local API.|

The training tools are best supported on Linux. The platform setup differs:

|Platform|Training|Serving|
|-|-|-|
|**Linux**|Native, with the NVIDIA driver and CUDA.|Native.|
|**Windows**|Inside WSL2 with an Ubuntu distribution, using the Windows NVIDIA driver's WSL support. Native Windows training is possible with some of these tools but the 4-bit libraries are less reliable there.|Native Windows builds of llama.cpp and Ollama work directly, so the trained adapter can be used without WSL.|

On Windows, installing WSL2 needs an administrator terminal, so it's a step
the user runs themselves; the DAJ tools never ask for elevation. Once WSL2
and a distribution are installed, everything else runs as a normal user.

## 7. Evaluation

Start with the [Stage 0 kit](../tools/stage0/README.md) before training.
Run the same base model with each card, a fresh conversation per attempt
and fixed budgets. Record the model revision, quantisation, context,
hardware, decoding settings and kit fingerprint. Keep the answer model
separate from the examiner. Use [independent examination](vision.md#5-roadmap)
for every change to the material. Calibrate with the same model, notation
and settings that will grade the trial. Compare provisional
first answers, disagreements and cost including failures. A repair task
here is a single answer to a supplied faulty program. It doesn't measure
an interactive repair session.

The 40 public development tasks, practice submissions and answer keys
stay out of training. Use separate unseen tasks for adapter evaluation.
Never turn a Stage 0 reader's pass into a verified training label.
The same holds for passing concrete examples and the [fixed-length
proof experiment](../tools/core/README.md#optional-symbolic-checking).
Keep the program, contract, selected lengths, tool version and unresolved
obligations together. A proof for a handful of lengths leaves the
general contract open. Store the [all-length implementation verdict](core.md#verifying-a-body)
separately, together with the exact approved declaration and solver version.
An open loop obligation is no evidence of a failing execution until a
concrete input reproduces a failure.

Every adapter is scored on the held-out tasks against the same baselines:

|Setup|What it shows|
|-|-|
|Base model with the card|The starting point: what the card alone achieves.|
|Adapter, no card|Whether the adapter has replaced the card.|
|Adapter with the card|Whether they combine, or the card is now dead weight.|
|Previous adapter|Whether this round actually improved anything.|

The measures follow the benchmark in
[language.md 16.5](language.md#165-how-models-write-daj-is-measured-not-assumed):
verified completions out of attempts, tokens, tool calls and repair rounds,
first-attempt type-check rate, and how often the model tried to weaken a
contract (which never counts as success). Each result records the base
model and version, quantisation, adapter hash, corpus version, toolchain
version and hardware.

A small general-ability check runs alongside, to catch an adapter that
learned DAJ by forgetting how to hold a conversation.

The sorting demonstration in the [overview](vision.md#5-roadmap) is rerun
with each adapter. A local model that couldn't finish those repair trials
with the card should be able to finish them with the adapter.

## 8. Keeping it local and private

- **Local by default.** Data generation, training, evaluation and inference
  all run on the local machine. Using a remote model to generate training
  data, or a remote service to train, happens only if the user explicitly
  authorises it, and the provenance record says so. Hosted examination
  also needs permission to send the task, card, rubric and answer, even
  if the answer came from a local model. Never send the key or credentials
  as part of a prompt.
- **User projects stay out.** A user's own DAJ programs never enter the
  corpus unless that user opts in.
- **Licences are tracked.** The base model's licence decides whether an
  adapter can be shared. The corpus records the source and licence of every
  hand-written program.

## 9. When it happens

Training runs alongside the language roadmap ([overview](vision.md#5-roadmap)),
starting once there's something to check data with:

|After|Training work|
|-|-|
|Phase 0: core spec and syntax study|No training yet. Run paired source trials with the two Stage 0 cards. Reserve claims about verified completion for phase 2.|
|Phase 1: front end and interpreter|Data that type-checks and passes its examples. A first small adapter for syntax and names, plus notation experiments with paired adapters on re-rendered data.|
|Phase 2: verifier|Verified data and verifier-driven repair pairs. The main adapter. The sorting repair trials rerun with it.|
|Phase 3 onwards|Programs that run under the host, platform libraries, tool-use transcripts. Expert iteration, then reinforcement learning.|

Anything trained before the grammar freezes is disposable: the corpus is
kept and re-rendered, the adapters aren't.

## 10. Risks

- **A verifier bug becomes a training signal.** If the verifier wrongly
  accepts something, training rewards it and the model learns it. Hardening
  the trusted base (language.md
  [14](language.md#14-trusted-computing-base)) matters more once data
  depends on it, and generated programs also have to pass their examples and
  tests as an independent check.
- **Gaming the checks.** A model rewarded only for "verified" can learn to
  write weak specs or runtime checks everywhere. Fixed target contracts, the
  filters in section 3 and the benchmark's separate count of `check`s keep
  that visible.
- **A narrow task mix.** Generated tasks drift towards what the generator
  finds easy. Task variety is tracked, and the held-out set is written
  separately from the training pool.
- **The ceiling of a small model.** A 7–14B adapter won't match frontier
  models on hard proofs. It doesn't need to: the target is the everyday
  application code DAJ is for, with the verifier as the backstop.
- **Time on one card.** Training runs take hours to days on a 3090. Small
  adapters answer notation questions; the expensive runs wait for a stable
  grammar.

## 11. Open questions

1. **Which base model?** Does a code-specialised model beat a general
   instruct model once both are trained, given that DAJ users mostly talk
   to it in plain English?
2. **How much general data to mix in** to keep the model a good
   conversational partner without diluting DAJ?
3. **Repairs vs clean programs.** What mix of the two trains the best
   repair loop?
4. **Is reinforcement learning worth it on one card,** or does expert
   iteration get most of the benefit?
5. **One adapter or several?** One for the language and core library, with
   separate adapters per platform library, or one for everything?
6. **Does the adapter make the card unnecessary,** or does a short card on
   top still help?
