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
2. **Embeddings are on demand, locally and in a task.** One Titan call per sentence window,
   8 at a time. Bedrock batch jobs are deferred (#102): they need a batch role, padding to
   100 records, job state to survive a stopped task, and a wait of at least 10 minutes per
   job, and none of that has been tried against real Bedrock. The code is kept on the
   branch `ap/archive/chunk-stage-batch`. Spec 3.1 says Bedrock stages always batch; for
   this stage that is put off until on-demand has real numbers.
3. **A local run needs `--limit`** (about 12 seconds a document) and writes only to
   `./output/`. A `--remote` run does the same in a task with the real ledger and the
   chunks bucket, and its `--limit` is optional.
4. **Output goes to a new `chunks` bucket**, one JSON per document at
   `{source}/{key}.json`. Locally it is `./output/chunks/{source}/{key}.json`.
5. **Chunk IDs come from the toolkit's `IdGenerator`** (`aws::...` content hashes), so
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

## A run

Locally and in a task alike:

1. Work out what is pending: the text stage's `done` records, minus this stage's `done`
   and `failed` records. The newest documents go first.
2. For each document, until `--limit` is reached: read its text output, build its sentence
   windows, embed them, cut the chunks, write the output, then record `done`. A document
   with a window the model rejects is recorded `failed` with the reason, and the run goes
   on. Any other error (an expired login, throttling that outlasted the retries) stops the
   run, and documents already recorded stay recorded.

A stopped run loses only the document in flight. The next run finds it still pending.

## Output format

```
key, version, source_name, fingerprint (of the chunking settings),
code_version, chunked_at, chunks: [TextNode.to_dict(), ...]
```

`TextNode.to_dict()` is what the toolkit's batch extractors read. Each source carries
`add_versioning_info(id_fields=["key"])`, ready for load. Empty chunks are dropped. The
fingerprint is stored in the file, not the path: stale settings are Milestone D.

## The command

```
dia pipeline chunk [--limit N] [--departments "A,B"] [--input s3|local] [--estimate]
                   [--ignore-ledger] [--retry-failed] [--remote] [--yes] [--no-wait]
```

`--remote`, the confirmations and the usage errors follow `dia pipeline text`. `--estimate`
is local only, and needs no `--limit`.

## The slices

Each slice is one PR, leaves `dia pipeline chunk` runnable, and removes the old code it
replaces. Each ends with a real run, whose numbers go in the handover.

1. **A local chunk run, end to end.** `dia pipeline chunk --limit N [--input]
   [--ignore-ledger] [--retry-failed]`, local only, with on-demand embeddings. `build_windows`
   and `replay`, the toolkit IDs, the output model, `run_chunk_stage`, and the ledger
   with `done` and `failed`. Removes `graph_extraction_adapter.py` and
   `graph_extraction_source.py` if nothing else needs them; closes #53.
   *Check:* chunks of 2 trial documents read by eye; counts, sizes and seconds each.
2. **Remote runs, on demand.** The `chunks` bucket, permission for the task role to call
   the embedding model, and `--remote`, `--yes`, `--no-wait`. The same code as a local run.
   *Check:* `chunk --remote --limit 10` in dev; run again for nothing to do; compare
   with slice 1's output; record the time per document and any throttling.
3. **Deferred: batch embeddings** (#102). Only if the numbers from slice 2 say on-demand is
   too slow or too dear for prod.
4. **Cost and scale, before prod.** Built. A window over 20,000 characters is cut for the
   model only (`MAX_EMBED_CHARS`), so those documents no longer fail. `--departments` (same
   matching as the text stage). `--estimate` (local only): the documents, windows, characters,
   and rough tokens, cost and time, with no model call. The cost and time are rough: 4
   characters a token, Titan's on-demand price (about $0.00002 per 1,000 tokens, shown in pounds at a fixed 0.79 to the dollar), and 30
   windows a second (measured in #52).
   *Check:* `--estimate` for all of prod (about 11,600 documents), then compare it with a
   real run's numbers.

## To check before the first remote run

- Titan Embed v2 on demand works from the task in eu-west-2 (it worked from a laptop in
  the old repo). The task role's permission is from AWS's reference table, not a real call.
- Whether a task that runs for hours is acceptable until #67 is done: 12 seconds a
  document is about 20 minutes per 100 documents.

## After this

Steps 13 and 14 read the chunks bucket and drive the toolkit's batch extractors. What we
learn here about on-demand speed and cost feeds into #102 and into how those stages batch.
