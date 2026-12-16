# Handover

This is the working handover for the DIA pipeline, written when David Gillespie
handed the work over to Aakash. It is for whoever picks the work up next, human or
agent. It goes stale quickly: **update it at the end of every PR**, and keep section
1 accurate above all.

The agreed design is in [`pipeline-spec.md`](pipeline-spec.md), and its section 7 is
the build plan. This file covers where things stand, what to do next, and the
facts that are not obvious from the code.

## 1. Where things stand

State when this was written, with `dev` at #88 (the pipeline ledger, step 9). Check `gh pr list` and
`git log origin/dev` before relying on it.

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
  per data source. The `dia-kb-arns` secret is not written from CDK and **nothing reads it any more** (the agent
  gets its KBs from the gateway), so the KB IDs are stack outputs only. Plan:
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
  `pipeline` extra) caps it below 1.40.62, and 2.x needs fastmcp 4, which graphrag-lexical-graph does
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
  the agent's use of the `dia-kb-arns` secret are removed; the agent uses `<name>___retrieve`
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

- **The text stage (`dia pipeline text`, step 10: the new code is #91, #92, #89 and the extractor fix #90;
  the deletions are a later PR).** Built and tested with fake S3, a local ledger and the real task
  image's import check, and **run locally against the real dev bucket and ledger** (see "The first
  real run" in the step 10 plan). Not yet run as a task: `--remote` uses the deployed image, so it
  needs these merged and deployed first. The new code is `dia.sources.document_listing` (one listing
  gives versions, which documents have a label, and a count of the files no extractor reads),
  `dia.sources.access`
  (`reader_client`: refreshing credentials narrowed by a session policy; checked in dev, section 6),
  `dia.extractors.content_type_for` (extension to MIME type, `None` if unsupported),
  `dia.pipeline.text_stage` (`run_text_stage`, `TextRunSummary`) and the command in
  `cli.py`. `dia.sources.sidecar.label_metadata` turns a label into the output's `metadata`.
  `dia.sources.sidecar.is_document_key` is now public and shared with the metadata dry run.
  The outcomes of each document, the output shape and the options are as the plan below describes,
  with these details: a run is `list` then `pending` then read the labels of the pending PDF and Word
  files that have one, then `choose_documents`, then 4 threads extract and write, and the ledger is
  saved every 100 documents. Failed means the extractor raised or the text was empty. An S3 error
  or a failed write stops the run and records nothing for the document. The command exits 0 when the
  run finishes, even if some documents failed (they are listed, and `ledger list --failed` shows
  them); it exits 1 when the run stops. `--remote` confirms first (dev without `--limit`, and
  always in prod, where the warning also says so when there is no `--limit`; `--yes` skips) and starts the same command in a task without `--remote` and
  `--yes`; the task knows it is remote from `running_in_ecs_task()`, and `--ignore-ledger` is
  refused in a task. The text stage is GATS only for now (`SOURCE_NAME`). The task image imports the
  new modules (`TASK_MODULES`, including `dia.extractors`, which proves `pdfplumber` and `python-docx`
  are in the image). **Not done yet:** the deletions listed in the plan (a later PR), and a real run as a task.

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

**Not started:** every stage after the text stage.

**Old code still in the repo.** The rest of `src/dia` is the first build: `extract-text`
and its runner, `sources/known.py`, `DataSource`, the `metadata` package, the old
ledger and its CLI, writers, filters, and the agent. Only the old text stage ever ran
(see `docs/extract-text.md`). It is disposable: each PR removes what it replaces.

## 2. What to do next

Follow section 7 of the spec. In short, the order is:

1. **Metadata model and sidecar format.** Done (`dia.sources.sidecar`).
2. **The GATS metadata step.** Done: the mapping, the dry run and the writing. The labels
   are in the prod bucket (see section 1).
3. **The minimal ledger.** Built (`dia.pipeline_ledger`), with `open_ledger` and the `dia pipeline ledger`
   commands. The legacy import has been run in dev.
4. **S3 reader and the text stage** (`dia pipeline text`), which delete `known.py`, `DataSource`,
   `extract-text` and the old metadata package. **The new code is built (#91, #92, #89, #90); next
   are a real run in dev (`--limit 3` locally, then `--remote --limit 10`) and the deletions PR. The plan is below.**
5. **Chunk, propositions, topics, validate, embed, load**, then check the result with
   the agent.

Then harden the ledger and CLI, and scale up to all of GATS and the other sources.

### Plan for step 10: the S3 reader and the text stage

Reviewed against the code and settled in a design session. The new code is built (#91, #92, #89, #90), as
described in section 1; the deletions PR is not. Before starting: run `gh pr list` and
`git log origin/dev`.

The legacy ledger import (section 1) has been run in dev: 5,888 documents are already done for the
text stage. Without it a run would redo them, and every later stage would load them again and pay
Bedrock for them again. It is dev only, so prod starts empty.

**The first real run (local, dev, 4 December 2026).** `uv run dia pipeline text --limit 3`, then
`--limit 40`, with the real bucket (through the narrowed role) and a copy of the real ledger, writing
only to `./output/`. Both finished with no failures. The listing found 12,199 PDF and Word files,
5,888 already done, 110 with no label, 0 labels that do not parse, and 3,877 files no extractor reads
(1,790 pptx, 1,745 xlsx, 92 png, 85 eml, 81 doc). Reading about 6,300 labels, listing and copying the
ledger took about 40 seconds. Forty documents took about 15 seconds more, about 0.4 seconds each
(about 0.5 s of CPU each, on a 12-core laptop with 4 threads): the full 6,300 to do would be about
45 minutes here, probably longer on a task's 2 vCPU. Two things to know:
- **`--limit` picks the newest label dates, and those are in the future.** The newest dates are
  2027-09 (an older-export spend start date, as the metadata notes say). The three outputs of
  `--limit 3` are three uploads of the same case (`COSC-00437`, the same 39,089 characters), and
  the 40 span only 8 spend IDs. So "the latest 10" for the trial is about 1 to 3 cases, not 10. Decide
  how to pick the trial's documents (by newer-export date, by spreading over cases, or by name) before
  the `--remote --limit 10` run. This is the open question from section 2 on what "latest" means.
- The extracted text of that case began with a table that held an email client's toolbar text
  (`--- Page 1 Tables --- | Outlook Search | ...`), and the extractors wrote every table's text
  twice. Both are fixed by #90 (see section 1). Outputs made
  before that fix are not redone by the ledger (it does not record the code version as a reason to
  redo), so merge the fix **before** the first `--remote` run.

**What it does.** For GATS, list the documents bucket, read the label of each PDF and Word file,
extract its text, and write one output JSON per document. A document is recorded as done in the
ledger only after its output is written (the order rule in section 1).

1. **List** `files/` once, with each object's `LastModified`. The version is
   `document_version(LastModified)`. From the same pass, collect which `.metadata.json` keys exist.
   `gats_sidecars.list_bucket_keys` returns keys only, and `list_versions` in
   `scripts/import_legacy_ledger.py` is a one-time script that gets deleted, so the reader needs its
   own lister.
2. **Classify by extension, with no reads.** `.pdf` and `.docx` are supported. Anything else
   (pptx, xlsx, png, doc, eml) is **unsupported: counted, not recorded.** It costs nothing to look at
   again, so no ledger status is added, and a file becomes pending on its own when #85 adds its
   type. The run summary prints one count by extension, not a line per file. This is checked before
   the label, so an unsupported file with no label is not reported as "no label".
3. **Skip what is done** with `pending(versions, ledger.records(...), retry_failed=...)`. The ledger
   comes from `open_ledger(source, Stage.TEXT, names=..., remote=..., ignore_ledger=...)`, which
   already gives the real table for a remote run and a local copy for a local one.
4. **Choose the documents.** `--departments` and `--limit` need the labels, so read the labels of the
   pending PDF and Word files that have one, then choose newest first by label `date` as
   `choose_documents` does. The date is only in the label, so the labels of all pending candidates
   are read even with `--limit` (about 10,000 on a first run). **A limited run extracts and records
   only the documents it chose**, so a trial of 10 writes 10 records. `--limit N` counts documents attempted, not
   documents that succeeded. A run without `--limit` handles every pending document.
5. **Labels.** Read only labels known to exist from the listing: `read_labels` raises on a missing
   key and would lose the whole batch. It reads 8 at a time by default (16 is the writer's setting).
   A PDF or Word file with **no label**, or a label that **does not parse** (`from_json` raises
   `SidecarError`, for example an old-format label with `department`), is logged and counted
   (`no_label`, `bad_label`) and **not recorded**, so fixing the label is enough for the next run.
   The old labels have never been checked against `Sidecar`.
6. **Extract.** `get_extractor` takes a MIME type, not an extension, and the mapping lives in
   `sources/s3.py`, which is deleted. Move it into `extractors/` as a small function from key to MIME
   type (`None` for unsupported). The output's `content_type` uses the same value.
   - Text that is empty after stripping: **failed**, "no text extracted" (a scanned PDF). It shows in
     `ledger list --failed` and can be retried once there is OCR.
   - Any other exception: failed, with the error. Skipped until the document changes or `--retry-failed`.
7. **Write the output.** Local: `./output/text-extracted/{source}/{document_key}.json`, the same
   layout as the bucket, kept apart from `./output/ledger/` and `./output/metadata/` (which holds the
   only copy of the old labels). Remote: `Bucket.TEXT_EXTRACTED` at `{source}/{document_key}.json`,
   for example `gats_business_cases/files/HMRC case.pdf.json`. This does not collide with the old
   outputs, which used `gats-business-cases/`.
8. **Then record it as done,** in batches of 100, so a stopped run loses at most one batch.
   `DynamoLedger.record` sends 25 at a time without a transaction, so a crash can leave part of a
   batch recorded. That is safe, because those outputs are already written.

**Output.** Keep the `TextExtractionOutput` shape (`dia.pipeline.models`): the graph adapter and source
read it, and chunking (step 12) comes next. `to_document` is in `pipeline/graph_extraction_adapter.py`,
not in `models.py`; it leaves `metadata` visible to the LLM and hides the bookkeeping keys.
- `metadata` is the label's fields, `sidecar.model_dump(mode="json", exclude_none=True)`, so a missing
  field is left out and never `null` (as in the label file).
- `date` is **ISO** (`2026-11-24`), set from `sidecar.date.isoformat()`, because the label's number
  `20261124` reads worse to an LLM. A plain `model_dump()` holds a `datetime.date`, which
  `json.dumps` in both writers cannot write, so test with the real writers, with and without a date.
- `version` changes from the old S3 ETag to `document_version`. Old outputs are disposable.
- The writers (`writers/`) return no location, so the stage builds `output_location` itself. Reuse
  them, or replace them with something smaller.

**The command.** `dia pipeline text [--limit N] [--departments "A,B"] [--ignore-ledger]
[--retry-failed] [--remote] [--yes]`.
- A **local** run reads the real bucket with your credentials and writes only to `./output/`. It
  never asks.
- With **`--remote`** the CLI confirms, then starts a task with `_run_remote` and follows it. The
  task runs the same command without `--remote` and `--yes`, and knows it is remote from
  `dia.preflight.running_in_ecs_task()`, so it uses the real ledger and bucket. It never prompts.
- **Confirmations (spec 3.3) are first built here, for `--remote` only.** Dev, no `--limit`: warn and
  ask, default no. Prod: every `--remote` run asks. `--yes` skips. Read-only commands never ask.
  There is no shared helper yet (`cli.py` uses inline `typer.confirm`), so write one.
- `dia.cli` is already in `TASK_MODULES`, but the CLI imports inside each command, so add the new
  stage and reader modules explicitly (and `dia.pipeline_ledger`, for clarity). `pdfplumber` and
  `python-docx` are in the `pipeline` extra, so the image can run the extractors.

**The reader's credentials.** Prod reads the bucket directly with the task role: no role, no session
policy. Dev reads it through the cross-account role (`RuntimeConfig.cross_account_role_arn`).
`preflight.source_s3_client` calls `assume_role` once, with no policy and static keys, so after an
hour every call fails with `ExpiredToken`. **Built** (`dia.sources.access`): `reader_client(location,
role_arn, sts_client, session_name=, config=)` returns a plain client for a direct location, and for
a cross-account one a client whose credentials refresh themselves (botocore `RefreshableCredentials`
on a botocore session, through its private `_credentials`) and are narrowed by a session policy.
The policy allows only `s3:GetObject` on `<bucket>/files/*` and `s3:ListBucket` on the bucket with an
`s3:prefix` condition of `files/*`, built from the resolved location (348 characters; AWS allows
2,048). Tested with a fake STS client, and checked against the real bucket in dev (section 6).

The task role already has read and write on `TEXT_EXTRACTED` and the pipeline ledger, and
`sts:AssumeRole` on the role in dev, so no CDK change should be needed. Existing tests count the
writable buckets without naming them, and use a placeholder source bucket for prod: add tests that
name `TEXT_EXTRACTED` and check the real GATS bucket.

**What it deletes.** Counted with `wc -l`: about 1,780 lines of source, 2,990 of tests, and 231 of
docs, about 5,000 in all, against about 900 added.

| Delete | About |
|---|---|
| `src/dia/ledger/` (412), and `dia ledger list`, `clear`, `clone` in `cli.py` (`cli.py:56-171`, 116) | 530 |
| `src/dia/metadata/` | 397 |
| `sources/known.py`, `sources/protocol.py`, `sources/s3.py`, `DataSource` and `DocumentReference` in `types.py` | 158 |
| `src/dia/filters/` | 45 |
| `pipeline/text_extraction.py` and `pipeline/logging.py` | 303 |
| `extract-text` and its helpers in `cli.py` (`cli.py:671-857`) | 187 |
| Tests: `test_ledger*.py`, `test_metadata_*.py`, `test_filters.py`, `test_text_extraction*.py`, **`test_s3_document_source.py`** (198), the ledger and `extract-text` sections of `test_cli.py` (about 670), and parts of `test_pipeline_models.py` | about 2,990 |
| `docs/extract-text.md` (231), and the `extract-text` lines in `README.md` (16, 124; the first links to the deleted doc) | 231 |

**Edit, not just delete.** Both package `__init__.py` files import modules that are deleted, and every
import under the package runs them first:
- `src/dia/pipeline/__init__.py` imports `text_extraction`. Without the edit, `dia.pipeline.models`
  (used by the graph adapter, the graph source and the new stage) fails to import.
- `src/dia/sources/__init__.py` imports `known`, `protocol` and `s3`. Without the edit, everything
  under `dia.sources` fails to import: `sidecar`, `definitions`, `gats_sidecars`, preflight, the CDK
  stacks and the task image's smoke test. Reduce both to a docstring.

**Dead code left behind, to remove in the same PR:** `TextExtractionConfig` (`config.py:59-68`) and its
tests (`test_config.py:113-142`), and the `extract-text` mentions in `task/Dockerfile:62` and the
comment at `pyproject.toml:43`. The old `dia-ledger-{phase}` table and its grant
(`stacks/pipeline_task.py:196`, `test_task_role_can_use_the_ledger`) stay until an infra PR, since
deleting a table is destructive.

**Keep:** `extractors/` (reused; it imports only `pdfplumber` and `python-docx`, plus a comment about
"the runner" at `pdf.py:38-40` to reword), `pipeline/models.py`, `dia.config` (`document_types.py`
imports `ChunkingConfig`), `writers/` (see above), `graph_extraction_*` (step 12).

**Order, each commit keeping the tests passing, as two PRs.**
1. **New code (about +900):** the reader (lister with versions, labels, the extension mapping,
   refreshing narrowed credentials); the stage, with injected clients and moto tests; the command,
   with the confirmations and `TASK_MODULES`; the handover and spec.
2. **Deletions (about -5,000):** the modules, the `__init__` edits, the tests, the dead config, the
   docs.

**Decided**
- No `skipped` ledger status: unsupported types are counted and not recorded (above). The spec's
  step 10 says the same.
- A label that is missing or does not parse is not recorded. Empty text is failed.
- `date` in the output is ISO, and absent fields are left out.
- **A label corrected after a text run does not re-run the text stage.** The version is the
  document's `LastModified`, and the label is a separate object. Putting the label's time in the
  version would not work: step 8c rewrote every label on 26 November, so every version would change
  and all ~5,900 legacy-import documents would be redone by every stage, including Bedrock. A
  corrected label reaches the output only after a re-run with `--ignore-ledger` (local) or when the
  document changes. If it is needed, store the label's ETag in the record and add a "labels changed"
  check. Labels are rarely corrected now step 8 is done.
- `--limit` and `--departments` choose from PDF and Word files, and a limited run touches only what
  it chose. Confirmations apply to `--remote` only. Two PRs.
- **The first run:** dev, remote, `--limit 10`: the 10 newest GATS cases by label date that are not
  already in the ledger.

**Known limits**
- **Run time.** Extraction is CPU-bound, so the stage's 4 threads only overlap the downloads and
  writes (the GIL; on the test fixture, 2 and 4 threads were no faster than 1). From a run of the old
  code, 250 documents took about 4 minutes, so about 1 second a document: a full run over about
  11,600 PDF and Word files is about 3 hours, and nothing stops a document that hangs (#67). Not
  measured with this stage: about 0.4 s a document on a laptop (see "The first real run"), which is
  about 45 minutes for the 6,300 documents to do, not 3 hours. Not yet measured on a task. Deferred: a process pool
  (about 2x on 2 vCPU) and a time limit per document. The slow part of the old pipeline was the
  semantic chunking, not the text: about an hour for 100 documents, with on-demand Bedrock
  embeddings, in `gds-idea-assurance-knowledge-graphs`. That belongs to step 12 (see section 3).
- **Prod starts empty.** The legacy import is dev only, so the first prod text run does about 15,900
  documents (about 11,600 PDF and Word) and asks first. Plan it.
- **No in-progress lock** (spec 3.6). Two runs at once duplicate work. Nothing is corrupted: the
  writes are the same and the record keys match.

**Check when it is built:** a stage test that records done only after the output is written (a
failing write must leave no record); `--ignore-ledger` refused on a remote run (`open_ledger`
already raises); a PDF with no label, and one with a bad label, are not recorded; an unsupported file
is counted and not recorded, with or without a label; empty text is failed; a limited run records
only the chosen documents; the confirmations; the credentials refresh and the session policy; the
real run's counts recorded here afterwards.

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

**Empty source buckets.** The four sources that were dev-account buckets (SR25, SR21,
NAO, the DIA documents) now point at new, **empty** buckets of ours. Their KBs aren't
deployed, so nothing breaks, but the documents must be copied in before they are
(#64).

**#53, the chunking draft.** About 3,500 lines, untouched since September. The design
is on the `graph-chunking` branch: `docs/adr/0001-lower-level-graphrag-toolkit-usage.md`
and `docs/plans/graph-extraction-stage.md`. The ADR says to drive the toolkit's batch
extractors directly and persist chunks. The plan lists open questions, mainly where
batch job state lives. Use it as the reference when you reach the chunk stage; the
code is better rewritten small than merged as it is. Whether to split it up or close
it is your call. The `graph-extraction-runner` branch is abandoned.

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
- **Use the new reader client everywhere a source is read.** `dia.sources.access.reader_client` gives
  refreshing, narrowed credentials. `preflight.source_s3_client` still assumes the role once, with no
  policy, and the metadata command and the legacy import script use it. Those runs are short, so it
  was left alone; move them over, and delete `source_s3_client`, in a later PR.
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
  are separate, and prune is deferred. Stages that call Bedrock always use batch jobs,
  padded to Bedrock's 100-record minimum.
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

**Unverified**

- `source gats_business_cases` in preflight, after #78 (see section 1).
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
