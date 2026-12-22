# Plan: logging, metrics and run summaries (step 11)

Spec section 3.9. Today no code sets up logging, so a stage's `logger.info` lines are
lost and its warnings reach stderr unformatted. A run only prints its summary with
`typer.echo`, nothing counts documents outside the ledger, and there is no run ID.
This plan adds the three things 3.9 asks for.

**When.** After the propositions and topics stages (steps 13 and 14), not before. Those
stages use plain `logging` and a printed summary, like text and chunk, and each decides
a document's outcome in one place (as `chunk_stage._fail_document` and `_finish_document`
do). Step 11 then wires all four stages in one PR, and the slices below are written for
that. The cost is that the first batch runs have no summary file or metrics, so their
numbers go into the handover by hand.

## Decisions

1. **Logs are the source of truth, metrics are made from them.** Powertools `Logger`
   only. The spec said Powertools `Metrics` too, but that writes metric lines (EMF) to
   stdout, and CloudWatch only turns those into metrics when the log sender marks them.
   The task's `awslogs` driver does not. Instead, CDK adds CloudWatch metric filters on
   the task's log group, which count the per-document outcome lines. No new
   infrastructure, no sidecar, and the metric and the log can never disagree.
2. **One line per document outcome.** Every document a stage looks at ends in one log
   line with `event="document"` and an `outcome`. That is the line the filters count and
   the line a person greps for.
3. **The run ID is made by the process that runs the stage.** A UUID, made when the
   stage starts, so a local and a remote run work the same way. In a task the ECS task
   ID is logged too, so a run ID can be found from `dia pipeline tasks`.
4. **The summary file is written with the stage's own writer**, so it goes to
   `./output/` locally and to the stage's bucket in a task.

## The log line

Every line carries the fields in spec 3.9: `run_id`, `phase`, `stage`, `source`,
`doc_key`, `event`, `outcome`, `duration_ms`, `error_type`, `code_version`. A field that
does not apply is left out, not `null`.

Example, a document the chunk stage finished:

```json
{"level":"INFO","message":"chunked","run_id":"5f1c...","phase":"dev","stage":"chunk",
 "source":"gats_business_cases","doc_key":"files/HMRC case.pdf","event":"document",
 "outcome":"done","duration_ms":11840,"code_version":"0.1.73"}
```

`outcome` is one of `done`, `failed`, `skipped`. A skip has a reason in `message` or in
`event_detail` (for example `no_label`), so a metric can count them apart later.

Where it goes: **in a task**, JSON on stdout (the `awslogs` driver sends it to
`/dia-task-{phase}`). **Locally**, readable lines on the console, and the same JSON
written to `./logs/{run_id}.jsonl`.

## The interface

A new module, `dia.observability`, with a small surface:

```python
run = start_run(stage="text", source="gats_business_cases", phase="dev", code_version=...)
with run.document("files/a.pdf") as doc:     # times the document
    ...                                       # raise, and it logs outcome=failed with error_type
    doc.skip("no_label")                      # or doc.done() / doc.fail(reason)
run.summary()                                 # counts, failures, timings, settings
```

- `document()` takes the document key as an argument and logs with it. Nothing is held
  in shared state, so the text stage's four threads cannot mix up their keys.
- A stage does not call `logging` for a document outcome. It calls `done`, `skip` or
  `fail`, and the module logs the line, counts it and times it.
- Stage code and the ledger are not changed: the ledger records what is done, the log
  records what happened.

## The summary file

One JSON per run, at `{source}/_runs/{stage}-{run_id}.json` through the stage's writer:
counts (done, failed and each skip reason), the failures with their reasons, start and
end time, the stage's settings (limit, departments, flags) and `code_version`. It is
written when the run ends, and also when it stops on an error, so a stopped run still
leaves one. A document key cannot start with `_runs/`, so it cannot collide with an output.

## The metrics

CDK `MetricFilter`s on the task log group, in the pipeline task stack: one metric per
`outcome`, in a namespace `dia/pipeline`, with `stage` and `source` as dimensions (if
CDK's `MetricFilter` dimensions work as expected, which is checked in 11b). A filter
looks like `{ $.event = "document" && $.outcome = "failed" }`. Local runs make no metrics.
Alerts and dashboards stay deferred (spec 4).

## The slices

Each slice is one PR.

1. **11a, logging.** `dia.observability`, with `start_run`, `document`, the log line, the
   console and `./logs/` setup, and `aws-lambda-powertools` in the `pipeline` extra and
   in `TASK_MODULES`. Wired into the text, chunk, propositions and topics stages. The CLI
   calls `start_run` and prints the run ID. *Check:* a local `dia pipeline text --limit 3` shows readable lines and
   leaves `./logs/{run_id}.jsonl`; the task image still builds and imports it.
2. **11b, metrics.** The metric filters in the task stack, and a test that the filter
   patterns match the lines the module writes (one string, shared). *Check:* a
   `--remote` run in dev, then the metrics in CloudWatch.
3. **11c, the summary file.** Written by the stage's writer, local and remote.
   *Check:* one file locally and one in the bucket, with the same counts as the printed
   summary.

Any stage added after step 11 uses `dia.observability` from its first PR.

## To check

- The size of `aws-lambda-powertools` in the task image, and that it needs nothing the
  image lacks. It is a small pure-Python package, but the handover asks for the check.
- That Powertools' `Logger` can be given the readable console format locally and JSON in
  a task from one place. If not, a plain `logging` formatter does the same job and the
  dependency is dropped (spec 3.9 would then say so).
- Whether the metric filters' dimensions are accepted for JSON fields in the CDK version
  we use. If not, one metric per stage, with no source dimension.
