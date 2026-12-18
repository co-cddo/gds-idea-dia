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

1. **Always pass `llm=`**, built from `ExtractionConfig` (`to_llm()`, re-added here with
   the code that uses it). Never set `EXTRACTION_MODEL` as a fallback: a loud failure is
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
7. **Logging stays plain** (`logging` and a printed summary) until step 11, which wires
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

`dia.batch`, a small interface with no wait loop:

```python
ref = submit(records, spec)     # pad, upload, create the job -> JobRef (ARN, manifest key)
status(ref)                     # Completed, Running, ...
results = collect(ref)          # {record_id: text | None}, None for a failed record
```

Tests use a fake Bedrock client, as the chunk stage's tests use a fake embedder. The
stage code (`propositions_stage`, `topics_stage`) owns the documents and the ledger and
calls only these three functions.

## The ledger

A new `Status.SUBMITTED`, with `job_arn` and `manifest_key` on the record. `pending()`
skips submitted documents. The rule stays: record `done` only after the output is written.
`dia pipeline batch jobs` reads `submitted` records and shows each job's status, age,
record count and padding.

## The slices

Each slice is one PR, leaves its command runnable, and ends with a real run whose numbers
go in the handover.

1. **13a, propositions, local.** `dia pipeline propositions --limit N`, on-demand
   `LLMPropositionExtractor(llm=...)`, `ExtractionConfig.to_llm()` and `fingerprint`, the
   chunk reader, the output model, `run_propositions_stage`, `--estimate`,
   `--departments`. *Check:* 2 documents read by eye; counts and seconds each.
2. **14a, topics, local.** The same shape, reading propositions, with the real prompt and
   classifications. After this the trial runs text, chunk, propositions and topics on a
   laptop. *Check:* the `topics` output loads with `TopicCollection.model_validate`, and
   entities and relationships are read by eye.
3. **13b, `dia.batch`.** The module and its fake-Bedrock tests, plus the ledger's
   `SUBMITTED` status. No command uses it yet.
4. **13c, infrastructure.** The task role: `bedrock:CreateModelInvocationJob`,
   `GetModelInvocationJob`, `ListModelInvocationJobs` and `StopModelInvocationJob`;
   `iam:PassRole` on `dia-batch-inference-{phase}`; `InvokeModel` for the extraction model
   and its inference profile (the on-demand retry of a failed record needs it).
   `grant_bedrock_invoke` has a fixed statement ID, so it takes one. Preflight checks the
   role and the bucket. *Check:* a job on Sonnet 4.6 through the `eu.` profile runs in
   eu-west-2, and the job timeout maximum.
5. **13d, `propositions --remote`**: collect and submit as above, and
   `dia pipeline batch jobs`. *Check:* `--remote --limit 10` in dev, run again until done,
   compare with 13a's output; record job time, cost and padding.
6. **14b, `topics --remote`**, reusing `dia.batch`.

## To check

- Batch jobs for the `eu.` Sonnet 4.6 profile in eu-west-2: availability, quotas, the
  timeout maximum, and whether the job needs the profile ID or a foundation model ARN.
- Records over a batch input limit (records per job and bytes per record): chunks are up
  to about 7,900 tokens, so a record is large.
- What a failed record looks like in the output file, and whether the toolkit's on-demand
  retry (`process_batch_output_sync`) is worth reusing or the retry is ours.
- The proposition prompt's first line is a title and stays first in the list. Check that
  topics reads it as intended.
