# Handover

This is the working handover for the DIA pipeline, written when David Gillespie
handed the work over to Aakash. It is for whoever picks the work up next, human or
agent. It goes stale quickly: **update it at the end of every PR**, and keep section
1 accurate above all.

The agreed design is in [`pipeline-spec.md`](pipeline-spec.md), and its section 7 is
the build plan. This file covers where things stand, what to do next, and the
facts that are not obvious from the code.

## 1. Where things stand

State on 21 December 2026. The text stage (step 10) and the chunk stage's slices 1, 2 and 4 are on `dev`
(the three chunk PRs, #100, #101 and #103, were stacked, so `dev` has one squash commit, #100). Neither
stage has been run as a task. Propositions, topics, Opus 5 and the batch building blocks are built and open as a
stack of six PRs, #105 to #110 (below), and none of that has run against real Bedrock. Step 11 is planned
(section 2.5). Check `gh pr list` and
`git log origin/dev` before relying on any of this.

**Built, and run for real in dev**

- **Remote running.** (`--remote` runs the *deployed* image, not your working tree: a new command only
  works with `--remote` after it is merged to `dev` and CI has deployed it. Seen when
  `dia pipeline text --remote` ran before its PR was merged: the task stopped with "No such command".)
  `dia pipeline preflight --remote` starts a task on the shared
  ECS cluster, follows its logs, and exits with the task's exit code. `dia pipeline
  tasks` (with `--mine`), `tasks logs <id> [--follow]` and `tasks stop <id>` work
  against real ECS. All six preflight checks pass in a task, including Neptune.
  - `--remote` runs the *deployed* image, not your working tree. A new command only works with
    `--remote` after it is merged to `dev` and CI has deployed it. Seen when
    `dia pipeline text --remote` ran before it was merged: the task stopped with "No such command".
- **The task stack, image and runtime config.** The Fargate task definition, its
  roles, the log group, the task image (`task/Dockerfile`, `pipeline` extra only) and
  the SSM runtime config parameter are deployed. CI builds the image and deploys on
  every merge to `dev`. A CI job imports every task module inside the built image.
- **Naming.** One module, `dia.naming`, builds every deployed name from the phase.

**Built, but not run against real AWS**

- **Knowledge base stack (#77).** `stacks/knowledge_base.py` builds the Bedrock
  knowledge bases for the sources in `deployed_knowledge_base_sources()`, which are the
  `SOURCES` whose `knowledge_base` block has `deployed=True`: today the two DBR ones.
  To deploy another, set `deployed=True` on its entry. One retained S3 Vectors bucket,
  and per KB a retained index, a role that reads only its own prefix, the KB and its
  data source. A dev KB that reads the GATS bucket (declared, not deployed) is
  cross-account, so the prod bucket's policy must allow the KB role first. Deploying
  creates empty KBs: upload the documents and sidecars, then start an ingestion job
  per data source. The agent gets its KBs from the gateway, so the KB IDs are stack outputs only. Plan:
  `docs/knowledge-bases-plan.md`.
  **A source key is permanent.** It sets the KB's name, its index and data source
  names, and the construct IDs. Renaming one replaces the KB, role and data source
  (the KB ID changes, and every document is ingested again) and leaves the old index
  and its vectors behind. **Deleting the stack and deploying it again fails**, because
  the retained vector bucket and indexes still hold their fixed names: delete or
  import them first.

- **Shared source declarations (#78).** Every dataset is declared once in
  `src/dia/sources/definitions.py`, whichever pipeline uses it. Preflight and the
  task stack read them, and the four new knowledge base buckets exist in CDK.
  Preflight's source check is now called `source gats_business_cases` and reads the
  declarations. Run `uv run dia pipeline preflight` once to confirm it works against
  real AWS; nobody has yet.
- **The sidecar model (`dia.sources.sidecar`).** `Sidecar` holds the metadata fields
  (only `document_type` is required; `is_latest` is a boolean and everything else is
  text, except `date`). `date` is a common key every source may carry. It is a real
  date in Python and a `YYYYMMDD` number in the file, so Bedrock can filter ranges.
  The model is strict: it does not accept text dates. Each source's metadata step
  parses its own date format with `parse_date`, which turns `2025`, `202606` or
  `20260901` (or `2026-06-01`) into a date, using the first month and day when they
  are missing. The dashes are all or nothing: `2026-0601` is rejected. A source with
  `MMYYYY` dates, such as the DBR report filenames (`062026`), converts them to
  `YYYYMM` first. There is no `year`, `assurance_date` or `file_reference` key.
  **Every field except `document_type` can be missing.** A missing value is left out of the
  file, never written as `null`, so whatever reads a label (the text stage first) must treat each
  of them as possibly absent. `date` is missing for about 3% of the older export's documents,
  13% of the newer one's, and the basic labels; `alb` is missing for any submitter that is not
  an ALB. A filter on a field never matches a document that lacks it.
  `sidecar_key`, `is_sidecar_key`, `to_json` and `from_json` write and read Bedrock's
  simple `{"metadataAttributes": {...}}` format, and `to_json` raises `SidecarError`
  for a file over Bedrock's 10 KB limit. `check` compares a sidecar with the keys its
  source declares. Pure code, with tests; no AWS. Not yet used by anything, so it is
  not in `TASK_MODULES`: add it when a task command imports it. A test fails if a
  source declares a key that `Sidecar` lacks, or the reverse.
- **GATS sidecar mapping (`dia.sources.gats_sidecars`).** `documents_for_row` turns one
  export row into a `{file name: Sidecar}` dict, one entry per document the row lists
  (pass it the row's `row_sidecar` if you already have it, to avoid building it twice),
  for both export layouts. `choose_documents` takes and returns such a dict. It picks which to label: it
  filters by department, orders newest first by `Sidecar.date` (no date last), then
  takes the first `limit`, so `--limit` counts documents. A department matches on
  `department_name`, ignoring case, so it includes its ALBs. The submitter is matched
  ignoring case and extra spaces. A known ALB (in `PARENT_MAP`) gives its parent as the
  department and is the ALB. A known department is written in its canonical spelling,
  with no ALB. Any other submitter is kept as written, with no ALB. Names are compared
  ignoring case, extra spaces and a leading `The`, with `&` read as `and`. The date is the first of `CO_SpendStartDate`,
  `CO_DT_SpendStartDate` and `CO_CaseSubmitDate` that has text (only the last is in the
  newer export). It is read as ISO, `01 April 2025` or `30-Mar-26`. A date that is empty,
  unreadable or before 1990 (such as `0001-01-01` or `1970-01-01`) leaves `date` out and
  keeps the documents; an unreadable value does not fall back to the next column.
  `unreadable_date` returns the text of such a date, so the dry run can count it apart
  from an empty one. `is_test_row` finds rows from test submitters, and `_file_names`
  keeps a file name with a comma whole. It also
  reads the export from S3: `export_key` turns `latest`, a bare file name or a key into
  the key to read (`latest` is the newest CSV in `spend-controls-raw-data/gas/`, a bare
  name is looked for in `spend-controls-raw-data/`), and `read_export` returns its rows,
  reading `utf-8-sig`, and `list_bucket_keys` lists a prefix. `unrecognised_submitter`
  and `unmatched_departments` give the dry run two more of its counts. Its date and file-list parsing were checked against local
  copies of the 8 March 2026 older export and the 19 November 2026 newer export (counts
  only: 2.8% of the older export's documents and 13% of the newer one's have no date),
  but it has not been run against the bucket.
  **Accepted risk:** a document listed by two rows (a resubmitted case) keeps the
  sidecar of the row merged in last, and counts once towards `--limit`.
- **The metadata dry run (`dia pipeline metadata`, `dia.sources.sidecar_plan`).**
  `dia pipeline metadata [--export ...] [--limit N] [--departments "A,B"] [--report FILE]`
  reads the exports, lists the documents bucket and reads the labels already in it, and
  prints counts. It never writes to S3: a test checks that it makes only `GetObject` and
  `ListObjectsV2` calls (`--report` writes a CSV on this machine, only when asked). In dev
  it reads through the cross-account role (session name `dia-metadata`).
  With no `--export` it reads `OLD_EXPORT_KEY` (the last older-layout export, 8 March 2026,
  as those exports stopped) and `latest`, and warns if a newer file appears in the older
  folder. `--export` can be repeated and replaces the defaults; the later export wins for a
  shared file. The two exports do not overlap today.
  `sidecar_plan.plan` is pure (it is given a function that reads labels). Every document in
  the bucket gets one `Outcome`: **from_export** (an export lists the file, any type),
  **rebuilt_from_case** (not listed, but its old label's spend ID is a case in the exports),
  **old_label_kept** or **old_label_fixed** (not listed, case not in the exports: the old
  label as it is, or with `department` renamed and `file_reference` dropped),
  **old_label_unfixable** (left alone), **basic_label** (no export, no label, a PDF or
  `.docx`: only `document_type`), or **waiting_for_new_step** (no export, no label, any other
  type: nothing yet, see #85). A label is only replaced if what it would get differs
  (`new`, `replacements`, `unchanged`), so a run can be repeated. With `--limit` or
  `--departments` only the chosen listed files are in the run. Rows from test submitters are
  skipped and counted. A bucket key ending `.metadata.json` is a label and any other `.json`
  file is ignored. Run in prod on 8 March 2026 older export plus the 20 November newer one,
  the dry run gives: 8,257 from the export (2,496 new, 5,761 replacing an old label), 4,187
  rebuilt from their case, 818 kept, 12 fixed, 640 basic, 1,958 waiting, nothing unfixable.
  That is 3,136 new labels and 9,960 replaced.
- **Writing the labels (8c, `dia.sources.sidecar_writer`).** `dia pipeline metadata --write
  [--overwrite] [--yes]` writes what the dry run planned. **Run in prod on 26 November 2026:**
  a trial of 10 new labels (`--export latest --limit 10`), then the full run (`--write
  --overwrite`): 3,190 new and 9,960 replaced, no failures (54 more new than the 20 November
  dry run). The 9,960 old labels, as they were, are in `./output/metadata/20261126T130700Z/` on
  the machine that ran it. That is the **only copy**, with each label's `file_reference`, so
  keep it. It asks first (default no; `--yes` skips). A new label is
  written with `IfNoneMatch="*"`, so a label that appeared since the plan is skipped and never
  replaced. `--overwrite` also replaces labels that differ, after saving each old one, as it was,
  under `./output/metadata/<time>/<key>`; if a save fails nothing is written (`SidecarPlan.replaced_text`
  holds the old text for this). 16 writes at a time (the client's pool is sized to match). A label
  that fails, such as one over 10 KB, is counted and the run continues; the exit code is 1.
  `select(plan, overwrite=...)` is the one place that says which labels a write touches: the
  CLI's counts and prompt and `write_plan` both use it, and `WriteResult.backup_dir` says where
  old labels were saved, so the CLI reports what the writer did. A 409 from a racing conditional
  write counts as `skipped_exists`.
  `./output/metadata/<time>.csv` lists keys and `new`, `replaced`, `skipped_exists` or `failed`.
  `--write` in dev exits 1 before any S3 call, because the role is read-only; `--overwrite` or
  `--yes` without `--write` is a usage error. Spec 3.5 records this as the one exception to "local
  runs write only locally". The prod role could write to `files/`.

- **The pipeline ledger (`dia.pipeline_ledger`, step 9).** Records what each stage did to each
  version of each document, so a run over a whole department only does the new and changed
  ones. Table `dia-pipeline-ledger-{phase}` (CDK, `stacks/storage.py`; the old `dia-ledger-{phase}`
  stays until the old code goes): partition key `source#stage`, sort key `document_key#version`.
  Example: `gats_business_cases#text` / `files/HMRC case.pdf#2026-11-24T10:15:00Z`. The version is
  the document's S3 `LastModified` (`document_version`), so a re-uploaded file is done again and
  records of older versions stay. `DynamoLedger` and `LocalLedger` (JSON files) share one
  interface, `records(source, stage)` and `record(records)`, and one set of tests. A stage calls
  `pending(versions, records, retry_failed=...)` for what is left. **Rule: record a document as done
  only after its output is written.** If the run stops first there is no record and it is done
  again; a record written ahead of the work would make it skipped for good. A failed record keeps
  its reason and is skipped until the document changes or `retry_failed` is set.
  `open_ledger(source, stage, names=, remote=, ignore_ledger=)` gives a stage its ledger: the real
  table for a remote run; for a local run a `LocalLedger` in `./output/ledger/` holding a copy of the
  real records for that source and stage (replacing any earlier copy), or empty with `ignore_ledger`
  (refused for a remote run). A local run never writes to the real table. Read-only commands
  `dia pipeline ledger list --source S --stage T [--failed]` and `status --source S` show the real
  table. **Not built:** the `--ignore-ledger` and `--retry-failed` options themselves, because they only
  mean something to a stage; the text stage declares them and calls `open_ledger` and `pending`.
  `dia.pipeline_ledger` is not in `TASK_MODULES` yet: add it when a task command imports it.
  Preflight checks the new table. Built and tested with moto, **not
  run against the real table until this is deployed.**
- **Legacy ledger import (`scripts/import_legacy_ledger.py`, one-time, dev only).** The old code
  ingested documents into the dev graph and kept `file_reference_mapping_new_v2.json`, a map of
  `file_reference` to file name (6,072 entries; 5,888 are in the prod bucket, and the labels
  replaced in step 8 agree with it for all 5,888; 184 are not in the bucket and are skipped).
  The script records each found document as done for **every** stage, at its current
  `LastModified`, with `code_version` `legacy-import`, so the new pipeline keeps the old graph
  data and does not ingest those again. That assumes they have not changed since. About 41,000
  records. Dry run by default; `--write` asks first; records that already exist are left alone,
  so it can be run again. To run it, after this is merged and CI has deployed the table to dev:
  with dev credentials, `uv run dia pipeline preflight` (the ledger table should be ok), then
  `uv run python scripts/import_legacy_ledger.py <map file>`, check the counts, then add `--write`,
  then run the dry run again (it should find nothing to write). Delete the script afterwards.
  **Run in dev:** a local text run on 4 December 2026 found 5,888 done text records, the number of
  documents in the map, so the import has been written. Not checked: the other stages' records.

- **The agent's gateway client (`dia.agent.gateway`).** The agent now gets the tools of the AgentCore
  gateway (`gds-idea-mcp`, repo `gds-idea-agentcore-gateway`) as well as its local ones: `make_agent`
  passes both MCP clients. The gateway only accepts SigV4-signed requests, so `SigV4HttpxAuth` signs
  each request with botocore (service `bedrock-agentcore`, credentials read fresh each time) and
  `gateway_transport` plugs it into the MCP SDK. The URL is read once from SSM
  (`/gds-idea/gateways/<name>/url`), inside Strands' background loop. Redirects are not followed, because
  httpx does not sign a redirected request again. `dia agent status` has a `gateway` line, `OK` or `FAILED` (no tool
  list): it fails if the gateway lists no tools or a tool name is over Bedrock's 64 characters, and it runs
  whether or not the tunnel is up. **The gateway is required:** if it cannot be reached or signed for,
  `dia agent ask` fails when the agent is built, and `dia agent status` is FAILED overall. **Tested with mocks, and `dia agent status` has been run
  against the real dev gateway and reports `gateway: OK`** (the signing works). No agent question has been
  asked through it yet. Why not `mcp-proxy-for-aws`: every release needs `botocore>=1.41`, but `aioboto3` (the
  `pipeline` extra, removed in the chunk stage's slice 2, so this cap is gone: re-check) capped it below 1.40.62, and 2.x needs fastmcp 4, which graphrag-lexical-graph does
  not support. Revisit when either moves. Strands starts MCP clients when the `Agent` is built and
  keeps them open (a thread and a session each) until `agent.cleanup()`; nothing calls it, which is
  fine for the one-shot CLI and needs fixing before the agent runs in a long-lived process.
  **Athena is on the gateway.** The local Athena tools, their settings and `awswrangler` are removed.
  The agent now uses `<dataset>___read_sql` then `<dataset>___run_sql` for `gats-assurance`, `contracts`,
  `gmpp`, `service-assessments`, `workforce-commission` and `digital-performance`. The default prompt and
  the DBR skill tell it to read a dataset's notes first and no longer name tables or columns, so the
  gateway's notes are the one place they live. Differences from the old tools: contracts come from
  `taxonomised_contracts`, the workforce data has no pay or diversity columns, and each result is capped.
  `ATHENA_SCHEMA_REFERENCE`, `SQL_HARD_RULES` and the common rules are shared fragments, so every template
  now gets the new text. **The knowledge bases are on the gateway too.** The local `kb_search_*` tools and
  the `dia-kb-arns` secret (its CDK resource too, so the next deploy deletes it) are removed; the agent uses `<name>___retrieve`
  (`gats-business-cases`, `sr25-bids`, `sr21-bids`, `nao-reports`, `efficiency-reports-26`, and the new
  `other-reports`). Each call returns up to 5 passages and there is no `top_k` (it was 10). Not checked:
  that the gateway's knowledge base IDs match the ones in the old secret. The secret itself is still
  deployed by CDK; remove it in a later infra PR. **Not yet moved:** the other templates' own SQL and KB
  sections (`*_athena_queries`, `GATS_*`, `templates/dbr.py`, and `kb_search_*` in `query_templates.py`,
  `ai_transformation.py`, `graph_cost_aware.py` and `sovereign_stack.py`) still
  name the old tools and tables and are broken until they move to skills. **Still local:** graph search
  (`default_`), `wait_after_timeout` and `web_search_gov`.

**Agreed, not built**

- **Two pipes, kept separate.** *Graph*: our extraction into Neptune and OpenSearch.
  *Knowledge base* (KB): Bedrock reads the documents. They complement each other.
- **Metadata is its own step**, separate from both pipes. For every document in
  every source it writes a `<document>.metadata.json` sidecar next to the document,
  in Bedrock's format (`{"metadataAttributes": {...}}`), including in buckets we
  don't own, such as GATS. The typed model (`Sidecar`, built) holds the field names,
  which match the keys the KBs already use. The KB reads the sidecar as it is. The
  graph's text stage reads it and adds the fields to the extracted text, and **skips
  and logs a document that has no sidecar**.
- **Who writes sidecars where.** A bucket of ours: either phase writes its own. A
  bucket we only consume, such as GATS: only prod writes, because dev reads it
  through the read-only cross-account role. A dev run of the metadata step warns that
  it cannot write there. So the GATS sidecars need a prod run first.
- **The trial run.** Take the **latest 10 GATS business cases** from scratch through
  every stage into the dev graph, and ask the agent about them. Each stage is a new
  `dia pipeline <stage>` command that runs locally and with `--remote`. What
  "latest" means is not decided (see section 2).

- **The text stage (`dia pipeline text`, step 10; on `dev` since #91 and #94).** Tested with fake S3, a
  local ledger and the real task image's import check, and **run on a laptop against the real dev
  bucket and ledger** (see "The first real run" in section 2). **Never run as a task yet.** Where it is:
  `dia.sources.document_listing` (one listing gives each readable file's version, which have a label,
  and a count of the files no extractor reads), `dia.sources.access` (`reader_client`: credentials that
  refresh themselves, narrowed by a session policy; checked in dev, section 6),
  `dia.extractors.content_type_for` (file name to content type, `None` if unsupported),
  `dia.pipeline.text_stage` (`run_text_stage`, `TextRunSummary`) and the command in `cli.py`.
  `dia.sources.sidecar.label_metadata` turns a label into the output's `metadata`, and
  `is_document_key` is shared with the metadata dry run.
  A run: list, drop what the ledger has, read the labels of the pending PDF and Word files that have
  one, `choose_documents`, then 4 threads download, extract and write, and the ledger is saved every
  100 documents. What each document ends as, the options and the output shape are in section 2.
  The task image imports the new modules (`TASK_MODULES`, including `dia.extractors`, which proves
  `pdfplumber` and `python-docx` are in the image).

- **Extractors: text and tables once, in reading order (#90).** The PDF extractor
  wrote each table as markdown and then the page text, which already holds the table's text, so every
  table appeared twice. A pasted screenshot's window frame was also read as a table. Word wrote all
  paragraphs, then all tables, and repeated a merged cell once per column it spans. Now:
  - PDF (`extractors/pdf.py`): tables are found with `find_tables`, kept only if `looks_like_table`
    (`extractors/tables.py`: at least 2 rows and 2 columns, and at least 25% of the cells filled,
    after empty rows and columns are dropped); the text inside a kept table is left out of the page
    text; and each table is written where it sits on the page, between the text above and below it.
    A grid that fails the test stays ordinary text. Text beside a table, at its height, comes after it.
  - Word (`extractors/docx.py`): paragraphs and tables in document order; a merged cell is written once
    (the other positions it covers are empty cells).
  - PDF: a table has a blank line on each side, so two tables with no text between them stay two
    blocks and do not read as one long table.
  - Both: cells are one line, `|` is escaped, empty rows and columns are dropped. The
    `--- Page N Tables ---` and `--- Document Text ---` markers are gone (nothing read them).
  - On the 14 real PDFs from the local trial, words fell from 102,768 to 74,613 (27%), with table text
    exactly once (the plain page text has 71,730 words; the rest is table content it lacks). Word: 2%
    fewer words, mostly merged cells. The speed is the same (10.8 s against 11.2 s on the largest PDF).
    The pasted-screenshot case falls from 3,593 to 1,244 words but is not clean: part of the screenshot
    still reads as tables.
  - Not handled: headers, footers, text boxes, nested tables and content controls in Word; text in
    two columns beside each other (read in the PDF's own order); scanned PDFs (they have no text and
    fail as "no text extracted").

- **The chunk stage, slices 1, 2 and 4 (`dia pipeline chunk`, step 12; on `dev` since #100, which holds #101 and #103).** Planned in
  `docs/plans/chunk-stage.md` (slice 3, batch, is deferred to #102). Built and tested with fakes, **not yet run
  against real Bedrock**: the first real run (`dia pipeline text --limit 2`, then `dia pipeline chunk --limit 2
  --input local`) is still to do and its numbers belong here. What exists:
  - `dia.chunking.semantic`: `build_windows(text, config)` and `replay(split, vectors, config)`, which cut
    llama_index's semantic splitter in two at the embedding step, so many documents' windows can share one
    batch job later. A parity test checks the chunks equal llama_index's own, so an upgrade that changes the
    private methods it calls fails a test. `use_semantic_splitting=False` is honoured (the pieces are the
    chunks, nothing is embedded).
  - `dia.chunking.nodes.build_chunks`: toolkit IDs (`IdRewriter`: `aws::` content hashes, so the same text
    and metadata give the same IDs), bookkeeping keys hidden from the LLM and embeddings, and
    `add_versioning_info(id_fields=["key"])` so load (step 16) can supersede an old version of a document.
    `extracted_at` and `code_version` are left out of the metadata so re-extracting unchanged text keeps the
    IDs. The text's `version` is in the IDs, so a re-uploaded file is a new version.
  - `dia.chunking.embedder.TitanEmbedder`: on-demand Titan calls, 8 at a time. A `ValidationException`
    (for example a window over 8,192 tokens) fails that document; any other error stops the run.
  - `dia.pipeline.chunk_stage.run_chunk_stage` and `ChunkOutput`: the output is one JSON per document at
    `{source}/{key}.json` (locally `./output/chunks/`) with `key`, `version`, `source_name`, `fingerprint`
    (`ChunkingConfig.fingerprint`), `code_version`, `chunked_at` and `chunks` (`TextNode.to_dict()`). The
    pending documents are the text stage's done records minus this stage's; the newest go first and `--limit`
    counts attempts. The ledger is saved after each document. **A text record with no `output_location` is
    skipped and not recorded: the legacy import made all of dev's 5,888, so only documents the new text stage
    has done can be chunked.**
  - Known limits: a local run embeds every window with one Bedrock call (about 12 s a document); the stored
    settings fingerprint is not compared with anything yet.
  - **Slice 4, cost and scale (built and tested with fakes; not run against real data).**
    - `--estimate` (local only; no `--limit` needed): `estimate_chunk_run` in `dia.pipeline.chunk_stage` reads the
      pending text outputs, builds the windows, and counts documents, windows and characters, with no model call
      and no writes. `ChunkEstimate` turns that into rough tokens (4 characters a token), cost in pounds (Titan v2 on
      demand, $0.00002 per 1,000 tokens from #48, converted at a fixed 0.79 pounds to the dollar, which will drift) and time (30 windows a second, from #52). **All three are
      rough constants in `dia.chunking.embedder`, not measurements from this code; check them against the first
      real run.**
    - A window over `MAX_EMBED_CHARS` (20,000 characters) is cut for the model only, in
      `TitanEmbedder`; Titan v2 takes 8,192 tokens or 50,000 characters. The chunk text is not cut, and the cap is
      a guess below the token limit for dense text. A window that is still rejected fails its document as before.
    - `--departments "A,B"`: matched on each text output's `department_name`, with the text stage's
      `name_key` (now public in `dia.sources.gats_sidecars`). It has to read every pending text output to
      see the department, so with a rare department and a large backlog it reads a lot and does little; other
      departments' documents do not count towards `--limit` (summary line "other departments").
    - Also: the summary label "text output missing" is shortened so it no longer runs into its column.
  - **Slice 2, remote, on demand (built and tested with fakes; never run against real Bedrock or as a task).**
    Bedrock batch embeddings were built and then dropped for now (#102): the code is on the branch
    `ap/archive/chunk-stage-batch`, and nothing in `dev` uses it.
    - Infrastructure: the `chunks` bucket (retained), read and write on it for the task role, and in preflight's
      bucket list; the task role can call `bedrock:InvokeModel` on the Titan embedding model only
      (`stacks/shared/iam.py: grant_bedrock_invoke`). **That permission is from AWS's reference table, not proven
      by a real call from a task.** The batch role and the runtime config are unchanged.
    - `dia pipeline chunk --remote [--limit N] [--retry-failed] [--yes] [--no-wait]`. Inside a task the same command
      uses the real ledger and the chunks bucket, and embeds on demand like a local run. `--limit` is optional
      there; a local run still needs it. Same confirmation rules as the text stage.
    - **Known limits:** about 12 s a document, so a full prod run (about 11,600 documents) is about 39 hours on
      one task, if the measurement holds; a window over the token limit fails its document; no time limit on a
      task (#67). The first real runs decide whether on-demand is good enough (#102).
    - Removed: the unused `dia.embeddings` package (the old batch splitter, the pooled embedder and the batch
      client) and the `aioboto3` dependency.

- **Propositions and topics, local (steps 13a and 14a; PRs #105 and #106, not merged).** Planned in
  `docs/plans/extraction-stages.md`. `dia pipeline propositions` and `dia pipeline topics`, each
  `--limit N | --estimate [--departments] [--input s3|local] [--ignore-ledger] [--retry-failed] [--model]`. They run
  on a laptop only, with on-demand Bedrock calls, a copy of the ledger, and output under `./output/propositions/` and
  `./output/topics/`. They refuse to run in a task and have no `--remote`. Each reads the previous stage's done
  records (chunk, then propositions), asks the model about each chunk, adds the answer to the chunk's metadata
  (`aws::graph::propositions`, then `aws::graph::topics`, the keys the toolkit's graph build reads), writes the
  file, and only then records the document as done. A document fails for its own problem only (the model rejects a
  chunk, or nothing comes back); any other error stops the run. Both use the toolkit's own on-demand extractors and
  parsers. Propositions uses the toolkit's prompt; topics uses our `graph_extraction_prompts.TOPIC_EXTRACTION_PROMPT`
  with the source's `DocumentType.entity_classifications`. The toolkit's answer cache (`./cache/llm/`, gitignored) is
  on, so asking about the same chunk again is free. **Not run against real Bedrock**: the first real runs are
  `--estimate`, then `--limit 2`, read by eye, and they should replace the guessed output sizes in both estimates
  (30% and 100% of the input). Shared code: `dia.pipeline.output_reader` (one reader for stage outputs),
  `dia.pipeline.run_options`, `dia.extraction.errors` and `dia.extraction.pricing`. `_find_pending` and
  `_read_pending` are close copies in the chunk, propositions and topics stages: share them in their own PR.
- **Opus 5 (PR #107, not merged).** `--model eu.anthropic.claude-opus-5` on both commands (`ApprovedModel` is a `StrEnum`, so typer checks the
  choice). Sonnet 4.6 stays the default. Opus gets no temperature (llama_index leaves it out; `ApprovedModel.takes_temperature`,
  checked by a test against the installed llama_index) and has thinking turned off (it thinks by default, billed as output).
  `--estimate` prices the chosen model from `dia.extraction.pricing`. Opus 5 is 5/3 of Sonnet 4.6 on every price.
  The Sonnet vs Opus comparison script is deliberately left for a PR at the end.
- **Batch building blocks (steps 13b and 13c; PR #108, not merged).**
  - `dia.extraction.batch.BedrockBatch`: `submit`, `status` and `collect`, none of which wait (plan: "The batch
    module"). Padded to 100 records. Only the Anthropic Messages format. A cut-off answer collects as `None`.
  - The ledger has a `submitted` status with `job_arn` and `manifest_key`, a `delete` method on both ledgers, and
    `pending()` skips submitted documents. `dia pipeline ledger status` has a `submitted` column.
  - The task role can create, get and stop batch jobs on the approved models and pass the batch role to Bedrock
    (`stacks/shared/iam.py: grant_bedrock_batch`). It has no `InvokeModel` on the extraction models and cannot list
    jobs. The runtime config has a new required field, `batch_role_arn`. **Because of that, code from this PR cannot
    read dev's parameter until the stack is deployed, and older code cannot read it after** (the model rejects
    unknown fields): update your checkout after the deploy.
  - `scripts/check_batch_access.py [--model M] [--wait]` runs one tiny real job. **Not yet run.** It uses your own
    credentials, so it does not prove the task role's permissions.
  - Nothing calls any of this yet: no command submits a job.

- **`propositions --remote` (step 13d; PR 109, not merged).** `dia pipeline propositions --remote` starts a task that
  runs the batch flow in `dia.pipeline.batch_stage`: collect the answers of jobs that have finished, submit what is
  pending as one new job, and exit; run it again later. Real ledger, chunks read from the chunks bucket, outputs in
  `graph-raw` under `propositions/`. A document with a chunk that gets no answer is failed at once and skipped until
  `--retry-failed`. A failed, stopped or expired job puts its documents back to pending, and they are submitted again in
  the same run. `dia pipeline batch jobs` lists the submitted jobs. `PropositionExtractor.render` and `parse` are pinned by tests to
  what the on-demand path sends and keeps. **Not run for real**: it needs the deploy, the chunks, and the first real
  batch job (see `docs/plans/extraction-stages.md`, "What `--remote` needs"). `S3OutputWriter` has an optional `prefix`.
  The pending-and-read logic is now in four places (chunk, propositions and topics stages, and `batch_stage`): share it
  in its own PR.

- **`topics --remote` (step 14b; PR 110, not merged).** The same flow as propositions, as a second spec for
  `dia.pipeline.batch_stage` (`dia.pipeline.topics_batch`): reads the propositions stage's records and its output in
  `graph-raw`, writes `topics/` there. `ChunkTopicExtractor.render`, `parse` and `count` are pinned by tests to what the on-demand
  path sends and keeps, with an end to end test. The in-task code is one function for both stages
  (`_run_batch_stage_in_task`), and the option checks are shared (`_check_model_stage_options`). The fake batch service
  for the command tests is in `tests/batch_fakes.py`. **Not run for real**, and it needs propositions to have run first.

**Not started:** validate, embed and load (steps 15 to 17), and step 11 (logging, metrics, run summaries).

**Old code, removed in #93.** The first build's `extract-text` and its runner, `sources/known.py`,
`protocol.py` and `s3.py`, `DataSource` and `DocumentReference` (so `dia/types.py`), the `metadata`
package, the old ledger and its `dia ledger` commands, the filters, `TextExtractionConfig` and
`docs/extract-text.md`, about 4,900 lines. It leaves the old
DynamoDB table `dia-ledger-{phase}` deployed (CDK retains it, and the task role keeps a grant on it):
drop it in an infra PR, since deleting a table is destructive. Still the first build, to replace or keep
when their step comes: `clients/` and the agent (`graph_extraction_prompts.py` is used by the topics stage). `writers/` is used by the text and chunk stages. The graph extraction adapter
and source went with the chunk stage (`dia.chunking.nodes` and `dia.pipeline.output_reader` replace them).
`src/dia/processing/` and `src/dia/text/` are empty packages nothing imports.

## 2. What to do next

Follow section 7 of the spec. Steps 1 to 10 and 12 are built, but the text and chunk stages have not been
run as tasks, and the chunk stage has not been run against real Bedrock. In order:

### 2.1 Open PRs

A stack of six, each based on the one before: #105 (propositions, on `dev`), #106 (topics), #107 (Opus 5),
#108 (batch module and infrastructure), #109 (`propositions --remote`) and #110 (`topics --remote`). Merge from the bottom. After each merges, change the next PR's base to
`dev` and merge `dev` into its branch (no force-push). #106's first commit moves code out of #105's files, so a
change to #105 in review may need a small rebase of the others. If the AI reviewer should look again at a PR
after a push, remove and re-add the `ai-review` label.

### 2.1a The first real runs of text and chunk

Before building on the chunk output, run both for real (sections 2.3 and the chunk stage's "To check before
the first remote run" in `docs/plans/chunk-stage.md`): text `--remote --limit 10`, then locally
`dia pipeline chunk --estimate`, `chunk --limit 2 --input local`, then `chunk --remote --limit 10`. Record
the real time per document and cost here and compare them with the constants in `dia.chunking.embedder`.

### 2.2 Choose the trial's documents

`--limit N` takes the newest label dates, and the newest are in the future (older-export spend start
dates, 2027), so `--limit 10` is about 1 to 3 cases, not 10. Options, simplest first:
1. **Leave it** for the first `--remote` run. It only has to prove the task works end to end.
2. **Choose by case**: a new option to take at most K documents per `spend_id`, or an explicit
   `--spend-ids "A,B"`. Predictable, and the agent gets several different cases to answer about.
3. **Choose by export**: only documents from the newer export, whose date is the submit date (no future
   dates). It means passing the export's information to the stage, which today does not know about exports.

**Decided (18 December):** 1 for the first run, then 2 as a cap per `spend_id`, a small PR before the trial the
agent is asked about. Not built.

### 2.3 The trial as a task, in dev

After CI has deployed the image from `dev` with #90 in it (the deploy run of #90 failed on 16 December
because two deploys overlapped on the bastion stack; check the latest `dev` deploy succeeded, or re-run it):
1. `uv run dia pipeline preflight --remote` (all checks, including the ledger table and the source).
2. `uv run dia pipeline text --remote --limit 10`. With a limit in dev it does not ask. Follow the logs
   (`dia pipeline tasks logs <id> --follow`). Expect exit 0, 10 new outputs in the text-extracted
   bucket under `gats_business_cases/files/`, and 10 new `done` records in
   `dia pipeline ledger list --source gats_business_cases --stage text`.
3. Open one output and compare it with the local one. Check the task's time and any `AccessDenied`:
   the task role has never read GATS through the narrowed session, and `TEXT_EXTRACTED` and the
   ledger have never been written from a task.
4. Run the same command again: it should do nothing (`already done`), which proves the ledger works
   from a task.
5. Record the counts and the time here, in "The first real run".

### 2.4 Scale the text stage

Run `--remote` with no limit in dev (asks first): about 6,300 documents to do. On a laptop it was about
0.4 s a document, so about 45 minutes; a task has 2 vCPU and may be slower. If it takes hours, the
options are in "Known limits" below (a process pool, a per-document time limit, #67, #68). Prod
starts empty (the legacy import is dev only), so its first run does about 15,900 documents (about 11,600
PDF and Word); it also needs prod deploy access (section 4).

### 2.5 The next steps of the build plan

5. **Step 12, the chunk stage,** in slices (`docs/plans/chunk-stage.md`): (1) a local run, built, with its real run
   still to do; (2) built, not yet run: remote runs, embedding on demand (the `chunks` bucket, permission to call
   the model, `--remote`); (3) deferred: Bedrock batch embeddings (#102), only if the numbers from the real runs
   say on-demand is too slow or too dear; (4) built: `--estimate`, long windows cut for the
   model, `--departments`. The real runs are still to do (section 2.1a).
6. **Steps 13 and 14, propositions and topics** (`docs/plans/extraction-stages.md`). Bedrock batch jobs that
   **submit and exit**: a batch job can take more than a day, so a `--remote` run collects the results of earlier
   jobs, submits new ones and exits, and the ledger's new `submitted` status remembers each job. The toolkit's
   batch extractors cannot be used as they are (one blocking call, no job ID, and they ignore our model below 100
   records), so `dia.extraction.batch` is ours. Slices: 13a propositions local, 14a topics local, Opus 5, 13b the
   batch module, 13c infrastructure, 13d `propositions --remote` and 14b `topics --remote` are **built and in review
   (#105 to #110)**; **next is the first real runs, then step 11 and step 15**. Before the first `--remote` run: run the first real jobs
   (`scripts/check_batch_access.py --wait`, for Sonnet 4.6 and Opus 5) and the real text and chunk runs (2.1a), because
   propositions reads the chunks bucket, which is empty until then. The full list of what `--remote` needs is in the
   plan. Outputs go in `graph-raw` under `propositions/` and `topics/`. Batch is only for Sonnet 4.6 and Opus 5: AWS
   says Sonnet 5.5 has no batch, so it is not approved.
7. **Step 11, logging, metric filters and run summaries** (`docs/plans/observability.md`), **after steps 13 and 14**,
   wired into all four stages in one PR. Powertools `Logger` only: metrics are CloudWatch metric filters on the
   per-document outcome lines, because Powertools Metrics writes EMF, which the task's `awslogs` driver does not
   turn into metrics. Until then the new stages use plain `logging` and a printed summary, and the numbers of the
   first real runs are copied here by hand.
8. **Step 15, validate:** pure Python; port the old repo's `topic_reconciliation.py` and
   `post_processing.py` (reconciliation works per file).
9. **Step 16, embed and load,** written as a new version of each document. Needs the `aoss` permission and
   an OpenSearch check in preflight; it also exercises the Neptune write permissions, which are untested.
10. **Step 17, check the result with the agent.** The agent must first query current versions only.

### 2.6 Harden and scale (Milestone D)

The ledger's in-progress lock and stale settings (a changed extractor or prompt marks documents stale
and asks before redoing them), shared CLI options and a shared confirmation helper (the rule is in
`cli_helpers.remote_run_warning`), `dia status` and `dia sources check`, purge, task size and run time
limits (#68, #67), all of GATS, then SR bids 2025 and the other sources. Prune is deferred.

### 2.7 Small cleanups, any time

- Move the metadata command and `scripts/import_legacy_ledger.py` onto `reader_client`, then delete
  `preflight.source_s3_client` (it assumes the role once, with no narrowing).
- Delete `scripts/import_legacy_ledger.py` and its test once nobody needs to rerun it (the import has run
  in dev; it is safe to rerun).
- Drop the old `dia-ledger-{phase}` table, its grant in `stacks/pipeline_task.py` and the test for it
  (an infra PR).
- Delete the empty `src/dia/processing/` and `src/dia/text/` packages.
- Evaluate the extraction on a larger sample (section 4).

### Step 10 in detail: what was built, and what to remember

**What a run does.** For GATS: list the documents bucket once (`list_documents`), drop what the ledger has
at the document's current version (`pending`), read the label of each remaining PDF and Word file that has
one, choose the documents (`choose_documents`: the chosen departments, newest label date first, up to
`--limit`), extract each with 4 threads, write its output, and **only then record it as done**, saving
the records every 100. If the run stops first there is no record and the document is simply done again.

| Case | Result |
|---|---|
| Extracted | output written, then recorded done |
| The extractor raises, or the text is empty (a scan) | recorded failed, with the reason. Skipped until the document changes or `--retry-failed` |
| No label, or a label that does not parse | counted and reported, **not recorded**, so fixing the label is enough |
| Deleted since the listing | counted, not recorded |
| Not PDF or Word (pptx, xlsx, png, eml, doc) | counted by extension, not recorded: it becomes pending on its own when #85 adds the type, and costs nothing to look at again, so there is no `skipped` status |
| An S3 error, or a failed write | **the run stops**, nothing recorded for that document. An expired login must not mark thousands of documents failed |

**Output.** The `TextExtractionOutput` shape (`dia.pipeline.models`), which the graph adapter and source read:
`key`, `source_name`, `content_type`, `version` (the document's `LastModified` as `document_version`, no
longer the S3 ETag), `text`, `chars`, `metadata`, `extracted_at`, `code_version`. `metadata` is the label's
fields (`model_dump(mode="json", exclude_none=True)`, so a missing field is left out and never `null`),
with `date` as ISO (`2026-11-24`; the label's number `20261124` reads worse to an LLM). The chunk stage reads it back
(`dia.pipeline.output_reader`) and leaves `metadata` visible to the LLM (`dia.chunking.nodes`). Written locally to
`./output/text-extracted/{source}/{key}.json`, and remotely to the text-extracted bucket at
`{source}/{key}.json` (for example `gats_business_cases/files/<name>.pdf.json`).

**The command.** `dia pipeline text [--limit N] [--departments "A,B"] [--ignore-ledger] [--retry-failed]
[--remote] [--yes] [--no-wait]`.
- A **local** run reads the real bucket with your credentials, writes only to `./output/`, works on a copy
  of the ledger, and never asks.
- **`--remote`** confirms, then starts a task that runs the same command without `--remote` and `--yes`.
  The task knows it is remote from `running_in_ecs_task()`, so it uses the real ledger and bucket, and never
  prompts. Confirmation (spec 3.3, first built here): in prod every `--remote` run asks; in dev it asks unless
  there is a `--limit`; the default is no; `--yes` skips. A local run never asks.
- `--yes` and `--no-wait` without `--remote`, `--ignore-ledger` with `--remote` or inside a task, `--remote`
  inside a task, and an empty `--departments` are usage errors.
- Exit code: 0 when the run finishes, even if some documents failed (they are listed, and
  `dia pipeline ledger list --source gats_business_cases --stage text --failed` shows them); 1 when the run
  stops on an S3 or disk error, or when setting up the run fails (that message does not claim documents were
  recorded). Errors go to stdout, like every other command in `cli.py`.
- GATS only for now (`SOURCE_NAME`). Labels of all pending candidates are read even with `--limit`, because
  the date is only in the label (about 10,000 reads on a first run), but only the chosen documents are
  extracted and recorded.

**The reader's credentials.** Prod reads the bucket directly with the task role. Dev reads it through the
cross-account role, which can read all of production and whose role-chained login lasts at most an hour.
`reader_client` narrows the session with a policy (`s3:GetObject` on `<bucket>/files/*`, `s3:ListBucket` with
an `s3:prefix` condition of `files/*`, 348 characters of AWS's 2,048) and refreshes the credentials before
they expire (botocore's `RefreshableCredentials`, through its private `_credentials`, which a test covers).
Checked in dev against the real bucket (section 6). The task role already has read and write on
`TEXT_EXTRACTED` and the ledger and `sts:AssumeRole` on the role in dev.

**The first real run (local, dev, 4 December 2026).** `uv run dia pipeline text --limit 3`, then
`--limit 40`, against the real bucket (through the narrowed role) and a copy of the real ledger, writing only
to `./output/`. No failures. The listing found 12,199 PDF and Word files, 5,888 already done (the legacy
import has been run in dev), 110 with no label, 0 labels that do not parse, and 3,877 files no extractor reads
(1,790 pptx, 1,745 xlsx, 92 png, 85 eml, 81 doc). Reading about 6,300 labels, listing and copying the ledger
took about 40 seconds. Forty documents took about 15 seconds more: about 0.4 s each (about 0.5 s of CPU, on a
12-core laptop with 4 threads), so about 45 minutes for the 6,300 to do. Not yet timed on a task. Two things
it showed: the newest label dates are in the future (section 2.2), and the extractors wrote table text twice
and read a screenshot's window frame as a table (fixed in #90). The ledger does not redo outputs when the code
changes, so any output made before #90 stays as it was.

**Decided**
- No `skipped` ledger status: unsupported types are counted and not recorded. A label that is missing or does
  not parse is not recorded. Empty text is failed.
- **A label corrected after a text run does not re-run the text stage.** The version is the document's
  `LastModified`, and the label is a separate object. Putting the label's time in the version would not
  work: step 8c rewrote every label on 26 November, so every version would change and all ~5,900
  legacy-import documents would be redone by every stage, including Bedrock. A corrected label reaches the
  output only after a re-run with `--ignore-ledger` (local) or when the document changes. If it is needed,
  store the label's ETag in the record and add a "labels changed" check.
- `--limit` and `--departments` choose from PDF and Word files, and a limited run touches only what it chose.

**Known limits**
- **Run time.** Extraction is CPU-bound, so the 4 threads only overlap downloads and writes (the GIL: on the
  test fixture, 2 and 4 threads were no faster than 1). About 0.4 s a document on a laptop; the old code did
  250 documents in about 4 minutes. Nothing stops a document that hangs (#67). Deferred: a process pool
  (about 2x on 2 vCPU) and a time limit per document.
- **Prod starts empty.** The legacy import is dev only, so the first prod text run does about 15,900
  documents and asks first. Plan it.
- **No in-progress lock** (spec 3.6). Two runs at once duplicate work. Nothing is corrupted: the writes are the
  same and the record keys match.
- **The ledger does not redo a document when the extractor or code changes** (no stale settings yet).

**Decided for the GATS metadata step**

- **"Latest"** is newest by the sidecar's `date`. In the older export that is the spend
  start date (`CO_SpendStartDate`, then `CO_DT_SpendStartDate`, then `CO_CaseSubmitDate`);
  in the newer export it is the case submit date (`CO_CaseSubmitDate`). So `date` does
  not mean the same thing in the two, and many documents share a date (often 1 April),
  so `--limit N` is not strictly the N most recent: ties are broken by spend ID.
- **`--limit N` counts documents, not cases.** Documents are taken newest first until
  `N` is reached, so a case can be cut part-way (`choose_documents`). It can also be
  limited to some departments, which is applied before the limit.
- **Two export layouts.** The older export (`spend-controls-raw-data/`, about weekly;
  the newest in prod is `DataExport_08032026052712.csv`, 8 March 2026) lists a case's
  files in `CO_CS_Files` and names it in `CO_CS_CaseName`. The newer one
  (`spend-controls-raw-data/gas/`, daily, 35 columns) uses `CO_I_Documents` and
  `CO_I_Name`. The key's date is day-month-year, so keys do not sort by date. The first
  run uses the 8 March file; later runs use the newest in `gas/`.
  The mapping accepts both. The trial of 10 documents is taken from `gas/`.
- **Every document a case lists gets a sidecar,** whatever its type.
- **Overwriting:** off by default, so a repeat run does not replace an existing sidecar;
  an `--overwrite` option replaces it.
- **Writing:** the command is run locally with prod credentials, and writes into the
  GATS bucket. The data owners have agreed to our adding sidecar files. This is an
  exception to "local runs write only locally", recorded in spec 3.5.

**Still to settle**

- **Dates of the documents.** The formats are known (see above), but 2.8% of the older
  export's documents and 13% of the newer one's have no date. In the older export a
  `1970` placeholder was found, and is left out. The dry run reports documents with no
  date, and unreadable dates apart from empty ones: check both after each new export.
  `date` for the older export is the spend start date, not a submit date; whether that
  is what users want to filter on is worth confirming with them.
- **The file list.** `CO_I_Documents` and `CO_CS_Files` use only commas (no `;`, `|` or
  newlines) in the two exports checked. A name can contain a comma, so the mapping joins
  a piece with no file extension to the pieces after it ("Business Case, v2.pdf"). On the
  8 March older export this took the names not in the bucket from 163 to 11, and on the
  19 November newer export from 40 to 0. A name with no extension, or one whose first
  piece looks like an extension (`Version 2.1, final.pdf`), would still be split wrongly.
- **File names against bucket keys.** The names a case lists are assumed to match keys
  under `files/`. The dry run counts the ones that do not ("not in the bucket"), and
  they are skipped. The 11 left in the older export are not in the bucket at all.
- **Documents with no label.** The bucket has about 15,900 documents and 10,778 old labels
  (all `.metadata.json`). The two default exports do not overlap and list 8,257 of the
  documents. 148 exports exist (55 older, 93 newer), but reading all of them adds only 396
  more, so the two defaults are enough. 2,597 documents have no export row and no old
  label. The PDF and Word ones (639) get a label with only `document_type`; the rest
  (1,958, mostly PowerPoint and Excel) wait for a step that reads those types (#85). Where
  better metadata for these could come from is #84. The old code merged
  `department_files/historic_cases_metadata.csv`, which is only in the dev bucket and was
  not readable from prod.
- **Overwriting the old labels loses information.** The old labels use `department`
  (ours is `department_name`), have no `date`, and many (23 of 40 sampled) have a
  `file_reference`, which `Sidecar` does not have (the knowledge-bases plan already drops
  it). The bucket has never had versioning enabled, so an overwrite cannot be undone.
  Decided, and built in 8c: it saves each label it replaces on the machine running it, before replacing it.
  Decided: every old label is replaced with the new format, from the export where there is
  one, from the case by spend ID, or fixed from its own content. `spend_id` stays a label key.
- **Bodies not in `PARENT_MAP`.** These are unrecognised in the two exports, and are
  written as given: the Charity Commission, the Prime Minister's Office (10 Downing
  Street), UK Shared Business Services, the National Infrastructure and Service
  Transformation Authority and the London Procurement Partnership. Bodies added with
  less certainty, which are worth checking: the Government Legal Department (Attorney
  General's Office), UK Export Finance (Department of Business and Trade), the National
  Cyber Security Centre (FCDO) and the National Protective Security Agency (Home Office).
- **Test data.** Rows whose submitter ends in `test` or `testing` (`GATS_test`,
  `00_Test`) are ignored and counted: 73 rows in the older export and 24 in the newer.
- **The export's location in prod.** Verified: the dry run reads the export and lists the
  bucket with prod credentials (the 8 March older export and the newest in `gas/`). Not
  verified: reading both through the cross-account role from dev. If that is denied, the
  command says it could not read from the bucket.

**What we know about the GATS data** (from `scripts/check_source_access.py`, October 2026)

- Documents: `s3://c-af-get-approval-spend-service-business-cases/files/`, in the prod
  account, 26,187 objects. By type: 10,778 `.json`, 7,477 `.docx`, 4,190 `.pdf`,
  1,731 `.pptx`, 1,688 `.xlsx`, and a few `.png`, `.doc` and `.eml`. The `.json` files
  are old sidecars written by the previous repo's script, and will be replaced.
  Our extractors only read PDF and Word, so other types are counted as
  unsupported and not recorded (see the step 10 plan).
- The cross-account role can read this bucket. A dev session can read it directly too,
  so its bucket policy allows the dev account.
- Metadata today: a copy of the export and the historic CSVs are in
  `c-af-get-approval-spend-service-business-cases-dev`, a bucket in the **dev**
  account. A dev session reads it directly, and the cross-account role is denied.
  Its `spend-controls-raw-data/` has three `DataExport_*.csv` files and
  `department_files/` has `historic_cases_metadata.csv`.
- Export columns that matter: `CO_SpendID` (the case ID), `CO_CS_Files` (the case's
  files), `CO_OrganisationSubmitter` (department or ALB), and the dates above.
  Departments go through `department_mapping.py`. There are reportedly cases with more
  than one source schema; look at real documents before writing the strategy.

## 3. Open PRs, branches and issues

**Open PRs.** #105 to #110, the stack described in 2.1. #53 (the chunking draft) is closed.
Merged: #104 (the plans for steps 11, 13 and 14, and the first version of this handover update).
Merged for step 12 (stacked, so `dev` has one squash commit): #100 (slice 1), #101 (slice 2), #103 (slice 4).
Merged for step 10: #93 (removes the first-build text pipeline), #91 (reading a source), #94 (the text stage and `dia pipeline text`; it replaces #92 and #89, which
were merged into the stack branches by mistake and reverted) and #90 (extractors: each table once, in reading
order).


**Empty source buckets.** The four sources that were dev-account buckets (SR25, SR21,
NAO, the DIA documents) now point at new, **empty** buckets of ours. Their KBs aren't
deployed, so nothing breaks, but the documents must be copied in before they are
(#64).

**#53, the chunking draft: replaced.** Its ADR (`docs/adr/0001-...`) and its extraction plan
(`docs/plans/graph-extraction-stage.md`, for steps 13 and 14) are now on `dev`, each with a note on what is
superseded. Its code was rewritten small as the chunk stage, and #53 is closed. Keep the `graph-chunking`
branch until steps 13 and 14 no longer need it for reference. The `graph-extraction-runner` branch is abandoned.

**Issues**

- #64: move the KB source buckets we own into this repo, and copy the documents in.
- #67: set a maximum run time for pipeline tasks. Tasks only stop when the container
  exits or someone stops them.
- #68: let stages use different task sizes. Extraction is mostly batching and is fine
  on a small task; the build step runs several batch workers and needs more CPU.
- #48 to #52: chunking and semantic splitting (cost, chunk size, Cohere embeddings). For step 12:
  semantic splitting embeds every sentence group, so one document means hundreds of embedding calls.
  In the old repo, with on-demand calls, 100 documents took up to an hour. It waits on the network,
  not the CPU, so a process pool would not help; the spec's answer is Bedrock batch jobs (padded to
  100 records), where the measure becomes how long a job takes to finish, and its ID is kept in the
  ledger. Bedrock calls through a role chain would hit the same one-hour cap as S3.

**Local branches.** Most are merged or abandoned history from the first build. Delete
what you don't need.

## 4. Open actions (not code)

- **Evaluate the extraction on a larger sample** (a future task, not blocking). The 25% filled share
  in `extractors/tables.py` (`MIN_FILLED_SHARE`) was chosen from 14 PDFs: try it on a few hundred, with
  a short list of documents read by eye, and tune it. In the same pass: compare other PDF parsers
  against pdfplumber on real tables and two-column pages, decide on OCR for scanned PDFs, and whether
  Word headers, footers, text boxes and nested tables matter. Record the numbers here.

- **`gds-idea-dia` cannot deploy to prod yet.** In `gds-idea-cdk-access`, add
  `"gds-idea-dia",` (no `@<repo-id>` suffix, matching its dev entry) to the list in
  `repositories_access_prod.tf`. That file controls who can assume `cdk-prod-deploy`;
  without it a merge to the `prod` branch fails at the AWS login. Prod changes need a
  reviewer from `@co-cddo/gds-idea-aws` or `@co-cddo/gds-idea-senior-ds`. The GATS
  sidecars are written by a local run with prod credentials, so this is not needed for
  them, but it is needed before CI can deploy to prod.
- **Confirm the prod location of the GATS metadata.** The prod GATS documents bucket
  is confirmed. Only the dev copy of the export has been read.
- **The agent must query current versions only.** Graph loads are versioned, and the
  agent doesn't yet filter to the current one. Coordinate with whoever owns the agent.
  Also move the agent onto `RuntimeConfig` in place of its hand-filled Secrets Manager
  endpoints, which can drift (raised on #65).
- **Data owners have agreed** that we add sidecar files to the GATS bucket (done).
- **Questions on testing and ownership** in spec section 6: how stages are tested, and
  who may run `--remote` in prod.
- **The load stage needs** an `aoss` permission on the task role (the OpenSearch data
  access policy names the account root as principal), Bedrock access for the Bedrock
  stages, and an OpenSearch check in preflight.
- **Use the new reader client everywhere a source is read** (section 2.7).
- **Choose how the trial picks its documents** (section 2.2), and run it as a task (section 2.3).
- **Drop the old `dia-ledger-{phase}` table** in an infra PR (section 2.7).
- **A post-deploy smoke test** that runs `dia pipeline preflight --remote` in dev and
  fails on a non-zero exit. The command supports it. The dev deploy role would need
  `ecs:RunTask` and `iam:PassRole`, and it needs its own `workflow_run` workflow,
  because `ci_cd_cdk_app.yml` belongs to `idea-app`.
- Run `idea-app update --dry-run` (adopted at 0.5.4; 0.6.0 is installed) and decide
  whether to update.
- Names still outside `dia.naming`: the agent's secret names (hardcoded to `-dev` in
  `agent/config.py`), the stack names in `scripts/neptune-tunnel.sh`, and the `phase`
  default in `clients/graph_rag_config.py`.
- Generic stack names such as `StorageStack` don't meet the CDK review standard. They
  are left alone, because renaming makes CloudFormation replace the resources.

## 5. How the repo works

- **Small, reviewable PRs.** One thing per PR, with tests, opened as a draft. Each PR
  removes the old code it replaces, rather than one large deletion at the end.
- **Stacked PRs and squash merges.** Merges to `dev` are squashes, so after the lower PR of a stack merges, its
  commits are not in `dev`'s history. Change the next PR's base to `dev` and merge `dev` into its branch (no
  force-push), or the PR shows the lower PR's commits again. The reverse also happens: merging an upper PR into
  the lower PR's branch (as #101 and #103 were) puts it inside the lower PR's squash commit, with no commit of
  its own on `dev`. Merge the lowest PR first, retarget the next to `dev`, and repeat.
- **Scope is GATS business cases first.** Other sources follow with the same approach.
- **AI review.** Add the `ai-review` label for an advisory review from
  `gds-idea-ai-reviewer[bot]`. It is non-blocking, and no label means no run and no
  cost. It does not re-run on a push, so remove and re-add the label. Its job shows
  green even when skipped (for example when the App isn't installed), so read the job
  log. It reviews the commit current when the label was added. Reply to its findings
  by item number: what was fixed, and what was left and why. It needs the `ai-review`
  job in `ci_pr_cdk_app.yml`, the org secrets `GDS_IDEA_AI_REVIEWER_APP_ID` and
  `GDS_IDEA_AI_REVIEWER_APP_PRIVATE_KEY`, and the `gds-idea-ai-reviewer` GitHub App
  installed on the repo.
- **`ci_pr_cdk_app.yml` is managed by `idea-app` but edited by hand,** and should stay
  that way. The template sets `run-version-check: true`, which fails here because the
  version comes from git tags (hatch-vcs) and `pyproject.toml` has no `version =`
  line. We also differ from the template in other ways: the trigger includes
  `reopened`, and the jobs skip on any `labeled` event (the template skips only for
  the `ai-review` label, so any other label re-runs all of CI). There is no `branches:`
  filter, so a PR stacked on another branch still gets build, lint, tests and the AI
  review. The CDK diff is skipped for those, because the catalogue's `ci_cdk_diff.yml`
  only supports `dev` and `prod` as targets. If you run `idea-app update`, don't use
  `--force` on that file. The other workflows are `idea-app`'s, except
  `ci_task_image_smoke_test.yml`, which is ours.
- **CI deploys on merge:** the `dev` branch to the dev account, `prod` to prod.
- **The CDK diff comment warns `TaskDefinition ... WILL_REPLACE`** whenever a PR
  touches `src/`, `task/` or `pyproject.toml`. The image hash is part of the task
  definition, so each change registers a new revision. That is expected. Old revisions
  stay in ECS and nothing is deleted.
- **To prove a CDK change renames nothing,** build every stack for dev and prod with
  a fake VPC (`ec2.Vpc.from_vpc_attributes`, as `tests/test_pipeline_task_stack.py`
  does), dump `Template.from_stack(...).to_json()` before and after, and compare the
  files byte for byte. Stacks that should be unchanged must be identical. A script
  wired the way `app.py` wires the stacks, ending in `app.synth()`, also catches
  dependency cycles.
- **Task image.** It has no Node, no CDK and only the `pipeline` extra, so a module
  that needs anything else works on a laptop and fails when a task starts. Add a
  module to `TASK_MODULES` in `task/smoke_test.py` when a task command starts to use
  it; CI and `tests/test_runtime_imports.py` check the list. The image still contains
  `aws-cdk-lib` (about 220MB) because `gds-idea-cdk-constructs` depends on it. It is
  never loaded. Making it an optional extra upstream would remove it, but is a
  breaking change for every app that builds stacks.
- **After a merge, or a change to `pyproject.toml` or `uv.lock`,** run `uv sync --all-extras`. A plain `uv run`
  can sync the environment without the extras, and the agent tests then fail to collect (`mcp`, `fastmcp`,
  `awswrangler` not found).
- **CLI tests.** typer colours its errors in GitHub Actions, which splits text with
  ANSI codes. Strip them before matching, as `tests/test_cli.py` does.
- **The `gds-idea` package index is `explicit = true`.** Only the packages named in
  `[tool.uv.sources]` come from it. Without this, uv asked it first for everything,
  including the build tools (`hatchling`, `hatch-vcs`) that `uv sync` fetches fresh
  each time to build `dia` itself, because they are not in `uv.lock`. The index is
  GitHub Pages, and its occasional 503 failed CI and the Dependabot runs. A package
  that should come from the index needs a `[tool.uv.sources]` entry. `package =
  false` (used by the app repos) is not an option here, because `dia` has to be
  installed to provide the `dia` command.

## 6. Key facts

**Infrastructure**

- Pipeline tasks run on the **shared GDS IDEA ECS cluster**, from the `ecs_arn` in
  `DeploymentConfig` (SSM `/gds-idea-ecs`). Step Functions is deferred.
- **Phase** comes from the AWS account (`DeploymentEnvironment`). Dev is
  `992382722318`, prod is `588077357019`.
- **Names:** `dia.naming.Names` builds every deployed name. `names("ledger")` gives
  `dia-ledger-dev`, and `names(Bucket.TEXT_EXTRACTED)` gives
  `gds-idea-dia-text-extracted-dev`. A plain string that matches a bucket is rejected,
  so a bucket can't silently get the resource pattern. In CDK use `config.names`. In
  the CLI use `dia.cli_helpers.current_names()`.
- **Dependencies are split into extras:** the core is what the CLI and naming need.
  `pipeline` is the document pipeline, `agent` is the agent and its report output,
  and `cdk` is for CDK. CI uses `uv sync --all-extras`.
- **Pipeline task stack** (`stacks/pipeline_task.py`): one Fargate task definition,
  2 vCPU and 8GB, built for x86_64 with `dia` as the entrypoint. The task role is
  `dia-pipeline-task-{phase}` with the account's `DenyUserPermissionsPolicy` boundary
  (it removes nothing). It can use the ledger, our pipeline buckets, Neptune (read,
  write and delete via query, and engine status), the runtime config parameter, and
  read the buckets of the graph sources. It has **no Bedrock or OpenSearch access
  yet**. Logs go to `/dia-task-{phase}` for 90 days (kept in prod, deleted with the
  stack in dev). Tasks use the shared VPC's private subnets, which have outbound
  access, with no public IP. Their security group is in `NetworkingStack`, and
  `NeptuneStack` allows it in on 8182.
- **Buckets of ours** are the `Bucket` enum. The storage stack creates all of them in
  both phases. The pipeline ones are text-extracted, graph-raw, graph-validated,
  batch and agent-reports. The KB ones are dbr-reports, sr25-bids, sr21-bids,
  nao-reports and reports. **Preflight checks a named list**
  (`dia.preflight.PREFLIGHT_BUCKETS`), so KB buckets are not on it and the task role
  has no access to them. A new pipeline bucket must be added to the list and needs a
  read grant in `stacks/pipeline_task.py` (a test checks this). S3 Vectors buckets
  don't belong in the enum.
- **Runtime config:** CDK writes the Neptune endpoint and port, the OpenSearch
  endpoint, the cluster, task definition, subnets, security group, log group and (in
  dev) the cross-account role as one JSON parameter, `dia-runtime-config-{phase}`.
  `dia.runtime_config.RuntimeConfig.load` reads it and fails fast. The task sets
  `DIA_RUNTIME_CONFIG` to its name; locally the name is built from `Names`. To add a
  value, add the field to `RuntimeConfig` and to the stack; unknown fields are
  rejected, so the two can't drift. The OpenSearch endpoint arrives as
  `https://<id>.aoss.eu-west-2.on.aws`, and the model strips the scheme.

**Cross-account role** `assume_role_for_development_account` (production account)

- It trusts the whole dev account with no conditions, and has `ReadOnlyAccess` plus
  Lake Formation, Bedrock knowledge base, Athena and S3 Tables policies. The dev task
  role only needs `sts:AssumeRole` on it, which the stack grants.
- It can read all of production, not just GATS. The S3 reader should narrow a session
  to the source's bucket and prefix with a session policy on `AssumeRole`.
- Assuming it from a role's credentials is role chaining, so sessions last **at most an hour**
  whatever the role's own maximum is. Checked in dev from a laptop (poweraccess): `DurationSeconds=7200`
  is refused ("exceeds the 1 hour session limit for roles assumed by role chaining"). A task's
  credentials are role credentials too, but that is not tested from a task. A long run needs
  refreshing credentials: `dia.sources.access.reader_client` does this, and narrows the session. A
  refresh calls STS again with the caller's own credentials, so a local run over an hour needs a
  profile that refreshes, not exported temporary keys. Preflight needs only a moment, so isn't affected.
- The narrowed session was checked in dev against the real bucket: it lists, heads and reads
  `files/`, and is denied listing `spend-controls-raw-data/`, the whole bucket and `list_buckets`.
  The documents use S3-managed encryption (`AES256`), so no `kms:Decrypt` is needed.
- It is **read-only**, and it **cannot read buckets in the dev account** (denied by
  the bucket's policy). Use it only for buckets with no dev equivalent.

**Sources** (`dia.sources.models`, `dia.sources.definitions`)

- `SOURCES` is the one table. Keys are snake_case and KB names derive from them. Each
  entry has a location, a document type, extra metadata keys, a `graph` flag and/or a
  `knowledge_base` block (`parsing_model`, `deployed`).
- A **location** is a `Bucket` member (ours: exists in dev and prod, we may write to
  it) or an `ExternalBucket` (another team's): the prod bucket plus exactly one of a
  dev bucket or `dev_via_cross_account=True`. Names are never derived or guessed.
  `resolve(location, environment)` gives the bucket, prefix, whether to read it
  through the role, and whether it is ours.
- GATS is the only external source. Only the two DBR KBs are `deployed=True`.
- `DocumentType` values match what the agent filters on (SR bids are `sr_bids_2025`
  and `sr_bids_2021`), and a test checks they agree. Each type's `id_field` is the
  identifying entity for graph extraction: Spend ID for business cases, Bid Name for
  SR bids, Contract ID for Contract Finder, Report Name for NAO and technology
  reports, Department Name for efficiency reports and DBR reports, and Readout Date
  for DBR letters. The KB-only types use placeholders; splitting `DocumentType` into
  plain values plus graph config is the cleaner fix, as its own PR.

**Remote running** (`src/dia/remote.py`; `cli.py` only wires it up)

- Later stage commands should reuse `_run_remote` in `cli.py` (launch, follow, exit
  code) and add their own confirmation and `--limit` rules. The confirmations in spec
  section 3.3 aren't built: the only remote command is read-only.
- Tasks run on Fargate with the subnets and security group from the runtime config.
  The command override goes on the container named `Pipeline`, whose entrypoint is
  `dia`. Log streams are `pipeline/Pipeline/<task-id>` in `/dia-task-{phase}`.
- `startedBy` is `dia-cli/<name>`, from the caller's role name up to its first hyphen
  (`david.gillespie-poweraccess` gives `dia-cli/david-gillespie`), or the whole role
  name if that part has no dot. It has no timestamp, because `list_tasks` can only
  filter by exact value and a per-run value would break `--mine`.
- The cluster is shared with web apps, so tasks are always listed by the task
  definition family `dia-pipeline-task-{phase}`. ECS forgets stopped tasks after about
  an hour; older runs are only in CloudWatch. A task ECS has been asked to stop shows
  as `STOPPING` (our label, not an ECS status).
- To launch tasks a developer's role needs `ecs:RunTask`, `iam:PassRole` on the task
  and execution roles, `ecs:DescribeTasks`/`ListTasks`/`StopTask`, `logs:GetLogEvents`
  and `ssm:GetParameter` on the runtime config. None of that is managed here. A dev
  poweraccess role has all of it; prod is unchecked.
- A stopped Neptune cluster looks like a connect timeout, and AWS starts it again
  after 7 days. Preflight says so.

**Other**

- **Local runs write only locally** (`./output/`). `--remote` is the only way to
  change real state, except `dia pipeline metadata --write`, which a local run with prod
  credentials uses to add sidecars to the GATS bucket (spec 3.5).
- **Commands.** Pipeline commands live under `dia pipeline`, the agent under `dia
  agent`. `extract-text` and the old `ledger` commands (`list`, `clear`, `clone`; `extract-text`
  tells you to use `clone`) are still at the top level and go with the text stage. The new ledger's commands
  are `dia pipeline ledger`. `dia agent status` is effectively the agent's own
  preflight.
- **Stages:** text, chunk, propositions, topics, validate, embed, load. Purge and prune
  are separate, and prune is deferred. Stages that call Bedrock are meant to use batch jobs,
  padded to Bedrock's 100-record minimum, except the chunk stage, which embeds on demand for now (#102).
- **Reference code for validate:** the old repo `gds-idea-assurance-knowledge-graphs`
  (`src/topic_reconciliation.py`, `src/post_processing.py`). Its reconciliation works
  per file.
- `retrieval_modes.py` in the agent filters on `document_type`, but nothing in the
  pipeline writes it yet.

## 7. Verified and unverified

**Verified by real runs in dev**

- The image builds and pulls, tasks start, logs are written, and the private subnets
  have outbound access.
- The task role reads the runtime config, the ledger table and the buckets.
- A task assumes the cross-account role and lists the GATS documents location.
- From a laptop in dev: role chaining caps the cross-account session at an hour, and a session
  policy narrows it to `files/` (see section 6).
- A task reaches Neptune on 8182, and `GetEngineStatus` works.
- CI builds the x86_64 image and deploys the stack on a merge to `dev`.
- Every `dia pipeline tasks` command, and `--remote --no-wait`.
- On a laptop against the real dev bucket and ledger: `dia pipeline text` (section 2). The narrowed session
  reads the documents and is denied everything else.

**Unverified**

- `dia pipeline text` as a task (section 2.3): the task role has never read GATS through the narrowed session
  or written the text-extracted bucket and ledger from a task.
- `source gats_business_cases` in preflight, after #78 (see section 1).
- `dia pipeline chunk` against real Bedrock and as a task, and `propositions` and `topics` against real Bedrock
  (sections 1 and 2.1a). Their `--estimate` constants are guesses.
- **Bedrock batch jobs, end to end.** Nothing has created one in this account. Unknown until the first real job
  (`scripts/check_batch_access.py`): whether Bedrock takes the `eu.` profile ID for a batch job, the output file
  layout `collect` reads, the input quotas, and `thinking: disabled` on Opus 5.
- **The task role's batch permissions** (`grant_bedrock_batch`). They follow AWS's documented actions and resources
  and are tested as policy text only. The first `--remote` batch run is the real test.
- The Neptune read, write and delete action names in `stacks/pipeline_task.py`
  (`ReadDataViaQuery`, `WriteDataViaQuery`, `DeleteDataViaQuery`). Only
  `GetEngineStatus` has run.
- Whether the account requires the `DenyUserPermissionsPolicy` boundary on new roles.
  It is harmless; removing it means deleting the `permissions_boundary()` calls.
- That the one-hour cap also applies to a task's role chain (seen from a laptop only).
- Whether the cross-account role can read the prod `spend-controls-raw-data/` folder.
  The extended check that would show it was designed but never run.

## 8. Upstream issues raised

- co-cddo/gds-idea-cdk-constructs-new#62: the library imported `aws_cdk` at module
  level, which needs Node and put about 420MB in the image. The import is now lazy
  (#64 there, released as 1.1.1), which fixes the crash but not the size.
- co-cddo/gds-idea-ai-reviewer#39: the `cdk-review` and `python-cleanliness` skills have
  invalid YAML frontmatter and are silently skipped.
- co-cddo/gds-idea-ai-reviewer#40: narrow the reviewer's token and the MCP tools it
  gives the model.
- co-cddo/gds-idea-app-kit#63: the `ci_pr_cdk_app.yml` template drops `reopened`,
  re-runs CI on any label, and probably fails the version check for hatch-vcs
  projects.

## 9. Useful commands

```bash
uv sync --all-extras
uv run pytest
uv run ruff check . && uv run ruff format --check .

uv run dia pipeline preflight                 # local checks (needs AWS credentials)
uv run dia pipeline preflight --remote        # the same, as a task in the cloud
uv run dia pipeline tasks --mine              # your recent tasks
uv run python scripts/check_source_access.py  # what each session can read, per source
```

Live AWS tests, and the Neptune tunnel, are described in the README.
