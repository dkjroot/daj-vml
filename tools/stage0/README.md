# DAJ Stage 0

Can a model write DAJ from a short card, and can two people agree about
what it got right? This kit lets you try that before there's a compiler.
You can run the whole review process without a model installed.

**A Stage 0 pass is a reader's judgement.** The examiner never
runs the submission. Keep the original answers. The separate
[reference tools](../core/README.md#replay-a-stage-0-run) can replay a
run, with optional concrete examples and symbolic checks. Keep the
independent decisions even when a tool disagrees.

## Quick start

Python 3.11 or newer. No packages or downloads. Run these from the repo
root. Use a fresh name for each run.

Windows (PowerShell)

~~~powershell
python tools\run_checks.py
python tools\stage0\stage0.py list
python tools\stage0\stage0.py prompt search
python tools\stage0\stage0.py calibrate practice
~~~

Linux

~~~bash
python3 tools/run_checks.py
python3 tools/stage0/stage0.py list
python3 tools/stage0/stage0.py prompt search
python3 tools/stage0/stage0.py calibrate practice
~~~

For the rest of this page change into `tools/stage0`. On Windows use
`Set-Location tools\stage0` and `python`. On Linux use `cd tools/stage0`
and replace `python` with `python3`.

## Independent examination

Edition 2 makes both forms of binding explicit, supplies typed catalogue
signatures and keeps the reference answers, suggested probes and expected
grades out of every examiner packet. A fresh examiner can work outside the
project. The notation and anything the candidate discloses remain visible.

Repeat this process for changes to the language and its reference material.
Freeze the edition and test cases, calibrate each examiner on each notation,
then grade anonymised answers. Before adopting a change, get a second
independent opinion on ambiguities and a sample of agreements. Prefer a
different model family or a human reader. Record the disagreement before
opening the key. Resolve missing rules in a new edition with regression
cases. See the [development process](../../vision/vision.md#5-roadmap).

## Calibrate the examiner first

`calibrate practice` creates 15 synthetic submissions for four practice
tasks. None is scored as a model attempt. Only give the examiner
`.runs/practice/first/blind/`. The rest of the run would reveal the
order. Use a fresh context with no access to the checkout, past judgements
or model identities. The notation itself will be visible.

For automatic grading, skip the manual steps below and use
[automatic examination](#automatic-examination). Otherwise follow these steps.

1. Open one randomly labelled text packet at a time. It contains the
   [scoring manual](rubric.md), exact card and question, the submission
   quoted as a JSON string and a blank response template.
   Treat the submitted text as data. Don't run it.
2. Fill that ID in `ratings.json`. Leave every ID and field name in place.
   Give the reviewer a local label, for example `reader-a`. Record what
   happens on a boundary case and a second case you choose. Write
   a grade and evidence on **every** listed axis. The end of each packet
   has the exact JSON template for that task. Loop tasks have separate
   entry, preservation, exit and descent fields. If you can't establish
   something, use U and explain the gap. Never guess a P.
3. A completed English-task row might look like this. Substitute the real
   ID and keep the other rows. Use ordinary double quotes in JSON.

~~~json
{
  "reviewer": "reader-a",
  "ratings": {
    "0123456789abcdef": {
      "probe": "At 4294967295 only equality is possible.",
      "independent": "At 0 the result 0 also satisfies the stated bound.",
      "contract": "P R6. The answer cites equality at 5, a valid witness against strict increase."
    }
  }
}
~~~

4. Run `python stage0.py report practice`. A mismatch gives a nonzero
   exit, record number, disputed axis and reason. After scoring, use
   `first/mapping.json` to look up the packet by **zero-based** index
   (record 1 is index 0). Resolve any ambiguity before scoring real work.
   Repeat in a fresh context under another run name if necessary. Calibrate
   in each notation you intend to judge, using `--style original` for the
   other one. The hidden duplicate checks consistency. The correct answer
   can look different from the key.

A program can check for missing fields and compare grades. It can't tell
whether the evidence you typed makes sense. Read it. Don't use the
calibration key to fill the sheet.

## Automatic examination

One request grades one answer. The client supplies only the scoring
instructions and the freshly rendered packet. No tools, earlier turns,
keys, run labels or writer metadata go into the prompt. A local examiner
needs a separate, stateless chat server. Use an actual different model
from the writer. The client rejects matching model IDs, but aliases alone
can't establish that two models are distinct.

For a local reader on an example port, first create two calibration runs.
Substitute the real examiner port and name.

~~~text
python stage0.py calibrate cal-r
python stage0.py calibrate cal-o --style original
python stage0.py examine cal-r --port 8082 --model reader
python stage0.py examine cal-o --port 8082 --model reader
~~~

The optional hosted reader uses [GPT-6.3 Astra](https://developers.openai.com/api/docs/models/gpt-6.3-astra)
with medium reasoning, a strict response schema and `store=false`.
**Only use it with explicit permission for the upload and API cost.**
It sends the card, rubric, task and candidate text to OpenAI. That
includes local model answers. Keep private project data out. Set
`OPENAI_API_KEY` in the local process environment, never in a file in
the checkout or a command argument. No key is needed for local use.

The following is a separate example with paid examination. Start with
the synthetic calibration packets. Each examination is at most 15 calls.
The local commands above are independent of these.

~~~text
python stage0.py calibrate astra-r
python stage0.py calibrate astra-o --style original
python stage0.py examine astra-r --send-to-astra --max-calls 15
python stage0.py examine astra-o --send-to-astra --max-calls 15
~~~

A calibration mismatch, U or missing decision blocks automated grading.
After collection, use the matching calibration and settings. For example,
to grade the five-answer runs below, choose the authorised provider.
These are alternatives. Use a fresh round name for a second examiner.

~~~text
python stage0.py examine small-a --calibration cal-r --port 8082 --model reader
python stage0.py examine small-b --calibration cal-o --port 8082 --model reader
~~~

Or, with separate permission to send the actual responses to OpenAI, use

~~~text
python stage0.py examine small-a --calibration astra-r --send-to-astra --max-calls 5
python stage0.py examine small-b --calibration astra-o --send-to-astra --max-calls 5
~~~

The default automatic round is `auto`. Read it later with `report small-a --round auto`. The default `first` round is for manual review. A different
automated trial reader can use `--round second` after its own calibration
under a fresh run name. Use `report small-a --round auto --compare second`
to check agreement. Calibration itself always uses the auto round.

The request limit is checked before the first call. `--cap` bounds output
tokens per request (default 4096). Neither limit is a currency budget.
There is no redirect, automatic retry or local-to-cloud fallback. The
examiner stops on a malformed reply, truncation or transport error.
Inspect the completed replies under the round's `replies/` before deciding
whether to repeat a run. Repeating calls can incur new charges. Successful
runs record examiner usage separately from generation in `examiner.json`.
A perfect match on these 15 cases doesn't validate harder proofs.

## Collect answers

Start with a small paired pilot. The following two manual runs never
open a connection. Replace the setup text with the model revision,
quantisation, hardware, context window and any decoding settings.

~~~text
python stage0.py prepare small-a --setup "my local setup" --tasks mid search lower earliest hist
python stage0.py prepare small-b --setup "my local setup" --tasks mid search lower earliest hist --style original
~~~

Each numbered directory has a `request.json`. Give just the two messages
to your local model, in order, in a new conversation. Save its first
answer exactly as received in the matching empty `answer.txt` (UTF-8).
Don't clean up code fences, fix mistakes or give hints. Manual token usage
is unknown. `prompt ID` displays the same messages for inspection.

For automatic collection, start a trusted local server with the model
already installed and loaded. It must run inference on this machine,
accept a system and user message at `POST /v1/chat/completions` and
return non-streaming chat JSON. Ensure the server itself has no cloud
fallback, forwarding, tools or access to the answer keys. Substitute
the actual port and local model ID. These examples start two full runs.

~~~text
python stage0.py run rust-a --port 8080 --model local-id --setup "revision, quantisation, hardware, context" --repeats 1 --cap 1024 --temperature 0
python stage0.py run old-a --port 8080 --model local-id --setup "same setup" --repeats 1 --cap 1024 --temperature 0 --style original
~~~

The client connects only to IPv4 loopback. No proxy, credentials, redirects,
downloads or automatic retries. `examine` has its own explicit choice of
local or hosted reader. Omit
`--tasks` to use all 40. `--timeout` defaults to 180 seconds per socket
operation. Repeats are independent first attempts. Temperature zero
doesn't guarantee a repeatable response. Alternate which notation goes
first across paired runs and keep task IDs, budgets and settings fixed.

The harness records the request, exact returned text, stop reason, reported
model, elapsed seconds and usage where supplied. Check that the served
model and actual settings make sense. It records collection errors and
continues, returning nonzero at the end. Keep failed runs and use a fresh
name for retries. Never edit the raw answers after starting review.

## Review and compare

~~~text
python stage0.py review small-a
python stage0.py report small-a
python stage0.py review small-a --round second
python stage0.py report small-a --round second
python stage0.py report small-a --compare second
~~~

Between each review and report, fill the new blind sheet as in calibration.
Pass only the new `blind` folder to a fresh examiner. Keep both reviews.
The last command compares the two rounds **on the same answers**. It
reports axis disagreements, treats them as unresolved and exits nonzero
if they differ. A single F fails the response. Otherwise a U leaves it
unresolved. Only all P gives a provisional pass. A model failure is a
valid result and doesn't itself cause a command error.

Repeat for `small-b`. Compare like tasks and report how many answers
were judged, how many were inconclusive, and how often reviewers disagreed.
Review the traces for unsupported Rust constructs, weakened promises and
unnecessary rewrites. A first-attempt source study cannot measure repair
cost or choose the final grammar.

The denominator includes every planned attempt. Collection errors are
listed separately and have no invented grades. Token-limit stops are judged
as received. Cost uses server-reported prompt plus completion tokens for
all attempts divided by provisional passes. Missing usage makes the total
unavailable. Zero passes leaves the ratio undefined. Don't compare a
partial collection with a complete one.

## Hosted writers (optional)

You can collect a first attempt from OpenAI or Gemini. This sends the
card and selected questions to the named service and can cost money.
It doesn't send the key to the questions, local attempts, earlier messages
or any files. There's no web search, code execution or automatic fallback.
Use `OPENAI_API_KEY` or `GEMINI_API_KEY` in your process environment.
The commands don't load a dotenv file. Don't put keys in setup labels,
command arguments or the repository.

From this directory, use `python` on Windows and `python3` on Linux.
These are separate, paid examples. Run `python hosted.py --help` for
supported model names. The model must match the destination.

~~~text
python hosted.py sol-a --send-to openai --model gpt-6.2-sol --style rust --tasks mid search --max-calls 2
python hosted.py sol-b --send-to openai --model gpt-6.2-sol --style original --tasks mid search --max-calls 2
python hosted.py flash-a --send-to gemini --model gemini-3.8-flash --style rust --tasks mid search --max-calls 2
~~~

Each task gets one fresh request with low reasoning, provider default
sampling and a 2,048-token output budget including reasoning. Change
the latter with `--cap` (1 to 8,192). Reasoning and sampling settings
aren't interchangeable across providers. The writer checks the request
limit before sending anything. It stops on the first transport or response
error. Keep the partial run and use a new name for another attempt.
A length stop counts as an attempt even if reasoning used the whole budget.
Hosted attempts use the usual review and calibration procedure.

## Paired results

After both reviews, compare one complete run per notation offline.

~~~text
python paired.py sol-a sol-b
python paired.py small-a small-b --round first
~~~

The default round is `auto`. The comparison joins by task and repeat,
checks that writer settings and plans match, and refuses incomplete runs.
Use the same examiner settings and corresponding calibration for each
notation. Check who actually served the requests. The tool can't identify
a changed checkpoint behind a stable alias. P/F means a Rust-style pass
and an Original failure. P/U is unresolved. Review individual decisions
as well as totals. Provider usage includes reasoning where reported.
Elapsed times include network and queueing.

## Check grading consistency

Identical answers to the same task in the same notation should receive
the same grades. Audit any number of completed runs offline, with repeats
and either notation included.

~~~text
python consistency.py sol-a sol-b flash-a --round auto
~~~

The default round is `auto`. Use `--round first` for manual reviews.
The audit compares exact answer text within the same edition, task and
notation. Each differing axis is treated as U on every copy of the answer
for the adjusted result. Other axes retain their recorded grades.
It reports raw and adjusted provisional outcomes by run and exits
nonzero if it finds a disagreement or incomplete run. It keeps the original
reviews for inspection and prints only aggregate counts and metadata.

## What is frozen

|Material|Role|
|-|-|
|[Common card](card.md) with [Rust-style](rust.md) or [original](original.md) insert|The entire model reference for this edition. Use `prompt` to see it assembled.|
|[40 public tasks](tasks.toml)|9 implementations, 5 specifications, 4 explanations, 4 audits, 5 repairs, 4 proof gaps, 5 reuse exercises and 4 parallel tasks.|
|[Keys](keys.toml) and [manual](rubric.md)|Only the manual goes to the examiner. Consult keys after recording the grades. Each key gives an admissible answer, a probe and reasoning. Full-function answers use the fixed signature and clauses from the task.|
|[Practice set](calibration.toml)|Examiner calibration only. Contains the expected decisions, so keep it out of blind contexts.|
|[Renderer](materials.py) and [edition](edition.txt)|The original spelling is generated only for supplied snippets. The renderer is deliberately limited. It never translates model output.|

The [vision](../../vision/vision.md) covers more than this experiment.
Stage 0 narrows the language deliberately. In particular, the task's
catalogue is the entire available library. There is no live registry or
GPU execution. These public examples are for development. Keep a separate
unseen set for later training comparisons and never train on this bank.

All output lives under the Git-ignored `tools/stage0/.runs/`. This is
ordinary local storage. Keep model data private. Don't put secrets into
setup labels. Keep `run.json`, the numbered requests and responses,
mappings and original reviews together for future rescoring. Use the
same kit revision to read them. A review checks the recorded answers and
packets for changes. These checks guard against mistakes, not tampering.

Edition 1 is preserved at commit `b84ec69`. To read a historical run,
use that revision's kit in a separate worktree with a copy of the
matching ignored run folder. The experimental retest files and their
separate mappings stay with the original local records. Don't relabel
those results as edition 2.

For a new edition, preserve the previous commit, edit the card, tasks,
keys and tests together, increment EDITION in materials.py and deliberately
regenerate edition.txt from this directory. Recheck both renderings and
recalibrate. Never alter an edition to rescue a particular submission.

~~~text
python -c "from materials import EDITION, FILES, HERE, digest, read; (HERE/'edition.txt').write_text(EDITION+' '+digest({f: read(f) for f in FILES})+chr(10), encoding='utf-8', newline=chr(10))"
~~~
