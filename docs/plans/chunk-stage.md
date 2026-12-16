# Plan: the chunk stage (step 12)

Spec section 3.1, stage 2. It reads the text stage's outputs and splits each document
into chunks, which the propositions and topics stages (steps 13 and 14) read next.
Scope is GATS business cases. The draft in #53 (the `graph-chunking` branch) was
reference only: its ideas are kept, its code is rewritten small. Its ADR and its
extraction plan are in `docs/adr/` and `docs/plans/graph-extraction-stage.md`.

## Decisions

1. **Semantic splitting.** A plain sentence split first (7,900 tokens, a ceiling that
   keeps a piece under Titan's 8,192-token limit), then the semantic splitter chooses
   the boundaries (`semantic_buffer_size=3`, 97th percentile). Chunks are large on
   purpose, so each one keeps its context.
2. **Remote runs always use a Bedrock batch job**, padded to 100 records. The padding
   count is shown in the run summary. There is no on-demand fallback remotely.
3. **Local runs use on-demand embeddings only**, need `--limit`, and never submit a
   batch job. They write only to `./output/`.
4. **A remote run waits for its job**, for up to 6 hours, then exits and leaves the job
   for the next run to collect (#67 is the general fix).
5. **Batch job state is split.** The ledger holds one `submitted` record per document
   with the job's ARN. S3 holds one `manifest.json` per job, next to the job's input.
   Bedrock is asked for the job's status, and nothing else is stored.
6. **Output goes to a new `chunks` bucket**, one JSON per document at
   `{source}/{key}.json`. Locally it is `./output/chunks/{source}/{key}.json`.
7. **Chunk IDs come from the toolkit's `IdGenerator`** (`aws::...` content hashes), so
   the same text gets the same IDs on every run and load (step 16) needs no ID
   migration. The chunk metadata leaves out `extracted_at` and `code_version`, so
   extracting unchanged text again does not change the IDs.

## How the splitting works

llama_index's `SemanticSplitterNodeParser` does one document in one call: sentences,
then windows, then an embedding call per window, then distances, then cuts. We cut that
in two at the network step, so one job can hold the windows of many documents:

- `build_windows(text)`: everything before the embedding. A window is a sentence plus
  `buffer_size` neighbours on each side. Local, no network.
- `replay(doc, vectors)`: everything after. It takes the distance between neighbouring
  windows (`1 - cosine similarity`), cuts where it is above the 97th percentile, and
  joins the sentences between cuts into chunks. Local, no network.

Example, `buffer_size=1`, six sentences `S0..S5`: the windows are `S0S1`, `S0S1S2`,
`S1S2S3`, `S2S3S4`, `S3S4S5`, `S4S5`. If the distances between neighbours are
`[0.05, 0.08, 0.30, 0.07, 0.06]`, the 97th percentile is about 0.27, only `0.30` is
above it, so the cut is after `S2`: chunk 0 is `S0S1S2`, chunk 1 is `S3S4S5`.

The two halves use llama_index's private methods (`_build_sentence_groups`,
`_calculate_distances_between_sentence_groups`, `_build_node_chunks`). A parity test
runs both halves with fake vectors and checks the chunks equal the standard splitter's,
so a llama_index upgrade that changes them fails a test.

## A remote run

1. Work out what is pending: the text stage's `done` records, minus this stage's `done`
   and `failed` records.
2. For pending documents that already have a `submitted` record, ask Bedrock about the
   job: collect it if completed, wait if running, submit again if it failed or expired.
3. Build the windows of the rest. Embed identical windows once.
4. Pad to 100 records if needed.
5. Write `input.jsonl` and `manifest.json` to the batch bucket and create the job.
6. Record `submitted` for each document, with the job's ARN, **before** waiting.
7. Poll the job. Collect the output, and match results to windows by record ID (the
   output order is not guaranteed).
8. For each document: `replay`, write the output, then record `done`. A document with a
   failed window is recorded `failed` with the reason; the others carry on.

If the task stops at step 7 the job keeps running, and the next run finds the `submitted`
records and collects it. `submitted` is a pointer to a job, not a claim that the output
exists, so it does not break the rule that a record is written only after its output.

## Batch job state

Ledger, one record per document, in the stage's existing key shape:

```
partition: gats_business_cases#chunk
sort:      files/<name>.pdf#<LastModified>
status:    submitted
batch_job: <job ARN>
```

When the document is chunked the same key becomes `done` with its `output_location`.

S3, next to the job's input in the batch bucket
(`chunking/{source}/{job id}/`): `input.jsonl` for Bedrock, and `manifest.json` for us,
which maps each record ID to its documents and window numbers (a deduplicated window
maps to several; padding records map to nothing and are ignored). Record IDs are plain
numbers, because real document keys contain spaces and `#`.

The mapping is too big for a DynamoDB item (400 KB), and `pending` needs to know from
one ledger query that a document is already in flight, so each half goes where it fits.
The batch bucket deletes objects after 90 days: a record still `submitted` after that
counts as lost and is submitted again.

## Output format

```
key, version, source_name, settings (fingerprint of the chunking settings),
code_version, chunked_at, chunks: [TextNode.to_dict(), ...]
```

`TextNode.to_dict()` is what the toolkit's batch extractors read. Each source carries
`add_versioning_info(id_fields=["key"])`, ready for load. Empty chunks are dropped. The
settings fingerprint is stored in the file, not the path: stale settings are Milestone D.

## The command

```
dia pipeline chunk [--limit N] [--departments "A,B"] [--input s3|local] [--estimate]
                   [--ignore-ledger] [--retry-failed] [--remote] [--yes] [--no-wait]
```

The options arrive slice by slice (below). `--remote`, the confirmations and the usage
errors follow `dia pipeline text`.

## The slices

Each slice is one PR, leaves `dia pipeline chunk` runnable, and removes the old code it
replaces. Each ends with a real run, whose numbers go in the handover.

1. **A local chunk run, end to end.** `dia pipeline chunk --limit N [--input]
   [--ignore-ledger] [--retry-failed]`, local only, with on-demand embeddings. `build_windows`
   and `replay`, the toolkit IDs, the output model, `run_chunk_stage`, and the ledger
   with `done` and `failed`. Removes `graph_extraction_adapter.py` and
   `graph_extraction_source.py` if nothing else needs them; closes #53.
   *Check:* chunks of 2 trial documents read by eye; counts, sizes and seconds each.
2. **Remote runs with a batch job.** The `chunks` bucket, Bedrock job permissions and
   `iam:PassRole` on the batch role, the batch role's ARN in the runtime config, a
   preflight check, and `submit`, `status` and `collect` in the batch client (always
   padded, no on-demand fallback). `--remote`, `--yes`, `--no-wait`. Known limit until
   slice 3: job state is in memory, so a stopped task loses its job.
   *Check:* `chunk --remote --limit 10` in dev; run again for nothing to do; compare
   with slice 1's output; record the job time and padding.
3. **Surviving a stopped task.** The `submitted` status and `batch_job` field in both
   ledgers, `ledger list` and `status` showing them, the manifest, the resume step, the
   6-hour wait limit.
   *Check:* stop a task while it waits, run again: it collects the same job.
4. **Cost and scale, before prod.** `--estimate`, cutting windows over the token limit
   down so those documents no longer fail, `--departments`, and removing the pooled
   embedder if local runs no longer need it (done in slice 2).
   *Check:* `--estimate` for all of prod (about 11,600 documents) and the account's
   batch quotas.

## To check before the first remote run

- Titan Embed v2 batch jobs run in eu-west-2: the AWS docs list it, and #53's live runs worked. Not run from this repo.
- The account's batch quotas: records per job, concurrent jobs.
- Whether a task that waits hours is acceptable until #67 is done.

## After this

Steps 13 and 14 read the chunks bucket and drive the toolkit's batch extractors. Slice
3's job state pattern is the starting point for their batch jobs.
