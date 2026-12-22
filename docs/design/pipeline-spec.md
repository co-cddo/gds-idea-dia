# DIA pipeline: specification

Status: agreed in outline, reviewed by Aakash on #61. The build plan in
section 7 is the agreed order of work, in small reviewable PRs, and shows what
has been built so far. Update this document as decisions change.

## 1. Purpose

Turn UK government documents into a knowledge graph in Neptune and OpenSearch
that the DIA agent can query. The documents are business cases and spending
review (SR) bids now, and contracts, NAO reports and others later.

The first goal is to get **GATS business cases** all the way into the graph.
SR bids 2025 and the other sources follow, using the same approach.

## 2. Requirements

1. **It works in dev and prod.** The same code runs in both. Prod uses real
   data. Dev may read the same real data, or a dev copy of a source.
2. **It works in stages.** Each stage saves its output to S3 and records its
   progress in a ledger. Any stage can be re-run on its own.
3. **New data flows all the way through.** Any source can receive new or
   changed documents. There must be a way to take them from the source all the
   way into the graph.
4. **It runs in the cloud.** Long-running work must not depend on someone's
   laptop or credentials lasting for the whole run.
5. **It uses batching wherever possible,** to keep cost down and throughput up.
6. **It is safe to try things.** You can rehearse any stage locally to see what
   it would do, without changing anything real.
7. **Adding a source is easy.** Adding a new kind of document doesn't need to be
   easy, but it must be well documented.
8. **It is visible.** You can see what a run did, what failed and why, and
   where any document has reached.
9. **The graph stays correct.** Queries see the current version of each
   document, and bad data can be removed.
10. **Expensive mistakes are hard to make.** Costly or destructive actions are
    explicit and confirmed.
11. **The current code is disposable.** It is work in progress that nobody uses
    yet, so it can be redesigned freely.

## 3. Design decisions

### 3.1 Stages

| # | Stage | What it does | Batching |
|---|---|---|---|
| 1 | text | Read source documents, extract text, attach metadata | Bulk S3 reads and writes |
| 2 | chunk | Split text into chunks | On-demand embeddings for now (#102 covers batch) |
| 3 | propositions | The LLM breaks chunks into simple statements | Bedrock batch inference |
| 4 | topics | The LLM extracts topics, entities and relationships | Bedrock batch inference |
| 5 | validate | Clean each document's graph: classifications, noise, entity references, metadata types | None (pure Python) |
| 6 | embed | Embed graph items for vector search | Bedrock batch embeddings |
| 7 | load | Write to Neptune and OpenSearch, as a new version of the document | Bulk writes |

These are separate steps, run on demand:

- **purge** removes documents' data from the graph, by source or by document.
- **prune** removes old graph versions. How it works is deferred.

Each stage reads only the previous stage's output and writes its own.
Propositions and topics are separate stages, so a failure in topics doesn't
mean paying for propositions again. Validate is separate, so cleaning rules can
change and be re-applied without new LLM spend. Embed and load are separate, so
embeddings can be batched and a failed load doesn't pay for them again.

The toolkit's extract function currently runs propositions and topics
together. We need to split them out by driving its batch extractor classes
directly, as ADR 0001 on the `graph-chunking` branch already plans.

**Batching rule:** stages that call Bedrock use batch jobs, except the chunk stage, which embeds on demand until #102 is looked at. Bedrock needs
at least 100 records per job, so a smaller job is padded up to 100 with minimal
filler records, and the filler results are discarded. The run summary and the
cost estimate show how many records were padding.

**Batch stages submit and exit.** A job can take more than a day, so a `--remote` run of
propositions or topics collects the results of jobs already submitted, submits new ones,
and exits. Running it again collects the rest. See `docs/plans/extraction-stages.md`.

### 3.2 Where things run

- **Remote** (`--remote`): the stage runs as an ECS Fargate task on the shared
  GDS IDEA ECS cluster (the `ecs_arn` from `DeploymentConfig`), under an IAM
  role. It reads and writes the real S3 buckets, ledger
  and graph. This is the only way to change real state.
- **Local** (the default): the stage runs on your laptop. It reads real data but
  writes only to `./output/`. It is for rehearsing and debugging.
  - **Ledger:** a local run takes a copy of the real ledger for that source and
    stage. `--ignore-ledger` starts from a blank one instead.
  - **Input:** you choose with a flag whether a local stage reads its input
    from local output or from the real S3 output.
  - **Model calls:** a local run of a stage that calls Bedrock uses on-demand
    calls on a small sample, because batch jobs need S3.
  - **Load:** a local load reports what it would write.
- **Orchestration:** we start tasks from the CLI and orchestrate stages
  ourselves. Step Functions is deferred.
- **Runtime configuration:** CDK writes one JSON parameter per environment to
  SSM Parameter Store, named by `Names` (`dia-runtime-config-{phase}`). It holds
  what the runtime needs to know about the deployed infrastructure: the Neptune
  endpoint and port, the OpenSearch endpoint, the ECS cluster, the task
  definition, the subnets, the security group, the log group and, in dev, the
  cross-account role. Tasks and laptops read it the same way,
  through one validated model (`dia.runtime_config.RuntimeConfig`) that stops
  straight away with a clear message if the parameter is missing or invalid. The
  task definition sets `DIA_RUNTIME_CONFIG` to the parameter's name, so the
  dependency is visible on the task. When the variable is not set, as on a
  laptop, the name is built from `Names`. The agent still reads its endpoints
  from Secrets Manager.

### 3.3 CLI behaviour

- Pipeline commands live under `dia pipeline`: one per stage, plus `status`,
  `tasks`, `sources check` and `preflight`. The agent stays under `dia agent`,
  so the two can each have commands of the same name.
- `dia pipeline preflight` is read-only and checks what the place it runs needs:
  - Everywhere: the account and phase, the runtime config, the ledger table,
    our buckets, and read access to the source data (through the cross-account
    role in dev).
  - Inside an ECS task only: Neptune. Only tasks reach Neptune, from inside the
    VPC, so a local run never checks it.

  It exits with an error if any check fails, and it is the first command run as
  a task.
- Stages that call Bedrock have a **cost estimate** option, which reports the
  expected number of records (including padding) and the estimated cost without
  running anything.
- Common flags: `--remote`, `--limit`, `--departments`, `--ignore-ledger`,
  `--retry-failed`, a flag to include documents marked stale, and `--yes`.
- **Commands that change state:**
  - **Dev:** running without `--limit` warns and asks for confirmation,
    defaulting to no.
  - **Prod:** every `--remote` run asks for confirmation.
- Read-only commands such as `preflight` never ask, locally or with `--remote`.
- `--yes` skips confirmation prompts.

### 3.4 Sources

- There are **two pipelines**: the graph pipeline (the stages above) and Bedrock
  knowledge bases. They complement each other and are separate. Every dataset is
  **declared once**, in `dia.sources.definitions`, whichever pipeline it feeds: its
  location, its document type, and a `graph` flag and/or a knowledge base block.
- A location is one of our buckets (a `Bucket` member, in both phases) or an
  external bucket with every name written out (see section 3.5).
- **Metadata is its own step**, separate from both pipelines. It writes a
  `<document>.metadata.json` sidecar in Bedrock's format next to every document. The
  KB reads the sidecar as it is. The graph's text stage reads it and adds its fields
  to the extracted text; a document with no sidecar is skipped and logged. One typed
  model (`dia.sources.sidecar.Sidecar`) holds the field names, matching the keys the
  KBs use.
- A graph source is defined in Python. Each definition chooses three parts, and each
  part is a protocol:
  - a **reader**, which lists documents, gives each one a stable key and a
    version, and returns its content;
  - a **metadata strategy**, which attaches metadata to each document;
  - a **document type**, which decides prompts, entity classifications, ID
    field and chunking.
- **Readers:** files in S3 now; CSV rows (one row per document) later.
- **CSV sources** must name exactly one ID column. Its values must be present,
  unique across all of the source's files, and stable over time.
  - This is checked when the definition loads, on `sources check`, and on every
    read.
  - A comparison with the ledger warns when IDs change wholesale.
- **Metadata:** every source shares the common keys (department, ALB, document type,
  report type, date), plus keys specific to a source. Each key is a field of
  `Sidecar`, and a source declares which it may use. There is no free-form `extra`
  dictionary. This is our *output* shape. Source documents need not follow it: each
  source's metadata strategy maps that source's own schema into it, so sources whose
  files or exports have different layouts (including different generations of GATS
  business cases) can coexist.
- **Adding a source:**
  1. Write the definition.
  2. Run `dia sources check`.
  3. Run a small trial with `--limit`.
  4. Run the full source.
- **Adding a document type:** implement the protocol, following a written guide.

### 3.5 Source locations and environments

- A source's documents are in **one of our buckets** or in **an external
  bucket** that another team owns. Ours are `Bucket` members: they exist in both
  phases, named by `Names`, and we may write to them. An external bucket gives the
  prod bucket and either a dev bucket or a flag that dev reads the prod bucket
  through the shared cross-account role (`assume_role_for_development_account`).
  Names are never derived or guessed.
- **Prod** reads its bucket directly. **Dev** reads its own bucket, or the prod
  bucket through the cross-account role.
- The graph pipeline reads source buckets and never writes to them, except for
  metadata sidecars. Sidecars are written in every bucket, including external
  ones such as GATS, but only by a phase that can write there: a dev run cannot
  write to a prod bucket it reads through the role, so it refuses. This is the one
  exception to "a local run writes only to `./output/`": `dia pipeline metadata --write`,
  run locally with production credentials, writes sidecars into the GATS bucket, after a
  confirmation. All other writes go to the current phase's own buckets, ledger and graph.
- It is accepted that real data will exist in dev and on laptops.
- Our buckets, tables and other resources are named by phase from one place,
  shared by the CDK and the runtime code.

### 3.6 Ledger

The ledger must answer:

1. Is document X done for stage S, at its current version?
2. What is pending for a source and stage?
3. What failed, and why?
4. What settings produced this output?
5. Which batch job is document X in?
6. Which version of document X is in the graph?
7. Is this source and stage already being run?
8. Has a document disappeared from its source?

If a run finds the same source and stage already in progress, it **fails
straight away** with a message saying so. It does not wait: a person can wait
and re-run, and queuing can be added with Step Functions later.

How it behaves:

- **New or changed documents** are pending automatically, at every stage after
  the change.
- **A change to a stage's settings**, such as the prompt, marks the affected
  documents stale. They are shown in `dia status`, and re-run only when you ask.
- **Removed documents** are recorded. They stay in the graph until purged
  explicitly.
- It is stored in the DynamoDB table `dia-pipeline-ledger-{phase}`: partition key
  `source#stage`, sort key `document_key#version`, so one query gives a stage's records
  for a source. A document's version is its S3 `LastModified`. A stage records a
  document as done only after its output is written, so a run that stops leaves no
  record and the document is done again, never skipped.
- A batch stage records a document as **submitted** when Bedrock has accepted its job,
  with the job ARN and the manifest key. This answers question 5 above. A submitted
  document is not pending. The next run collects the job's results, then records the
  document `done`, or clears the record if the job failed or expired.

### 3.7 Failures

- Transient errors, such as throttling, timeouts and network errors, are retried
  within the run.
- A document that still fails is marked **failed** along with its error, and
  later runs skip it.
- A failed document becomes pending again only when its source file changes, or
  a run uses `--retry-failed`.
- A batch job that fails or expires is resubmitted by the batch handling
  itself.
- `document_type` values are the `DocumentType` values, which match what the
  agent's retrieval modes filter on. SR bids are `sr_bids_2025` and
  `sr_bids_2021`.

### 3.8 Graph updates

- Loads are **versioned**, using graphrag-toolkit's built-in versioning. A
  re-loaded document supersedes its previous version, and the old version is
  kept.
- **Purge** uses the toolkit's `delete_sources`. It only removes shared
  entities once nothing else uses them.
- **Prune** is a separate step, deferred.
- **The agent must be changed** to query current versions only. It doesn't do
  this today.

### 3.9 Logging and status

- We use **Powertools** Logger and Metrics.
- **Remote** runs log JSON to CloudWatch. **Local** runs print readable lines to
  the console and write JSON to `./logs/`.
- Every log line carries `run_id`, `phase`, `stage`, `source`, `doc_key`,
  `event`, `outcome`, `duration_ms`, `error_type` and `code_version`.
- Metrics (processed, failed and skipped per stage and source) are CloudWatch metric
  filters on the task's log group, counting each document's outcome line. Powertools
  Metrics is not used: it writes EMF to stdout, which the `awslogs` driver does not turn
  into metrics.
- This is built after the propositions and topics stages (`docs/plans/observability.md`).
- Each stage run writes a summary file alongside its output: counts, failures,
  timings and settings.
- `dia status` reports, from the ledger, where documents have reached.
- Alerts are deferred.

## 4. Deferred

- Step Functions orchestration
- Prune design
- Alerts and dashboards
- The CSV reader, and the contracts, SR21 and NAO/GMPP sources

## 5. Open actions

- Confirm that the cross-account role can read the SR25 locations and the GATS
  metadata. It trusts the whole dev account and has `ReadOnlyAccess`, so GATS
  documents should work.
- Confirm the prod locations for GATS metadata and SR25 documents. The current
  names end in `-dev`.
- Agree the change to the agent (current versions only) with whoever owns the
  agent, and move it onto the runtime config (section 3.2) in place of its
  hand-filled Secrets Manager endpoints.
- Give the repository prod deploy access: it is in `repositories_access_dev.tf`
  but not `repositories_access_prod.tf` in `gds-idea-cdk-access`.

## 6. Questions for reviewers

Settled in review of #61:

- **Batch minimum:** always batch, and pad to 100 records (section 3.1).
- **Concurrency:** fail immediately if a run is in progress (section 3.6).
- **Cost:** add a cost estimate option (section 3.3).

Still open:

- **Testing:** how should stages be tested? Unit tests, plus a small end-to-end
  run in dev?
- **Permissions and ownership:** who may run `--remote` in prod, and who owns
  the pipeline day to day?

## 7. Build plan

Scope is **GATS business cases first**. Each PR is small and reviewable, is
opened as a draft, and removes the old code it replaces. Remote running comes
as early as possible so every later stage is built to run as a task. Tick each
PR off and add its link as it is raised.

### Milestone A: remote running

- [x] 1. Spec update, this build plan and the handover (docs only) (#62)
- [x] 2. Naming: one module of phase-based names, used by both the CDK config
  and the runtime code (#62)
- [x] 3. Docker image of the `dia` package, with a local build check (#63)
- [x] 4a. The runtime config model and `dia pipeline preflight` (#65)
- [x] 4b. ECS task definition and IAM in CDK (read-only on source locations),
  the security group for Neptune access, and the runtime config parameter
  (#66)
- [x] 4c. Fix: the task image imports `dia` without Node, and CI builds the
  image and imports every task module in it (#69)
- [x] 5. `--remote` and `dia pipeline tasks` (#70): launch any command as a task
  (first target: `dia pipeline preflight --remote`), follow its logs, and list,
  read and stop tasks. Reads the cluster, task definition, subnets and security
  group from the runtime config. The confirmations in section 3.3 are not built
  yet: the only remote command so far is read-only. They arrive with the shared
  CLI options (Milestone D). See the handover.
- [x] 5a. Preflight says why the Neptune connect failed (timeout, refused, name
  not resolved), and that a stopped cluster looks like a timeout (#71)

### Milestone B: sources and the first run (GATS)

The aim is a **trial run**: take the latest 10 GATS business cases from scratch
through every stage into the dev graph, then ask the agent about them. Real
documents decide the details, so this comes before the ledger, the shared CLI
options and the confirmation prompts are made complete. Each stage is a new
`dia pipeline <stage>` command that runs locally and with `--remote`, and each PR
removes the old code it replaces. The old Milestone B and C items (source
protocols, S3 reader, metadata strategy, ledger, text stage) are folded into the
steps below.

- [x] 6. Shared source declarations for both pipelines (`dia.sources.definitions`),
  the four new KB source buckets, and preflight and the task stack reading them
  (#78). This replaces the planned source protocols and the GATS source definition.
- [x] 7. **Metadata model and sidecar format** (`dia.sources.sidecar`). One typed
  model holds the field names (`COMMON_METADATA_KEYS` plus a source's own, matching
  the keys the KBs use). It writes and reads Bedrock's `{"metadataAttributes": {...}}`
  format, and checks keys against the source's declaration. Shared code with no AWS.
  Both the metadata step and the text stage depend on it. Only `document_type` is
  required; `is_latest` is a boolean, `date` is a date and everything else is text.
  `date` is a common key. It is written as a `YYYYMMDD` number. `parse_date` fills in
  the first month and day when only a year or month is known; there is no `year` key.
  `to_json` rejects a file over Bedrock's 10 KB limit for a metadata file.
- [x] 8. **GATS metadata step** (`dia pipeline metadata`). Reads the GATS export,
  maps its columns into the model, and writes a sidecar next to each document.
  - [x] 8a. The mapping from export rows to sidecars (`dia.sources.gats_sidecars`).
    Handles both export layouts, takes `date` from the first of `CO_SpendStartDate`,
    `CO_DT_SpendStartDate` and `CO_CaseSubmitDate` that has a value, and chooses the
    newest N documents, optionally for some departments (`--limit` counts documents).
  - [x] 8b. The dry run (`dia pipeline metadata [--export ...] [--limit N]
    [--departments "A,B"] [--report FILE]`). Reads the exports (by default the last older
    export and `latest`), lists the documents bucket and reads its existing labels, then prints
    counts. It never writes to S3. Run locally; in dev it reads through the cross-account role.
    Every document gets one outcome (see the README): a label from the export, a label rebuilt
    from its case by spend ID, its old label kept or fixed, a label with only `document_type`
    (PDF and Word only), or nothing yet. A label is only replaced if what it would get is
    different. The planning is in `dia.sources.sidecar_plan`.
  - [x] 8c. Writing (`dia.sources.sidecar_writer`): `--write` after a confirmation (`--yes`
    skips it). A new label is written with `IfNoneMatch="*"`, so it never replaces one; an
    existing label is replaced only with `--overwrite`, and its old text is saved on this
    machine first (nothing is written if that fails). It is run locally with prod
    credentials; dev refuses, because the role is read-only. A failed label is counted and
    the run goes on. This is an exception to the rule that local runs write only locally,
    for sidecars only (section 3.5). Run in prod on 26 November 2026: a trial of 10 labels,
    then 3,190 new and 9,960 replaced, with no failures (#87).
- [x] 9. **Minimal ledger** (`dia.pipeline_ledger`). A DynamoDB table
  `dia-pipeline-ledger-{phase}` (partition key `source#stage`, sort key
  `document_key#version`) and a local-file version behind one small interface: `records`
  lists a stage's records for a source, and `record` saves them. A record is done or failed,
  with the reason, the output location and the code version. A document's version is its S3
  `LastModified`, so a changed document is done again and an unchanged one is skipped (`pending`).
  A stage records a document as done only after its output is written. The in-progress lock,
  stale settings, batch job state and graph version are added when a stage first needs them.
  - `open_ledger` gives a stage its ledger: the real table for `--remote`, and for a local run a
    copy in `./output/ledger/` (or an empty one, for `--ignore-ledger`). `dia pipeline ledger list`
    and `status` read the real table. The `--ignore-ledger` and `--retry-failed` options are
    declared by the text stage (step 10), which is their first user.
  - A one-time script, `scripts/import_legacy_ledger.py`, marks the documents the old code put
    in the dev graph as done for every stage, from the old JSON ledger.
- [ ] 10. **S3 reader and text stage** (`dia pipeline text`). The new code is built and the old
  code it replaces is removed; a real run as a task is not. Reads each document's
  sidecar and adds its fields to the extracted text; a document with no sidecar is
  skipped and logged (and not recorded, so a later run picks it up once a label
  exists), and unsupported file types are counted and not recorded, so they become
  pending when a later step supports them. Empty text is a failure. Uses
  refreshable cross-account credentials narrowed to the source's bucket and prefix (a
  session policy on `AssumeRole`: the shared role can read all of production, and a
  task's role-chained sessions last at most an hour). Removes `sources/known.py`,
  `DataSource`, the old runner, `extract-text`, the `metadata` package and the old
  ledger (done).
- [ ] 11. **Powertools logging, metric filters and run summaries** (section 3.9), planned in
  `docs/plans/observability.md`. Built after steps 13 and 14, and wired into all four
  stages in one PR.

### Milestone C: the rest of the graph pipeline, on those 10 documents

Each is a `dia pipeline <stage>` command, run locally and as a task. Plan each in
detail when its turn comes, using the real output of the stage before it.

- [ ] 12. **Chunk**, planned in `docs/plans/chunk-stage.md` in four slices, from the design in
  ADR 0001 and #53, rewritten small. Each slice is a runnable `dia pipeline chunk`.
  - [x] 12a. A local run, end to end: semantic splitting split at the embedding step, toolkit
    IDs, one JSON output per document, on-demand Titan embeddings. Built (#100); the real run is to do.
  - [x] 12b. Remote runs, on demand: the `chunks` bucket, permission to call the embedding model,
    `--remote`. Built (#101); the real run is to do.
  - [ ] 12c. Deferred: Bedrock batch embeddings (#102).
  - [x] 12d. Cost and scale: `--estimate` (local; counts and rough cost, no model call), long windows cut
    down for the model, `--departments`. Built (#103); the real runs are to do.
- [ ] 13. **Propositions** and 14. **topics**, planned in `docs/plans/extraction-stages.md`.
  Bedrock batch inference, padded to 100 records, that **submits and exits**: a later run
  collects. Job state is a `submitted` ledger record. Sonnet 4.6 is the default model and Opus 5
  is an option (`--model`); batch is not available for Sonnet 5.5.
  - [x] 13a. `dia pipeline propositions`, local (#105). Built; the real run is to do.
  - [x] 14a. `dia pipeline topics`, local (#106). Built; the real run is to do.
  - [x] Opus 5 as an approved model, with `--model` and per-model prices (#107).
  - [x] 13b. `dia.extraction.batch` (submit, status, collect) and the ledger's `submitted` status (#108).
  - [x] 13c. The task role's batch permissions, `batch_role_arn` in the runtime config, and
    `scripts/check_batch_access.py` (#108). Not yet tried against real Bedrock.
  - [x] 13d. `propositions --remote`: collect, then submit, then exit; `dia pipeline batch jobs` (#109). Built; the real
    run is to do.
  - [x] 14b. `topics --remote` (#110). Built; the real run is to do.
- [ ] 15. **Validate**: port the old repo's cleaning code.
- [ ] 16. **Embed and load**, written as a new version of each document. Needs `aoss`
  permission on the task role and an OpenSearch check in preflight. This also exercises
  the Neptune write permissions, which are untested.
- [ ] 17. **Check the result with the agent.** The agent must first query current
  versions only.

### Milestone D: harden and scale

Once the trial run works: the full ledger (in-progress lock, stale settings, removed
documents), shared CLI options and the confirmation prompts, `dia sources check` and
`dia status`, purge, task size and run time limits (#68, #67), all of GATS, then SR
bids 2025 and the other sources.
