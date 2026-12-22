# Plan: propositions and topics (steps 13 and 14)

Spec section 3.1, stages 3 and 4. They read the chunk stage's outputs and ask the LLM
for propositions and then for topics, entities and relationships. The validate, embed
and load stages (steps 15 and 16) read the topics output. Scope is GATS business cases.

This replaces [`graph-extraction-stage.md`](graph-extraction-stage.md), which was
written against the first build. Its decisions on job sizing, the under-100 guard and
always passing `llm=` are kept below. ADR 0001 (drive the toolkit's lower-level pieces
directly) still stands.

## What the toolkit gives us (graphrag-lexical-graph 3.19.1)

`BatchLLMPropositionExtractorSync` and `BatchTopicExtractorSync` do everything in one
blocking call: write the records, upload, create the job, poll every 60 seconds,
download, attach. Checked in the installed code:

- The job ARN is never returned or stored, and there is no way to resume. A job can
  take more than a day, so we cannot use the call as it is.
- Batches run one after another, so `max_num_concurrent_batches` does nothing.
- Below 100 records they ignore the `llm` we pass and use the toolkit's default model
  (a `us.` one, invalid in eu-west-2).
- A job that ends `PartiallyCompleted` raises an error, so the finished records are lost.
- Nothing pads to 100 records.

So we write the batch handling ourselves and reuse only the toolkit's public pieces:

| Need | Use |
|---|---|
| A record's `modelInput` | `get_request_body(llm, messages, inference_parameters)` (`indexing/utils/batch_inference_utils.py`) |
| Fetch a finished job's output | `download_output_files`, `get_parse_output_text_fn` |
| Attach propositions | `Propositions(propositions=[...]).model_dump()`, key `PROPOSITIONS_KEY` (`aws::graph::propositions`) |
| Attach topics | `parse_extracted_topics(text)[0].model_dump()`, key `TOPICS_KEY` (`aws::graph::topics`) |
| On-demand (local runs) | `LLMPropositionExtractor(llm=...)`, `TopicExtractor(llm=...)` |

The record ID is the chunk's node ID. `get_request_body` reads `temperature` directly,
so a model that has no temperature parameter fails with a `KeyError`: the approved model
(`eu.anthropic.claude-sonnet-4-6`) is fine, and a test pins this.

## Decisions

1. **Always pass `llm=`**, built from `ExtractionConfig` by `dia.extraction.llm.build_llm`. Never set `EXTRACTION_MODEL` as a fallback: a loud failure is
   better than the wrong model.
2. **A remote run submits and exits. A later run collects.** Batch jobs can take more
   than a day, so no task waits on one. The ledger remembers the jobs.
3. **Job sizing is decided after the record count is known.** One job per stage run is
   normal at our volumes. A job under 100 records is padded to 100 with filler records
   whose results are thrown away; the summary shows how many were padding.
4. **Topics reads propositions.** The topic extractor's `source_metadata_field` is
   `aws::graph::propositions`, so the topics stage reads the propositions output, not
   the chunks.
5. **Outputs go to the existing `graph-raw` bucket**, one JSON per document, under
   `propositions/{source}/{key}.json` and `topics/{source}/{key}.json`. Locally:
   `./output/propositions/...` and `./output/topics/...`. No new buckets.
6. **Prompts.** Topics uses `TOPIC_EXTRACTION_PROMPT` from `graph_extraction_prompts.py`
   and `DocumentType.entity_classifications` for `{preferred_entity_classifications}`.
   Propositions uses the toolkit's own prompt until a real run says otherwise.
7. **The model is a choice, and Sonnet 4.6 is the default.** `--model` picks one of the approved
   models (`ApprovedModel`: Sonnet 4.6, Sonnet 4.5 and Opus 5). See "Models" below.
8. **Logging stays plain** (`logging` and a printed summary) until step 11, which wires
   all four stages ([`observability.md`](observability.md)). Each new stage decides a
   document's outcome in one place, so that wiring is small.

## Output format

Each stage's file is the previous stage's file with one more key on every chunk:

```
key, version, source_name, fingerprint, code_version, <stage>_at,
chunks: [TextNode.to_dict(), ...]     # metadata has aws::graph::propositions
                                      # (and, after topics, aws::graph::topics)
```

`fingerprint` hashes the model, prompt and settings (an `ExtractionConfig.fingerprint`,
which does not exist yet), like the chunk stage's. It is stored, not compared: stale
settings are Milestone D. The topics output is what validate and load read. Each chunk
keeps its ID and its `SOURCE` relationship, which the build step needs, and
`metadata['aws::graph::topics']` is a `TopicCollection` (topics with entities, statements
and facts).

## Pending documents

The previous stage's `done` records with an output location, minus this stage's `done`,
`failed` and (for batch) `submitted` records. This is the chunk stage's pattern. Newest
first, `--limit` counts attempts. A document whose upstream output has a different
`version` is skipped and counted, as in the chunk stage.

## The command

```
dia pipeline propositions [--limit N] [--departments "A,B"] [--estimate] [--input s3|local]
                          [--ignore-ledger] [--retry-failed] [--remote] [--yes] [--no-wait]
dia pipeline topics       (the same)
dia pipeline batch jobs [--stage S] [--source S]      # read-only: the ledger's submitted jobs
```

- **Local** runs call the model on demand (batch jobs need S3), need `--limit`, and write
  only to `./output/`, like the chunk stage.
- `--estimate` is local only: documents, chunks, rough tokens, cost in pounds (batch
  prices are about half on-demand: say which is shown) and padding, with no model call.
- **`--remote`** runs a task. It collects first, then submits (below). A run does not
  wait for a job, so it is minutes, not hours.
- Confirmation rules, `--yes`, `--no-wait` and the usage errors follow the text and chunk
  commands.

## A remote run

One command does both halves, in this order. Run it again until it reports nothing
submitted and nothing pending.

**1. Collect.** For every `submitted` record, call `GetModelInvocationJob`:

| Job status | What happens |
|---|---|
| Completed | download the output; for each document whose records all succeeded, write its output, **then** record `done` |
| PartiallyCompleted | as Completed for the documents that fully succeeded; the rest go back to pending. A document that fails a second time is recorded `failed` |
| Failed, Expired, Stopped | clear the job's `submitted` records so the documents are pending again; the job's message goes in the run summary |
| Still running | report it and leave it alone |

A result whose document has changed since submission (a different `version`) is thrown
away; the document is pending again.

**2. Submit.** Take the pending documents (not `submitted`). Build one record per chunk,
size the job and pad it, write the JSONL and a manifest (job ARN, document versions,
record IDs) to the batch bucket, and call `CreateModelInvocationJob` with
`timeoutDurationInHours` set on purpose (the default is 24; the maximum is checked in
13c). Only after the job is accepted, write the `submitted` records, each holding the job
ARN and the manifest key. Then exit.

If a run stops between the job being accepted and the records being written, those
documents are submitted again next time and the first job is paid for twice. That is
accepted and logged.

## The batch module

`dia.extraction.batch` (built, 13b). `BedrockBatch(bedrock, s3, config, settings)` has three calls and no
wait loop:

```python
sub = batch.submit(records)      # pad to 100, upload input and manifest, create the job -> Submission
batch.status(sub.job)            # JobState.RUNNING, FINISHED or FAILED, plus Bedrock's message
batch.collect(sub.job)           # {record_id: text | None}, real records only
```

- A `BatchRecord` is an ID and the whole prompt. The request is built here, in the Anthropic Messages format,
  and not by the toolkit: its helper reads `temperature` directly and raises `KeyError` for Opus 5. A model that
  ignores temperature gets none, and a model that thinks by default (Opus 5) gets `thinking: disabled`.
- `None` means the record failed, was missing from the output, or was cut off at the token limit (a cut-off
  answer would parse into a shorter, wrong one). The stage treats `None` as "back to pending".
- Each job has its own folder in the batch bucket: `input/records.jsonl`, `output/` and `manifest.json`, which
  lists the real record IDs and is written before the job is created.
- `PartiallyCompleted` is `FINISHED`: its failed records collect as `None`. `Failed`, `Stopped` and `Expired`
  are `FAILED`. A status Bedrock adds later is an error, not a guess.

Tests use a fake Bedrock client and moto S3. The stage code (`propositions_stage`, `topics_stage`) owns the
documents and the ledger and calls only these three functions.

## Models

Checked against AWS's docs and published price list on 21 December 2026. Prices are for the `eu.` profile that
serves eu-west-2, in US dollars per million tokens, and drift: they are in `dia.extraction.pricing`.

| | Sonnet 4.6 | Opus 5 | Sonnet 5.5 |
|---|---|---|---|
| Batch jobs | yes | yes | **no**: the model card says Batch: No, and it is not on the batch models page |
| On-demand input / output | 3.30 / 16.50 | 5.50 / 27.50 | 2.20 / 11.00 |
| Batch input / output | 1.65 / 8.25 | 2.75 / 13.75 | no batch price |
| Temperature | taken | ignored | ignored |
| Thinking | off unless asked | **on by default** (we turn it off) | on by default, cannot be turned off |
| Approved here | yes (default) | yes | no |

- Batch is half the on-demand price. Opus 5 costs 5/3 of Sonnet 4.6, input and output, batch or not.
- Prompt caching is not used. AWS says it works only on on-demand calls and not with batch, and batch is half
  price on everything, including the output that dominates our cost.
- A batch job's timeout is 24 to 168 hours (default 24).
- Sonnet 5.5 is not approved: AWS says no batch, and the installed llama_index cannot build its model ID.

## The ledger## The ledger

A new `Status.SUBMITTED`, with `job_arn` and `manifest_key` on the record. `pending()`
skips submitted documents. The rule stays: record `done` only after the output is written.
`dia pipeline batch jobs` reads `submitted` records and shows each job's status, age,
record count and padding.

## The slices

Each slice is one PR, leaves its command runnable where it has one, and ends with a real run whose numbers
go in the handover. Status on 21 December 2026:

1. **13a, propositions, local. Built (#105).** `dia pipeline propositions --limit N [--estimate]
   [--departments] [--input s3|local] [--model]`, on-demand, writing to `./output/propositions/`. *Real run
   still to do:* 2 documents read by eye; counts and seconds each.
2. **14a, topics, local. Built (#106).** The same shape, reading propositions, with the real prompt and the
   source's entity classifications. *Real run still to do:* the output loads with
   `TopicCollection.model_validate`, and entities and relationships are read by eye.
3. **Opus 5 as an option. Built (#107).** `--model`, per-model prices, no temperature and no thinking for Opus.
4. **13b, `dia.extraction.batch` and the ledger's `submitted` status. Built (#108).** No command uses it yet.
5. **13c, infrastructure. Built (#108); deployed on merge, and not yet tried against real Bedrock.**
   - The task role can create, get and stop batch jobs on the approved models (the `eu.` profile and the
     foundation model in any region it routes to), and pass the batch role to Bedrock, only to Bedrock.
     It cannot list or tag jobs, and it has no `InvokeModel` on the extraction models: a record that fails
     goes back to pending and is asked again in a later job, so nothing calls a model on demand from a task.
   - The batch role's ARN is in the runtime config (`batch_role_arn`), so code does not build it.
   - `scripts/check_batch_access.py` runs one tiny real job through `BedrockBatch`. **Run it before the first `--remote` run**, as
     `--wait`, for Sonnet 4.6 and for Opus 5. It settles the points under "To check".
   - No new preflight check: the batch bucket is already checked, and a missing role fails the runtime config.
     Nothing read-only proves a permission to create a job.
6. **13d, `propositions --remote`. Built (PR 109).** `dia.pipeline.batch_stage`, `PropositionExtractor.render` and `parse`,
   `dia pipeline batch jobs`. See "What `--remote` needs". *Real run still to do.*
7. **14b, `topics --remote`. Built (PR 110).** A second `BatchStageSpec` (`dia.pipeline.topics_batch`) for the same
   runner, with `ChunkTopicExtractor.render`, `parse` and `count`. *Real run still to do.*

## What `--remote` needs

`dia pipeline propositions --remote` (13d, PR 109) and `dia pipeline topics --remote` (14b, PR 110) are built. Both
use `dia.pipeline.batch_stage` and differ only in their spec. The details below are for propositions, and the notes
after them say what differs for topics:

- **How it runs.** `--remote [--limit N] [--departments] [--model] [--retry-failed] [--yes] [--no-wait]` confirms (always in
  production, and in dev unless there is a `--limit`), then starts a task that runs the same command. Inside a task the
  command is `dia.pipeline.batch_stage.run_batch_stage`: collect, then submit, then exit. `--estimate`, `--input` and
  `--ignore-ledger` are local only.
- **Where things are.** The real ledger; the chunk stage's records and outputs; outputs in `graph-raw` at
  `propositions/{source}/{key}.json`; jobs in the batch bucket under `propositions/{source}/<job name>/`; the batch role
  from the runtime config; jobs time out after 168 hours (the most Bedrock allows).
- **Same question both ways.** `PropositionExtractor.render` and `PropositionExtractor.parse` are what a batch job sends and reads, and tests
  pin them to what the on-demand path sends and keeps, including an end to end test of the two stages.
- **A document whose chunk gets no answer is failed at once**, with the reason ("no answer for 1 of 2 chunks"), and is
  skipped until `--retry-failed` or the document changes. This is simpler than the earlier idea of one automatic retry,
  which needed the ledger to count attempts. A failed, stopped or expired job is different: its documents go back to
  pending and are submitted again in the same run.
- **`dia pipeline batch jobs [--source] [--stage]`** lists the jobs the ledger has documents submitted to: Bedrock's
  status, the documents, the requests and padding (from the manifest) and how long ago.
- **One job per run.** All the documents a run takes (the `--limit`) go into one job. Bedrock's quota on records per
  job is not checked; Bedrock refuses an oversize job, and the error stops the run. Use `--limit` to keep a job small.
- **Not built:** `--estimate` for a remote run (the local estimate prices on-demand calls; batch is half), and the
  single shared copy of the pending-and-read logic (see the handover).

What is still needed before a real run, in order:

1. Merge and deploy #105 to #109, so the image has the commands and the task role has the permissions.
2. Text and chunk run as tasks (handover 2.1a), so the chunks bucket has output. The legacy import gave dev's 5,888
   text records no output location.
3. A real batch job with `scripts/check_batch_access.py --wait`, for Sonnet 4.6 and Opus 5.
4. Then `dia pipeline propositions --remote --limit 10`, `dia pipeline batch jobs`, and the same command again later.
5. Topics, once propositions works: `dia pipeline topics --remote --limit 10`, with the same checks. Run propositions
   to the end first, because topics only takes documents the propositions stage has done.

**What differs for topics.** It reads the propositions stage's records and its output in `graph-raw`
(`propositions/{source}/`), and writes `topics/{source}/{key}.json`. `ChunkTopicExtractor.render` fills the prompt as the toolkit
does (`format_text` of the chunk's propositions, or its own text if it has none; the source's entity classifications,
one per line; no preferred topics), and `ChunkTopicExtractor.parse` is the toolkit's `parse_extracted_topics`. A document with no
topic in any answer is failed with "no topics". Jobs are in `topics/{source}/` in the batch bucket and are named
`dia-topics-{phase}-...`. The topics prompt is about 3,700 tokens and goes with every chunk, so the input is the larger
part of its cost, and the output-size guess (the answer is as long as the input) is untested.

## To check

Confirmed from AWS's docs (21 December 2026): a job's timeout is 24 to 168 hours; Sonnet 4.6 and Opus 5 support
batch and Sonnet 5.5 does not; batch costs half; prompt caching is on-demand only.

Still open, and settled by the first real job (`scripts/check_batch_access.py`):

- Batch jobs on the `eu.` profile in eu-west-2: whether Bedrock accepts the profile ID or wants the plain
  model ID for Sonnet 4.6. The task role's permissions cover both.
- A job's output layout: `collect` expects `*.jsonl.out` files under the job's `output/` folder.
- Records over a batch input limit (records per job and bytes per record): chunks are up to about 7,900
  tokens, so a record is large. Bedrock refuses an oversize job at submit.
- Whether `thinking: disabled` is accepted in an Opus 5 batch request.
- Whether the batch role needs its `bedrock:InvokeModel` on `*` narrowed. AWS's template for a cross-region
  profile lists the profile and the foundation model in each region; the role has `*` today (sid
  `BatchInference`, in `StorageStack`), which is wider than that.
- The proposition prompt's first line is a title and stays first in the list. Check that
  topics reads it as intended.
- The output-size guesses in both `--estimate`s (30% and 100% of the input) are unmeasured.
