"""CLI entry point for dia."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

from dia import __version__
from dia.pipeline_ledger import Stage

if TYPE_CHECKING:
    from gds_idea_cdk_constructs import DeploymentEnvironment

    from dia.config import ChunkingConfig, ExtractionConfig
    from dia.naming import Bucket, Names
    from dia.pipeline.batch_stage import BatchRunSummary, BatchStageSpec
    from dia.pipeline.chunk_stage import ChunkEstimate, ChunkRunSummary
    from dia.pipeline.propositions_stage import PropositionsEstimate, PropositionsRunSummary
    from dia.pipeline.text_stage import TextRunSummary
    from dia.pipeline.topics_stage import TopicsEstimate, TopicsRunSummary
    from dia.pipeline_ledger import LedgerRecord, PipelineLedger
    from dia.sources.models import ResolvedLocation
    from dia.sources.sidecar_plan import SidecarPlan
    from dia.writers import OutputWriter

LOCAL_TEXT_OUTPUT = "output/text-extracted"


class UpstreamInput(StrEnum):
    """Where a local stage reads the previous stage's records and outputs."""

    S3 = "s3"
    LOCAL = "local"


app = typer.Typer(
    name="dia",
    help="Department Intelligence Agent - knowledge graph extraction pipeline.",
    no_args_is_help=True,
)

pipeline_app = typer.Typer(help="Run and check the document pipeline.")
app.add_typer(pipeline_app, name="pipeline")

pipeline_ledger_app = typer.Typer(help="Inspect what the pipeline has done to each document.")
pipeline_app.add_typer(pipeline_ledger_app, name="ledger")

pipeline_batch_app = typer.Typer(help="Look at the Bedrock batch jobs the pipeline has submitted.")
pipeline_app.add_typer(pipeline_batch_app, name="batch")

agent_app = typer.Typer(help="Query the digital intelligence agent.")
app.add_typer(agent_app, name="agent")


@agent_app.callback()
def _require_agent_extra() -> None:
    """Stop with a clear message if the agent's optional dependencies aren't installed."""
    try:
        import strands  # noqa: F401
    except ImportError:
        typer.echo("The agent commands need the 'agent' extra. Install it with: uv sync --extra agent")
        raise typer.Exit(code=1) from None


@app.callback(invoke_without_command=True)
def main(
    version: bool = typer.Option(False, "--version", "-v", help="Print version and exit."),
):
    """Department Intelligence Agent - knowledge graph extraction pipeline."""
    if version:
        typer.echo(f"dia {__version__}")
        raise typer.Exit()


def _check_graph_source(source: str) -> str:
    """Accept only a source that goes through the graph pipeline, and list them if it is not one."""
    from dia.sources.definitions import graph_sources

    valid = sorted(graph_sources())
    if source not in valid:
        raise typer.BadParameter(f"{source!r} is not a graph source. Use one of: {', '.join(valid)}.")
    return source


@pipeline_ledger_app.command("list")
def pipeline_ledger_list(
    source: Annotated[
        str,
        typer.Option(
            "--source", "-s", callback=_check_graph_source, help="A graph source's key, such as gats_business_cases."
        ),
    ],
    stage: Annotated[Stage, typer.Option("--stage", help="The stage to list.")],
    failed: Annotated[bool, typer.Option("--failed", help="Only the documents that failed.")] = False,
) -> None:
    """List what a stage has recorded for a source, with the reason for each failure.

    Read-only. Reads the real ledger table with your credentials.
    """
    from dia.cli_helpers import current_names
    from dia.pipeline_ledger import DynamoLedger, Status

    names = current_names()
    records: list[LedgerRecord] = DynamoLedger.from_names(names).records(source, stage)
    if failed:
        records = [record for record in records if record.status is Status.FAILED]

    typer.echo(f"Table:  {names('pipeline-ledger')}")
    typer.echo(f"Source: {source}")
    typer.echo(f"Stage:  {stage.value}")
    typer.echo(f"Count:  {len(records)}")
    for record in sorted(records, key=lambda r: (r.document_key, r.version)):
        detail = record.reason or record.output_location or record.job_arn or ""
        typer.echo(
            f"  {record.status.value:<9} {record.document_key}  {record.version}  {record.code_version}  {detail}"
        )


@pipeline_ledger_app.command("status")
def pipeline_ledger_status(
    source: Annotated[
        str,
        typer.Option(
            "--source", "-s", callback=_check_graph_source, help="A graph source's key, such as gats_business_cases."
        ),
    ],
) -> None:
    """Count the documents done and failed at each stage for a source.

    Counts records, and a document that changed has one for each version. Read-only.
    """
    from dia.cli_helpers import current_names
    from dia.pipeline_ledger import DynamoLedger, Status

    names = current_names()
    ledger = DynamoLedger.from_names(names)
    typer.echo(f"Table:  {names('pipeline-ledger')}")
    typer.echo(f"Source: {source}")
    typer.echo(f"  {'stage':<14}{'done':>8}{'failed':>8}{'submitted':>11}")
    for stage in Stage:
        counts = Counter(record.status for record in ledger.records(source, stage))
        typer.echo(
            f"  {stage.value:<14}{counts[Status.DONE]:>8}{counts[Status.FAILED]:>8}{counts[Status.SUBMITTED]:>11}"
        )


@pipeline_app.command("preflight")
def preflight(
    remote: Annotated[
        bool, typer.Option("--remote", help="Run the checks as a task in the cloud, where Neptune can be reached.")
    ] = False,
    no_wait: Annotated[
        bool, typer.Option("--no-wait", help="With --remote: start the task and return without following it.")
    ] = False,
) -> None:
    """Check that this process can do what the pipeline needs.

    Read-only. Reports your identity, the runtime config, the ledger table, our
    buckets and access to the source data. Inside an ECS task it also checks
    Neptune, which only tasks can reach. Exits with an error if any check fails.

    With --remote the checks run as a task, and this command follows its logs and
    exits with the task's exit code. It needs no confirmation, because it only reads.
    """
    if no_wait and not remote:
        raise typer.BadParameter("--no-wait only applies with --remote.", param_hint="--no-wait")

    if remote:
        _run_remote(["pipeline", "preflight"], wait=not no_wait)
        return

    from dia.preflight import Status, run_preflight

    labels = {Status.OK: "ok  ", Status.FAIL: "FAIL", Status.SKIP: "skip"}
    results = run_preflight()
    for result in results:
        typer.echo(f"[{labels[result.status]}] {result.name}: {result.detail}")

    failed = [r for r in results if r.status is Status.FAIL]
    if failed:
        typer.echo(f"\n{len(failed)} of {len(results)} checks failed.")
        raise typer.Exit(code=1)
    typer.echo(f"\nAll {len(results)} checks passed or were skipped.")


@pipeline_app.command("metadata")
def metadata(
    export: Annotated[
        list[str] | None,
        typer.Option(
            "--export",
            help="An export CSV: `latest` for the newest in gas/, or its key (a bare file name is looked for "
            "in spend-controls-raw-data/). Repeat it to read several, the later ones winning. "
            "Default: the last older-layout export, and `latest`.",
        ),
    ] = None,
    limit: Annotated[
        int | None, typer.Option("--limit", min=1, help="Only the newest N listed documents (not cases).")
    ] = None,
    departments: Annotated[
        str | None,
        typer.Option("--departments", help='Only these departments, comma-separated, ALBs included: "A,B".'),
    ] = None,
    report: Annotated[
        Path | None,
        typer.Option("--report", help="Write what every document would get to this CSV file, on this machine."),
    ] = None,
    write: Annotated[
        bool, typer.Option("--write", help="Write the labels to the bucket, after a confirmation. Production only.")
    ] = False,
    overwrite: Annotated[
        bool,
        typer.Option(
            "--overwrite",
            help="With --write, also replace labels that hold something different. Each old label is saved "
            "under ./output/metadata/ first.",
        ),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="With --write, skip the confirmation prompt.")] = False,
) -> None:
    """Label the GATS documents from the exports: a dry run, or with --write the real thing.

    Reads the exports, the documents bucket and the labels already in it, and prints counts.
    Without --write it never writes to S3. In dev it reads through the cross-account role, which
    cannot write, so --write is refused there. With --write it adds `.metadata.json` files next to
    the documents, with the production credentials of whoever runs it.
    """
    if (overwrite or yes) and not write:
        raise typer.BadParameter("--overwrite and --yes only apply with --write.", param_hint="--write")
    wanted: list[str] | None = _split_departments(departments)

    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError
    from gds_idea_cdk_constructs import DeploymentEnvironment

    from dia.cli_helpers import detect_environment
    from dia.naming import REGION, Names
    from dia.preflight import source_s3_client
    from dia.runtime_config import RuntimeConfig
    from dia.sources.definitions import SOURCES
    from dia.sources.gats_sidecars import (
        DEFAULT_EXPORTS,
        SOURCE_NAME,
        ExportError,
        export_key,
        find_old_exports_after_pinned,
        list_bucket_keys,
        read_export,
        read_labels,
    )
    from dia.sources.models import resolve
    from dia.sources.sidecar_plan import plan
    from dia.sources.sidecar_writer import WORKERS

    environment = detect_environment()
    if write and environment != DeploymentEnvironment.PRODUCTION:
        typer.echo(
            "Error: --write only works in production. In dev the documents are read through the cross-account "
            "role, which is read-only. Run it with production credentials."
        )
        raise typer.Exit(code=1)
    location = resolve(SOURCES[SOURCE_NAME].location, environment)

    role_arn = None
    if location.cross_account:
        with _exit_on_remote_error():
            role_arn = RuntimeConfig.load(Names(environment)).cross_account_role_arn
        if role_arn is None:
            typer.echo("Error: the documents are read through the cross-account role, but the runtime config has none.")
            raise typer.Exit(code=1)

    def read_existing_labels(label_keys: list[str]) -> dict[str, str]:
        typer.echo(f"Reading {len(label_keys)} existing labels...", err=True)
        return read_labels(s3, location.bucket, label_keys)

    where = f"s3://{location.bucket}/{location.prefix}"
    try:
        s3 = source_s3_client(
            role_arn,
            boto3.client("sts", region_name=REGION),
            session_name="dia-metadata",
            config=Config(max_pool_connections=WORKERS),
        )
        keys = [export_key(s3, location.bucket, name) for name in (export or DEFAULT_EXPORTS)]
        newer = find_old_exports_after_pinned(s3, location.bucket) if export is None else []
        rows = [row for key in keys for row in read_export(s3, location.bucket, key)]
        bucket_keys = list_bucket_keys(s3, location.bucket, location.prefix)
        result = plan(
            rows,
            bucket_keys,
            prefix=location.prefix,
            read_labels=read_existing_labels,
            limit=limit,
            departments=wanted,
        )
    except ExportError as e:
        typer.echo(f"Error: {e}")
        raise typer.Exit(code=1) from None
    except (ClientError, BotoCoreError) as e:
        typer.echo(f"Error: could not read from s3://{location.bucket}: {e}")
        raise typer.Exit(code=1) from None

    via = " (through the cross-account role)" if location.cross_account else ""
    prod = " (production)" if environment == DeploymentEnvironment.PRODUCTION else ""
    for key in keys:
        typer.echo(f"Export:    {key}")
    typer.echo(f"Documents: {where}{via}{prod}")
    for key in newer:
        typer.echo(f"Warning: {key} is newer than the default older export. Pass --export to read it.")
    if limit is not None and len(keys) > 1:
        typer.echo(
            "Note: --limit takes the newest by date across all these exports. The older export's dates are "
            "spend start dates, which can be in the future: use --export latest for the newest cases."
        )
    typer.echo("")
    _print_plan(result)

    if report is not None:
        _write_report(result, report)
        typer.echo(f"\nReport written to {report}")

    if not write:
        typer.echo("\nDry run: nothing was written to S3. Other .json files in the bucket are ignored.")
        return
    _write_labels(s3, location.bucket, result, overwrite=overwrite, yes=yes)


def _print_plan(result: SidecarPlan) -> None:
    """Print a `SidecarPlan` as counts. Only the submitters, dates and departments are named."""
    from dia.sources.sidecar_plan import Outcome

    def line(label: str, value: object) -> None:
        typer.echo(f"  {label + ':':<37}{value}")

    typer.echo("The exports")
    line("rows read", result.rows_read)
    line("rows ignored as test data", result.test_rows_ignored)
    line("rows with no documents", result.rows_without_documents)
    line("documents listed", result.listed)
    line("documents with no date", result.listed_without_date)
    unreadable = result.unreadable_dates
    line("dates that could not be read", f"{sum(unreadable.values())} rows, {len(unreadable)} values")
    for text, count in sorted(unreadable.items(), key=lambda item: (-item[1], item[0]))[:3]:
        typer.echo(f"    {text}: {count}")
    unrecognised = result.unrecognised_submitters
    line("unrecognised submitters", f"{sum(unrecognised.values())} rows, {len(unrecognised)} names")
    for name, count in sorted(unrecognised.items(), key=lambda item: (-item[1], item[0])):
        typer.echo(f"    {name}: {count}")
    line("departments that matched nothing", len(result.unmatched_departments))
    for name in result.unmatched_departments:
        typer.echo(f"    {name}")

    typer.echo("\nListed documents")
    line("documents chosen", result.chosen)
    line("not in the bucket", result.chosen_not_in_bucket)
    line("already have a label", result.chosen_already_labelled)

    typer.echo("\nThe bucket")
    line("documents the exports do not list", result.bucket_not_listed)

    typer.echo("\nWhat each document would get")
    line("label from the export", result.count(Outcome.FROM_EXPORT))
    line("label rebuilt from its case", result.count(Outcome.REBUILT_FROM_CASE))
    line("old label kept", result.count(Outcome.OLD_LABEL_KEPT))
    line("old label fixed", result.count(Outcome.OLD_LABEL_FIXED))
    line("old label that cannot be fixed", result.count(Outcome.OLD_LABEL_UNFIXABLE))
    line("basic label (document_type only)", result.count(Outcome.BASIC_LABEL))
    line("no label yet (waits for a new step)", result.count(Outcome.WAITING))
    line("left alone (limit or departments)", result.outside_run)

    typer.echo("\nWould write")
    line("new labels only", result.would_write_new)
    line("with --overwrite", result.would_write_with_overwrite)
    line("already correct, left alone", result.unchanged)


def _write_labels(s3: Any, bucket: str, result: SidecarPlan, *, overwrite: bool, yes: bool) -> None:
    """Confirm, then write a plan's labels to the bucket, and report. Exits 1 if any label failed."""
    from datetime import UTC, datetime

    from dia.sources.sidecar_writer import BackupError, select, write_plan

    chosen = select(result, overwrite=overwrite)
    typer.echo("\nWriting")
    typer.echo(f"  new labels:       {len(chosen.new)}")
    typer.echo(f"  replaced labels:  {len(chosen.replace)}")
    if chosen.left_alone:
        typer.echo(f"  left alone:       {chosen.left_alone} that differ (pass --overwrite to replace them)")
    if not chosen.total:
        typer.echo("Nothing to write.")
        return

    if not yes:
        typer.confirm(f"Write {chosen.total} labels to s3://{bucket}?", default=False, abort=True)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = Path("output/metadata") / stamp
    report_path = Path("output/metadata") / f"{stamp}.csv"
    try:
        written = write_plan(s3, bucket, result, overwrite=overwrite, backup_dir=backup_dir, report_path=report_path)
    except BackupError as e:
        typer.echo(f"Error: {e}. Nothing was written.")
        raise typer.Exit(code=1) from None

    typer.echo(f"\nWritten: {len(written.written_new)} new, {len(written.written_replaced)} replaced")
    if written.skipped_exists:
        typer.echo(f"Skipped: {len(written.skipped_exists)} that appeared since the plan was made")
    if written.backup_dir:
        typer.echo(f"Old labels saved in {written.backup_dir}")
    typer.echo(f"Report: {report_path}")
    if written.failed:
        typer.echo(f"\nFailed: {len(written.failed)}")
        for key, reason in list(written.failed.items())[:10]:
            typer.echo(f"  {key}: {reason}")
        raise typer.Exit(code=1)


def _write_report(result: SidecarPlan, path: Path) -> None:
    """Write one row per document in the run, and per listed file missing from the bucket, to a CSV file."""
    import csv

    from dia.sources.sidecar import sidecar_key
    from dia.sources.sidecar_plan import Outcome

    rows = [(key, "listed_but_not_in_bucket", "none") for key in result.not_in_bucket]
    for key, outcome in sorted(result.outcomes.items()):
        label = sidecar_key(key)
        if label in result.new:
            status = "new"
        elif label in result.replacements:
            status = "replaced"
        elif outcome in (Outcome.WAITING, Outcome.OLD_LABEL_UNFIXABLE):
            status = "none"
        else:
            status = "unchanged"
        rows.append((key, str(outcome), status))

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["document", "outcome", "label"])
        writer.writerows(rows)


tasks_app = typer.Typer(help="Look at the pipeline's tasks in the cloud.")
pipeline_app.add_typer(tasks_app, name="tasks")


@contextmanager
def _exit_on_remote_error(hint: str = "") -> Iterator[None]:
    """Turn a failure to read the runtime config or reach ECS into a message and exit code 1.

    Args:
        hint: Extra text printed after the error, for example what to do next.
    """
    from dia.remote import RemoteError
    from dia.runtime_config import RuntimeConfigError

    try:
        yield
    except (RemoteError, RuntimeConfigError) as e:
        typer.echo(f"Error: {e}")
        if hint:
            typer.echo(hint)
        raise typer.Exit(code=1) from None


def _load_runtime_config():
    """The runtime config for the active credentials, or exit with a clear message."""
    from dia.cli_helpers import current_names
    from dia.runtime_config import RuntimeConfig

    with _exit_on_remote_error():
        return RuntimeConfig.load(current_names())


def _run_remote(command: list[str], wait: bool) -> None:
    """Start `dia <command>` as a task, and (unless told not to) follow it to the end.

    Exits with the task's exit code when following.
    """
    from dia import remote

    config = _load_runtime_config()
    with _exit_on_remote_error():
        started_by = remote.caller_started_by()
        task_id = remote.launch(config, command, started_by)

    typer.echo(f"Started task {task_id} ({' '.join(command)}) as {started_by}")
    follow_hint = f"dia pipeline tasks logs {task_id} --follow"
    if not wait:
        typer.echo(f"Follow it with: {follow_hint}")
        return

    try:
        with _exit_on_remote_error("The task may still be running. Check it with: dia pipeline tasks"):
            exit_code = remote.follow(config, task_id, typer.echo)
    except KeyboardInterrupt:
        typer.echo(f"\nStopped following. The task is still running. Follow it with: {follow_hint}")
        raise typer.Exit(code=130) from None

    if exit_code:
        raise typer.Exit(code=exit_code)


def _split_departments(departments: str | None) -> list[str] | None:
    """The names in a comma-separated `--departments` value.

    Departments are optional: None means the option was not given, so there is no filter. A value
    that is given but holds no name (for example `","`) is an error, so it cannot silently mean
    "no departments".

    Raises:
        typer.BadParameter: If the option was given but holds no department name.
    """
    if departments is None:
        return None
    wanted = [name.strip() for name in departments.split(",") if name.strip()]
    if not wanted:
        raise typer.BadParameter("give at least one department name.", param_hint="--departments")
    return wanted


@pipeline_app.command("text")
def text(
    limit: Annotated[
        int | None,
        typer.Option("--limit", min=1, help="Do at most N documents: the newest by label date, among those to do."),
    ] = None,
    departments: Annotated[
        str | None,
        typer.Option("--departments", help='Only these departments, comma-separated, ALBs included: "A,B".'),
    ] = None,
    ignore_ledger: Annotated[
        bool,
        typer.Option(
            "--ignore-ledger",
            help="Start a local run from an empty ledger, so every document is to do. Not with --remote.",
        ),
    ] = False,
    retry_failed: Annotated[
        bool, typer.Option("--retry-failed", help="Do documents that failed at their current version again.")
    ] = False,
    remote: Annotated[
        bool, typer.Option("--remote", help="Run as a task in the cloud, writing to the real ledger and bucket.")
    ] = False,
    skip_confirmation_prompt: Annotated[
        bool, typer.Option("--yes", "-y", help="With --remote, skip the confirmation prompt.")
    ] = False,
    no_wait: Annotated[
        bool, typer.Option("--no-wait", help="With --remote, start the task and return without following it.")
    ] = False,
) -> None:
    """Extract the text of the GATS documents, with each document's label, as the first graph stage.

    A local run reads the real bucket with your credentials and writes only to ./output/. With
    --remote it starts a task that uses the real ledger and the text-extracted bucket, after a
    confirmation (always in production, and in dev unless there is a --limit).
    """
    from dia.preflight import running_in_ecs_task

    in_task: bool = running_in_ecs_task()
    if remote and in_task:
        raise typer.BadParameter("--remote cannot be used inside a task.", param_hint="--remote")
    for flag, name in ((skip_confirmation_prompt, "--yes"), (no_wait, "--no-wait")):
        if flag and not remote:
            raise typer.BadParameter(f"{name} only applies with --remote.", param_hint=name)
    if ignore_ledger and (remote or in_task):
        raise typer.BadParameter(
            "--ignore-ledger only applies to a local run: it would redo documents the real ledger has.",
            param_hint="--ignore-ledger",
        )
    wanted: list[str] | None = _split_departments(departments)  # checks the value; a task parses `--departments` itself

    if remote:
        # The task gets `--departments` as typed, not the parsed list.
        _start_text_task(
            limit, departments, retry_failed, skip_confirmation_prompt=skip_confirmation_prompt, wait=not no_wait
        )
        return
    _run_text_here(limit, wanted, ignore_ledger, retry_failed, in_task)


def _start_text_task(
    limit: int | None, departments: str | None, retry_failed: bool, *, skip_confirmation_prompt: bool, wait: bool
) -> None:
    """Confirm if the rules say so, then start `dia pipeline text` as a task."""
    from gds_idea_cdk_constructs import DeploymentEnvironment

    from dia.cli_helpers import detect_environment, remote_run_warning

    environment: DeploymentEnvironment = detect_environment()
    warning: str | None = remote_run_warning(environment, limit)
    if warning and not skip_confirmation_prompt:
        typer.echo(f"Warning: {warning}")
        typer.confirm("Start the task?", default=False, abort=True)

    command = ["pipeline", "text"]
    if limit is not None:
        command += ["--limit", str(limit)]
    if departments is not None:
        command += ["--departments", departments]
    if retry_failed:
        command.append("--retry-failed")
    typer.echo(f"Running in {'production' if environment == DeploymentEnvironment.PRODUCTION else 'dev'}.")
    _run_remote(command, wait=wait)


def _text_outputs(name_of: Names, in_task: bool, ignore_ledger: bool) -> tuple[OutputWriter, str, str]:
    """Where a text run puts its results: the writer, the prefix recorded as each output's location, and a
    description of the ledger for the header.

    In a task that is the text-extracted bucket and the real ledger table. On a laptop it is `./output/` and a
    copy of the ledger, so a local run never changes anything real.
    """
    import boto3

    from dia.naming import REGION, Bucket
    from dia.writers import LocalOutputWriter, S3OutputWriter

    if in_task:
        bucket = name_of(Bucket.TEXT_EXTRACTED)
        writer = S3OutputWriter(bucket, boto3.client("s3", region_name=REGION))
        return writer, f"s3://{bucket}", f"{name_of('pipeline-ledger')} (the real table)"
    output_root = LOCAL_TEXT_OUTPUT
    return (
        LocalOutputWriter(output_root),
        output_root,
        "a copy in ./output/ledger/" + (" (empty)" if ignore_ledger else ""),
    )


def _run_text_here(
    limit: int | None, departments: list[str] | None, ignore_ledger: bool, retry_failed: bool, in_task: bool
) -> None:
    """Run the text stage in this process. In a task it uses the real ledger and bucket, otherwise local files."""
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError

    from dia import __version__
    from dia.cli_helpers import detect_environment
    from dia.naming import REGION, Names
    from dia.pipeline.text_stage import BATCH_SIZE, WORKERS, run_text_stage
    from dia.pipeline_ledger import open_ledger
    from dia.runtime_config import RuntimeConfig
    from dia.sources.access import reader_client
    from dia.sources.definitions import SOURCES
    from dia.sources.gats_sidecars import SOURCE_NAME
    from dia.sources.models import resolve

    environment: DeploymentEnvironment = detect_environment()
    name_of = Names(environment)
    location: ResolvedLocation = resolve(SOURCES[SOURCE_NAME].location, environment)

    role_arn = None
    if location.cross_account:
        with _exit_on_remote_error():
            role_arn = RuntimeConfig.load(name_of).cross_account_role_arn
        if role_arn is None:
            typer.echo("Error: the documents are read through the cross-account role, but the runtime config has none.")
            raise typer.Exit(code=1)

    writer, output_root, ledger_where = _text_outputs(name_of, in_task, ignore_ledger)

    via = " (through the cross-account role)" if location.cross_account else ""
    typer.echo(f"Documents: s3://{location.bucket}/{location.prefix}{via}")
    typer.echo(f"Ledger:    {ledger_where}")
    typer.echo(f"Output:    {output_root}/{SOURCE_NAME}/")

    try:
        s3 = reader_client(
            location,
            role_arn,
            boto3.client("sts", region_name=REGION),
            session_name="dia-text",
            config=Config(max_pool_connections=max(16, WORKERS * 2)),
        )
        ledger = open_ledger(SOURCE_NAME, Stage.TEXT, names=name_of, remote=in_task, ignore_ledger=ignore_ledger)
    except (ClientError, BotoCoreError) as e:
        typer.echo(f"Error: could not start the run: {e}")
        raise typer.Exit(code=1) from None

    try:
        summary: TextRunSummary = run_text_stage(
            source=SOURCE_NAME,
            location=location,
            s3_client=s3,
            ledger=ledger,
            writer=writer,
            output_root=output_root,
            code_version=__version__,
            limit=limit,
            departments=departments,
            retry_failed=retry_failed,
            batch_size=BATCH_SIZE,
            workers=WORKERS,
        )
    except (ClientError, BotoCoreError, OSError) as e:
        typer.echo(f"Error: {e}")
        typer.echo("The run stopped. Documents recorded before the error stay recorded.")
        raise typer.Exit(code=1) from None

    typer.echo("")
    _print_text_summary(summary)


@pipeline_app.command("chunk")
def chunk(
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            min=1,
            help="Chunk at most N documents, the newest first. Required for a local run: embedding is slow.",
        ),
    ] = None,
    departments: Annotated[
        str | None,
        typer.Option("--departments", help='Only these departments, comma-separated, ALBs included: "A,B".'),
    ] = None,
    estimate: Annotated[
        bool,
        typer.Option(
            "--estimate",
            help="Local only. Say how many windows, tokens and roughly what cost and time a run would take, "
            "without calling Bedrock or writing anything. Needs no --limit.",
        ),
    ] = False,
    input_from: Annotated[
        UpstreamInput,
        typer.Option(
            "--input",
            help="Local runs only. Where the text comes from: 's3' (the real text records and outputs, read only) "
            "or 'local' (what a local `dia pipeline text` run left in ./output/).",
        ),
    ] = UpstreamInput.S3,
    ignore_ledger: Annotated[
        bool,
        typer.Option(
            "--ignore-ledger",
            help="Start a local run from an empty ledger, so every document is to do. Not with --remote.",
        ),
    ] = False,
    retry_failed: Annotated[
        bool, typer.Option("--retry-failed", help="Do documents that failed at their current version again.")
    ] = False,
    remote: Annotated[
        bool,
        typer.Option("--remote", help="Run as a task in the cloud, writing to the real ledger and the chunks bucket."),
    ] = False,
    skip_confirmation_prompt: Annotated[
        bool, typer.Option("--yes", "-y", help="With --remote, skip the confirmation prompt.")
    ] = False,
    no_wait: Annotated[
        bool, typer.Option("--no-wait", help="With --remote, start the task and return without following it.")
    ] = False,
) -> None:
    """Split the text of the GATS documents into chunks, as the second graph stage.

    A local run reads the text stage's output, embeds the sentence windows with on-demand Bedrock calls
    (about 12 seconds a document), and writes only to ./output/chunks/, with a copy of the ledger. With
    --remote it starts a task that does the same with the real ledger and the chunks bucket, after a
    confirmation (always in production, and in dev unless there is a --limit).
    """
    from dia.preflight import running_in_ecs_task

    in_task: bool = running_in_ecs_task()
    if remote and in_task:
        raise typer.BadParameter("--remote cannot be used inside a task.", param_hint="--remote")
    for flag, name in ((skip_confirmation_prompt, "--yes"), (no_wait, "--no-wait")):
        if flag and not remote:
            raise typer.BadParameter(f"{name} only applies with --remote.", param_hint=name)
    if ignore_ledger and (remote or in_task):
        raise typer.BadParameter(
            "--ignore-ledger only applies to a local run: it would redo documents the real ledger has.",
            param_hint="--ignore-ledger",
        )
    if input_from is not UpstreamInput.S3 and (remote or in_task):
        raise typer.BadParameter(
            "--input only applies to a local run: a --remote run (in an ECS task) always reads the real text outputs.",
            param_hint="--input",
        )
    if estimate and (remote or in_task):
        raise typer.BadParameter("--estimate only applies to a local run.", param_hint="--estimate")
    if limit is None and not (remote or in_task or estimate):
        raise typer.BadParameter(
            "a local run needs a limit: embedding takes about 12 seconds a document.", param_hint="--limit"
        )
    wanted: list[str] | None = _split_departments(departments)  # checks the value; a task parses `--departments` itself

    if remote:
        # The task gets `--departments` as typed, not the parsed list.
        _start_chunk_task(
            limit, departments, retry_failed, skip_confirmation_prompt=skip_confirmation_prompt, wait=not no_wait
        )
        return
    _run_chunk_here(limit, wanted, estimate, input_from, ignore_ledger, retry_failed, in_task)


def _start_chunk_task(
    limit: int | None, departments: str | None, retry_failed: bool, *, skip_confirmation_prompt: bool, wait: bool
) -> None:
    """Confirm if the rules say so, then start `dia pipeline chunk` as a task."""
    from gds_idea_cdk_constructs import DeploymentEnvironment

    from dia.cli_helpers import detect_environment, remote_run_warning

    environment: DeploymentEnvironment = detect_environment()
    warning: str | None = remote_run_warning(environment, limit)
    if warning and not skip_confirmation_prompt:
        typer.echo(f"Warning: {warning}")
        typer.confirm("Start the task?", default=False, abort=True)

    command = ["pipeline", "chunk"]
    if limit is not None:
        command += ["--limit", str(limit)]
    if departments is not None:
        command += ["--departments", departments]
    if retry_failed:
        command.append("--retry-failed")
    typer.echo(f"Running in {'production' if environment == DeploymentEnvironment.PRODUCTION else 'dev'}.")
    _run_remote(command, wait=wait)


def _chunk_outputs(
    name_of: Names, in_task: bool, input_from: UpstreamInput, ignore_ledger: bool
) -> tuple[OutputWriter, str, str, str]:
    """Where a chunk run puts its results: the writer, the prefix recorded as each output's location, and the
    descriptions of where it reads text and keeps its ledger, for the header.

    In a task that is the chunks bucket and the real ledger table. On a laptop it is `./output/` and a copy of
    the ledger, so a local run never changes anything real.
    """
    import boto3

    from dia.naming import REGION, Bucket
    from dia.writers import LocalOutputWriter, S3OutputWriter

    if in_task:
        bucket: str = name_of(Bucket.CHUNKS)
        return (
            S3OutputWriter(bucket, boto3.client("s3", region_name=REGION)),
            f"s3://{bucket}",
            f"s3://{name_of(Bucket.TEXT_EXTRACTED)}/",
            f"{name_of('pipeline-ledger')} (the real table)",
        )
    output_root = "output/chunks"
    text_where = (
        f"s3://{name_of(Bucket.TEXT_EXTRACTED)}/" if input_from is UpstreamInput.S3 else f"{LOCAL_TEXT_OUTPUT}/"
    )
    return (
        LocalOutputWriter(output_root),
        output_root,
        text_where,
        "a copy in ./output/ledger/" + (" (empty)" if ignore_ledger else ""),
    )


def _run_chunk_here(
    limit: int | None,
    departments: list[str] | None,
    estimate: bool,
    input_from: UpstreamInput,
    ignore_ledger: bool,
    retry_failed: bool,
    in_task: bool,
) -> None:
    """Run the chunk stage in this process. In a task it uses the real ledger and the chunks bucket, otherwise
    a copy of the ledger and ./output/. Either way it embeds with on-demand Titan calls. With `estimate` it only
    counts what a run would embed."""
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    from dia import __version__
    from dia.chunking.embedder import TitanEmbedder, bedrock_client_config
    from dia.cli_helpers import detect_environment
    from dia.config import ExtractionConfig
    from dia.naming import REGION, Names
    from dia.pipeline.chunk_stage import estimate_chunk_run, run_chunk_stage
    from dia.pipeline.output_reader import read_text_output
    from dia.pipeline.run_options import RunOptions
    from dia.pipeline_ledger import LOCAL_LEDGER_DIRECTORY, DynamoLedger, LocalLedger, open_ledger
    from dia.sources.definitions import SOURCES
    from dia.sources.gats_sidecars import SOURCE_NAME

    name_of: Names = Names(detect_environment())
    chunking: ChunkingConfig = SOURCES[SOURCE_NAME].document_type.chunking
    embeddings_model: str = ExtractionConfig().embeddings_model
    writer, output_root, text_where, ledger_where = _chunk_outputs(name_of, in_task, input_from, ignore_ledger)

    splitting = "on" if chunking.use_semantic_splitting else "off"
    typer.echo(f"Text:      {text_where}{SOURCE_NAME}/")
    typer.echo(f"Ledger:    {ledger_where}")
    if estimate:
        typer.echo("Estimate only: nothing is embedded or written.")
    else:
        typer.echo(f"Output:    {output_root}/{SOURCE_NAME}/")
        typer.echo(f"Embedding: {embeddings_model} (on-demand calls), semantic splitting {splitting}")

    options = RunOptions(
        limit=limit, retry_failed=retry_failed, departments=tuple(departments) if departments else None
    )
    try:
        s3 = boto3.client("s3", region_name=REGION)
        embed = TitanEmbedder(
            boto3.client("bedrock-runtime", region_name=REGION, config=bedrock_client_config()),
            model_id=embeddings_model,
        )
        text_records: list[LedgerRecord]
        if input_from is UpstreamInput.S3:
            text_records = DynamoLedger.from_names(name_of).records(SOURCE_NAME, Stage.TEXT)
        else:
            text_records = LocalLedger(LOCAL_LEDGER_DIRECTORY).records(SOURCE_NAME, Stage.TEXT)
        ledger: PipelineLedger = open_ledger(
            SOURCE_NAME, Stage.CHUNK, names=name_of, remote=in_task, ignore_ledger=ignore_ledger
        )
    except (ClientError, BotoCoreError) as e:
        typer.echo(f"Error: could not start the run: {e}")
        raise typer.Exit(code=1) from None

    if estimate:
        try:
            _print_chunk_estimate(
                estimate_chunk_run(
                    source=SOURCE_NAME,
                    text_records=text_records,
                    ledger=ledger,
                    config=chunking,
                    read_output=lambda location: read_text_output(location, s3),
                    options=options,
                )
            )
        except (ClientError, BotoCoreError, OSError) as e:
            typer.echo(f"Error: {e}")
            raise typer.Exit(code=1) from None
        return

    try:
        summary: ChunkRunSummary = run_chunk_stage(
            source=SOURCE_NAME,
            text_records=text_records,
            ledger=ledger,
            writer=writer,
            output_root=output_root,
            embed=embed,
            config=chunking,
            embeddings_model=embeddings_model,
            code_version=__version__,
            read_output=lambda location: read_text_output(location, s3),
            options=options,
        )
    except (ClientError, BotoCoreError, OSError) as e:
        typer.echo(f"Error: {e}")
        typer.echo("The run stopped. Documents recorded before the error stay recorded.")
        raise typer.Exit(code=1) from None

    typer.echo("")
    _print_chunk_summary(summary)


def _format_cost(pounds: float) -> str:
    """Pounds, with enough decimals that a small run does not show as £0.00."""
    return f"£{pounds:,.2f}" if pounds >= 1 else f"£{pounds:,.4f}"


def _format_duration(seconds: float) -> str:
    """Seconds, minutes or hours, whichever reads best."""
    if seconds < 90:
        return f"{seconds:,.0f} seconds"
    if seconds < 5400:  # 90 minutes: up to there minutes read better than "1.4 hours"
        return f"{seconds / 60:,.0f} minutes"
    return f"{seconds / 3600:,.1f} hours"


def _print_chunk_estimate(estimate: ChunkEstimate) -> None:
    """Print what a run would embed, and what it would roughly cost and take."""
    summary = estimate.summary
    typer.echo("")
    typer.echo("Would chunk")
    for label, value in (
        ("documents", summary.attempted),
        ("sentence windows to embed", f"{estimate.windows:,}"),
        ("characters sent", f"{estimate.characters:,}"),
        ("tokens (about)", f"{estimate.tokens:,}"),
        ("cost (about)", _format_cost(estimate.cost_gbp)),
        ("time (about)", _format_duration(estimate.seconds)),
    ):
        typer.echo(_format_summary_line(label, value))
    typer.echo("\nLeft out")
    for label, value in (
        ("already chunked", summary.already_done),
        ("no text output (legacy import)", summary.no_text_output),
        ("other departments", summary.other_department),
        ("text output missing", len(summary.text_missing)),
    ):
        typer.echo(_format_summary_line(label, value))
    typer.echo(
        "\nRough figures: about 4 characters a token, Titan's on-demand price, and about 30 windows a second "
        "with 8 calls in flight. A real run gives the true numbers."
    )


def _print_chunk_summary(summary: ChunkRunSummary) -> None:
    """Print what a chunk run did."""
    typer.echo("Documents")
    for label, value in (
        ("done by the text stage", summary.text_done),
        ("no text output (legacy import)", summary.no_text_output),
        ("already chunked", summary.already_done),
        ("other departments", summary.other_department),
    ):
        typer.echo(_format_summary_line(label, value))
    typer.echo("\nThis run")
    for label, value in (
        ("attempted", summary.attempted),
        ("done", summary.done),
        ("failed", len(summary.failed)),
        ("text output missing", len(summary.text_missing)),
        ("sentence windows embedded", summary.windows),
        ("chunks written", summary.chunks),
    ):
        typer.echo(_format_summary_line(label, value))
    if summary.failed:
        typer.echo("\nFailed (skipped until the document changes or --retry-failed):")
        for key, reason in summary.failed[:10]:
            typer.echo(f"  {key}: {reason}")
    if summary.text_missing:
        typer.echo("\nText output missing or at another version (run `dia pipeline text` again):")
        for key in summary.text_missing[:10]:
            typer.echo(f"  {key}")


LOCAL_CHUNK_OUTPUT = "output/chunks"
LOCAL_PROPOSITIONS_OUTPUT = "output/propositions"
LOCAL_TOPICS_OUTPUT = "output/topics"


def extraction_config(model: str | None) -> ExtractionConfig:
    """The extraction settings for a run, with the model the user chose, if any.

    Raises:
        typer.BadParameter: If `model` is not one of the approved models.
    """
    from typing import get_args

    from dia.config import ApprovedModel, ExtractionConfig

    if model is None:
        return ExtractionConfig()
    approved: tuple[str, ...] = get_args(ApprovedModel)
    if model not in approved:
        raise typer.BadParameter(
            f"{model!r} is not approved. Choose one of: {', '.join(approved)}.", param_hint="--model"
        )
    return ExtractionConfig(extraction_model=model)


def _check_model_stage_options(
    *,
    remote: bool,
    in_task: bool,
    skip_confirmation_prompt: bool,
    no_wait: bool,
    ignore_ledger: bool,
    input_from: UpstreamInput,
    estimate: bool,
    limit: int | None,
) -> None:
    """Refuse a combination of options that makes no sense for propositions or topics.

    Raises:
        typer.BadParameter: For the first option that does not fit where the command is running.
    """
    if remote and in_task:
        raise typer.BadParameter("--remote cannot be used inside a task.", param_hint="--remote")
    for flag, name in ((skip_confirmation_prompt, "--yes"), (no_wait, "--no-wait")):
        if flag and not remote:
            raise typer.BadParameter(f"{name} only applies with --remote.", param_hint=name)
    if ignore_ledger and (remote or in_task):
        raise typer.BadParameter(
            "--ignore-ledger only applies to a local run: it would redo documents the real ledger has.",
            param_hint="--ignore-ledger",
        )
    if input_from is not UpstreamInput.S3 and (remote or in_task):
        raise typer.BadParameter(
            "--input only applies to a local run: a --remote run always reads the real outputs of the stage before.",
            param_hint="--input",
        )
    if estimate and (remote or in_task):
        raise typer.BadParameter("--estimate only applies to a local run.", param_hint="--estimate")
    if limit is None and not (remote or in_task or estimate):
        raise typer.BadParameter("a local run needs a limit: each chunk is a call to the model.", param_hint="--limit")


@pipeline_app.command("propositions")
def propositions(
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            min=1,
            help="Ask about at most N documents, the newest first. Required for a local run unless --estimate: "
            "each chunk is one call to the model. With --remote it is the size of the new batch job.",
        ),
    ] = None,
    departments: Annotated[
        str | None,
        typer.Option("--departments", help='Only these departments, comma-separated, ALBs included: "A,B".'),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            help="The model to ask. One of the approved models; the default is the extraction config's.",
        ),
    ] = None,
    estimate: Annotated[
        bool,
        typer.Option(
            "--estimate",
            help="Say how many chunks, tokens and roughly what cost a run would take, without calling the model "
            "or writing anything. Needs no --limit.",
        ),
    ] = False,
    input_from: Annotated[
        UpstreamInput,
        typer.Option(
            "--input",
            help="Where the chunks come from: 's3' (the real chunk records and outputs, read only) "
            "or 'local' (what a local `dia pipeline chunk` run left in ./output/).",
        ),
    ] = UpstreamInput.S3,
    ignore_ledger: Annotated[
        bool,
        typer.Option("--ignore-ledger", help="Start from an empty ledger, so every document is to do."),
    ] = False,
    retry_failed: Annotated[
        bool, typer.Option("--retry-failed", help="Do documents that failed at their current version again.")
    ] = False,
    remote: Annotated[
        bool,
        typer.Option(
            "--remote",
            help="Run as a task in the cloud, with Bedrock batch jobs: collect the answers of earlier jobs, "
            "submit the rest as a new job, and exit. Run it again later to collect.",
        ),
    ] = False,
    skip_confirmation_prompt: Annotated[
        bool, typer.Option("--yes", "-y", help="With --remote, skip the confirmation prompt.")
    ] = False,
    no_wait: Annotated[
        bool, typer.Option("--no-wait", help="With --remote, start the task and return without following it.")
    ] = False,
) -> None:
    """Ask the model for the propositions of each chunk, as the third graph stage.

    A local run uses on-demand Bedrock calls, writes only to ./output/propositions/, and works on a copy of the
    ledger. The model is billed by the call: answers are kept in ./cache/llm/, so asking again about the same
    chunk is free.

    With --remote it starts a task that uses Bedrock batch jobs, at half the price. A job can take more than a day,
    so the task does not wait for it: each run collects the answers of jobs that have finished, submits what is
    still pending as one new job, and exits. Run it again later, until it reports nothing submitted or waiting.
    The task writes to the graph-raw bucket and the real ledger, after a confirmation (always in production, and
    in dev unless there is a --limit).
    """
    from dia.preflight import running_in_ecs_task

    in_task: bool = running_in_ecs_task()
    _check_model_stage_options(
        remote=remote,
        in_task=in_task,
        skip_confirmation_prompt=skip_confirmation_prompt,
        no_wait=no_wait,
        ignore_ledger=ignore_ledger,
        input_from=input_from,
        estimate=estimate,
        limit=limit,
    )
    wanted: list[str] | None = _split_departments(departments)  # checks the value; a task parses it itself
    config: ExtractionConfig = extraction_config(model)  # checks the model

    if remote:
        _start_stage_task(
            "propositions",
            limit,
            departments,
            model,
            retry_failed,
            skip_confirmation_prompt=skip_confirmation_prompt,
            wait=not no_wait,
        )
    elif in_task:
        _run_batch_stage_in_task(Stage.PROPOSITIONS, limit, wanted, retry_failed, config)
    else:
        _run_propositions_here(limit, wanted, estimate, input_from, ignore_ledger, retry_failed, config)


def _start_stage_task(
    stage: str,
    limit: int | None,
    departments: str | None,
    model: str | None,
    retry_failed: bool,
    *,
    skip_confirmation_prompt: bool,
    wait: bool,
) -> None:
    """Confirm if the rules say so, then start `dia pipeline <stage>` as a task."""
    from gds_idea_cdk_constructs import DeploymentEnvironment

    from dia.cli_helpers import detect_environment, remote_run_warning

    environment: DeploymentEnvironment = detect_environment()
    warning: str | None = remote_run_warning(environment, limit)
    if warning and not skip_confirmation_prompt:
        typer.echo(f"Warning: {warning}")
        typer.confirm("Start the task?", default=False, abort=True)

    command = ["pipeline", stage]
    if limit is not None:
        command += ["--limit", str(limit)]
    if departments is not None:
        command += ["--departments", departments]
    if model is not None:
        command += ["--model", model]
    if retry_failed:
        command.append("--retry-failed")
    typer.echo(f"Running in {'production' if environment == DeploymentEnvironment.PRODUCTION else 'dev'}.")
    _run_remote(command, wait=wait)


@dataclass(frozen=True)
class _BatchWiring:
    """What a batch stage needs that differs between propositions and topics."""

    spec: BatchStageSpec
    fingerprint: str
    upstream_stage: Stage
    upstream_bucket: Bucket
    upstream_name: str


def _batch_wiring(stage: Stage, config: ExtractionConfig, bedrock_runtime: Any, s3: Any) -> _BatchWiring:
    """The prompt, parser and upstream of a batch stage."""
    from dia.extraction.llm import build_llm
    from dia.naming import Bucket
    from dia.pipeline.output_reader import read_chunk_output, read_propositions_output

    llm = build_llm(config, bedrock_runtime)
    if stage is Stage.PROPOSITIONS:
        from dia.extraction.propositions import Proposer
        from dia.pipeline.propositions_batch import propositions_spec

        proposer = Proposer(llm, config)
        spec = propositions_spec(proposer, lambda location: read_chunk_output(location, s3))
        return _BatchWiring(spec, proposer.fingerprint, Stage.CHUNK, Bucket.CHUNKS, "chunk")

    from dia.extraction.topics import Topicer
    from dia.pipeline.topics_batch import topics_spec
    from dia.sources.definitions import SOURCES
    from dia.sources.gats_sidecars import SOURCE_NAME

    topicer = Topicer(llm, config, SOURCES[SOURCE_NAME].document_type.entity_classifications)
    spec = topics_spec(topicer, lambda location: read_propositions_output(location, s3))
    return _BatchWiring(spec, topicer.fingerprint, Stage.PROPOSITIONS, Bucket.GRAPH_RAW, "propositions")


def _run_batch_stage_in_task(
    stage: Stage, limit: int | None, departments: list[str] | None, retry_failed: bool, config: ExtractionConfig
) -> None:
    """Run propositions or topics as a task: Bedrock batch jobs, the real ledger and the graph-raw bucket.

    It collects the answers of jobs that have finished and submits the rest as one new job. It does not wait.
    """
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    from dia import __version__
    from dia.cli_helpers import detect_environment
    from dia.extraction.batch import BatchError, BatchSettings, BedrockBatch
    from dia.extraction.llm import llm_client_config
    from dia.naming import REGION, Bucket, Names
    from dia.pipeline.batch_stage import BATCH_TIMEOUT_HOURS, run_batch_stage
    from dia.pipeline.run_options import RunOptions
    from dia.pipeline_ledger import DynamoLedger
    from dia.runtime_config import RuntimeConfig
    from dia.sources.gats_sidecars import SOURCE_NAME
    from dia.writers import S3OutputWriter

    name_of: Names = Names(detect_environment())
    graph_raw: str = name_of(Bucket.GRAPH_RAW)
    folder: str = stage.value  # the stage's own folder in graph-raw, and in the batch bucket

    try:
        s3 = boto3.client("s3", region_name=REGION)
        wiring = _batch_wiring(
            stage,
            config,
            boto3.client("bedrock-runtime", region_name=config.region, config=llm_client_config(config)),
            s3,
        )
        runtime: RuntimeConfig = RuntimeConfig.load(name_of)
        batch = BedrockBatch(
            boto3.client("bedrock", region_name=config.region),
            s3,
            config,
            BatchSettings(
                role_arn=runtime.batch_role_arn,
                bucket=name_of(Bucket.BATCH),
                key_prefix=f"{folder}/{SOURCE_NAME}",
                job_name_prefix=f"dia-{folder}-{name_of.phase}",
                timeout_hours=BATCH_TIMEOUT_HOURS,
            ),
        )
        ledger = DynamoLedger.from_names(name_of)
        upstream_records = ledger.records(SOURCE_NAME, wiring.upstream_stage)
    except (ClientError, BotoCoreError) as e:
        typer.echo(f"Error: could not start the run: {e}")
        raise typer.Exit(code=1) from None

    upstream_prefix = "" if wiring.upstream_bucket is Bucket.CHUNKS else f"{wiring.upstream_stage.value}/"
    typer.echo(f"Input:     s3://{name_of(wiring.upstream_bucket)}/{upstream_prefix}{SOURCE_NAME}/")
    typer.echo(f"Ledger:    {name_of('pipeline-ledger')} (the real table)")
    typer.echo(f"Output:    s3://{graph_raw}/{folder}/{SOURCE_NAME}/")
    typer.echo(f"Model:     {config.extraction_model} (Bedrock batch jobs, collected on a later run)")

    try:
        summary: BatchRunSummary = run_batch_stage(
            spec=wiring.spec,
            source=SOURCE_NAME,
            upstream_records=upstream_records,
            ledger=ledger,
            writer=S3OutputWriter(graph_raw, s3, prefix=folder),
            output_root=f"s3://{graph_raw}/{folder}",
            batch=batch,
            fingerprint=wiring.fingerprint,
            code_version=__version__,
            options=RunOptions(
                limit=limit, retry_failed=retry_failed, departments=tuple(departments) if departments else None
            ),
        )
    except (ClientError, BotoCoreError, OSError, BatchError) as e:
        typer.echo(f"Error: {e}")
        typer.echo("The run stopped. Documents recorded before the error stay recorded.")
        raise typer.Exit(code=1) from None

    typer.echo("")
    _print_batch_summary(summary, wiring.upstream_name)


def _run_propositions_here(
    limit: int | None,
    departments: list[str] | None,
    estimate: bool,
    input_from: UpstreamInput,
    ignore_ledger: bool,
    retry_failed: bool,
    config: ExtractionConfig,
) -> None:
    """Run the propositions stage on this machine: a copy of the ledger, outputs under ./output/. With `estimate`
    it only counts what a run would send."""
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError
    from graphrag_toolkit.lexical_graph.errors import ModelError

    from dia import __version__
    from dia.cli_helpers import detect_environment
    from dia.extraction.llm import build_llm, llm_client_config
    from dia.extraction.propositions import Proposer
    from dia.naming import REGION, Bucket, Names
    from dia.pipeline.output_reader import read_chunk_output
    from dia.pipeline.propositions_stage import estimate_propositions_run, run_propositions_stage
    from dia.pipeline.run_options import RunOptions
    from dia.pipeline_ledger import LOCAL_LEDGER_DIRECTORY, DynamoLedger, LocalLedger, open_ledger
    from dia.sources.gats_sidecars import SOURCE_NAME
    from dia.writers import LocalOutputWriter

    name_of: Names = Names(detect_environment())
    chunks_where = f"s3://{name_of(Bucket.CHUNKS)}/" if input_from is UpstreamInput.S3 else f"{LOCAL_CHUNK_OUTPUT}/"
    typer.echo(f"Chunks:    {chunks_where}{SOURCE_NAME}/")
    typer.echo("Ledger:    a copy in ./output/ledger/" + (" (empty)" if ignore_ledger else ""))
    if estimate:
        typer.echo("Estimate only: the model is not called and nothing is written.")
    else:
        typer.echo(f"Output:    {LOCAL_PROPOSITIONS_OUTPUT}/{SOURCE_NAME}/")
        typer.echo(f"Model:     {config.extraction_model} (on-demand calls, answers cached in ./cache/llm/)")

    options = RunOptions(
        limit=limit, retry_failed=retry_failed, departments=tuple(departments) if departments else None
    )
    try:
        s3 = boto3.client("s3", region_name=REGION)
        propose: Proposer | None = None
        if not estimate:
            propose = Proposer(
                build_llm(
                    config,
                    boto3.client("bedrock-runtime", region_name=config.region, config=llm_client_config(config)),
                ),
                config,
            )
        chunk_records: list[LedgerRecord]
        if input_from is UpstreamInput.S3:
            chunk_records = DynamoLedger.from_names(name_of).records(SOURCE_NAME, Stage.CHUNK)
        else:
            chunk_records = LocalLedger(LOCAL_LEDGER_DIRECTORY).records(SOURCE_NAME, Stage.CHUNK)
        ledger: PipelineLedger = open_ledger(
            SOURCE_NAME, Stage.PROPOSITIONS, names=name_of, remote=False, ignore_ledger=ignore_ledger
        )
    except (ClientError, BotoCoreError) as e:
        typer.echo(f"Error: could not start the run: {e}")
        raise typer.Exit(code=1) from None

    if estimate:
        try:
            _print_propositions_estimate(
                estimate_propositions_run(
                    source=SOURCE_NAME,
                    model=config.extraction_model,
                    chunk_records=chunk_records,
                    ledger=ledger,
                    read_output=lambda location: read_chunk_output(location, s3),
                    options=options,
                )
            )
        except (ClientError, BotoCoreError, OSError) as e:
            typer.echo(f"Error: {e}")
            raise typer.Exit(code=1) from None
        return

    try:
        summary: PropositionsRunSummary = run_propositions_stage(
            source=SOURCE_NAME,
            chunk_records=chunk_records,
            ledger=ledger,
            writer=LocalOutputWriter(LOCAL_PROPOSITIONS_OUTPUT),
            output_root=LOCAL_PROPOSITIONS_OUTPUT,
            propose=propose,
            fingerprint=propose.fingerprint,
            code_version=__version__,
            read_output=lambda location: read_chunk_output(location, s3),
            options=options,
        )
    except (ClientError, BotoCoreError, OSError, ModelError) as e:
        typer.echo(f"Error: {e}")
        typer.echo("The run stopped. Documents recorded before the error stay recorded.")
        raise typer.Exit(code=1) from None

    typer.echo("")
    _print_propositions_summary(summary)


def _print_propositions_estimate(estimate: PropositionsEstimate) -> None:
    """Print what a run would send to the model, and what it would roughly cost."""
    summary = estimate.summary
    typer.echo("")
    typer.echo("Would ask about")
    for label, value in (
        ("documents", summary.attempted),
        ("chunks (one model call each)", f"{estimate.chunks:,}"),
        ("input tokens (about)", f"{estimate.input_tokens:,}"),
        ("output tokens (guess)", f"{estimate.output_tokens:,}"),
        ("cost (about)", _format_cost(estimate.cost_gbp)),
    ):
        typer.echo(_format_summary_line(label, value))
    typer.echo("\nLeft out")
    for label, value in (
        ("already done", summary.already_done),
        ("no chunk output", summary.no_chunk_output),
        ("other departments", summary.other_department),
        ("chunk output missing", len(summary.chunk_missing)),
    ):
        typer.echo(_format_summary_line(label, value))
    typer.echo(
        "\nRough figures: about 4 characters a token, the model's on-demand list price, and an output a guessed "
        "share of the input. Chunks already in ./cache/llm/ would cost nothing. A real run gives the true numbers."
    )


def _print_batch_summary(summary: BatchRunSummary, upstream: str) -> None:
    """Print what a batch run did: the jobs it collected, and the job it submitted."""
    typer.echo("Documents")
    for label, value in (
        (f"done by the {upstream} stage", summary.upstream_done),
        (f"no {upstream} output", summary.no_upstream_output),
        ("already done, failed or submitted", summary.already_done),
        ("other departments", summary.other_department),
    ):
        typer.echo(_format_summary_line(label, value))
    typer.echo("\nEarlier jobs")
    for label, value in (
        ("collected", summary.jobs_finished),
        ("documents written", summary.collected),
        ("still running", summary.jobs_running),
        ("documents waiting for them", summary.waiting),
        ("ended without answers", len(summary.jobs_failed)),
        ("documents changed since submitted", summary.stale),
    ):
        typer.echo(_format_summary_line(label, value))
    typer.echo("\nNew job")
    for label, value in (
        ("documents put in", summary.submitted),
        ("requests (one per chunk)", summary.records),
        ("padding added", summary.padding),
        (f"{upstream} output missing", len(summary.upstream_missing)),
    ):
        typer.echo(_format_summary_line(label, value))
    if summary.job:
        typer.echo(f"  job: {summary.job}")
    for arn, status, message in summary.jobs_failed:
        typer.echo(f"\nA job ended {status} and its documents will be submitted again: {arn}")
        if message:
            typer.echo(f"  {message}")
    if summary.failed:
        typer.echo("\nFailed (skipped until the document changes or --retry-failed):")
        for key, reason in summary.failed[:10]:
            typer.echo(f"  {key}: {reason}")
        if len(summary.failed) > 10:
            typer.echo(f"  ... and {len(summary.failed) - 10} more")
    if summary.upstream_missing:
        typer.echo(f"\n{upstream.capitalize()} output missing or at another version (run the {upstream} stage again):")
        for key in summary.upstream_missing[:10]:
            typer.echo(f"  {key}")
    if summary.job or summary.jobs_running:
        typer.echo("\nRun this command again later to collect the answers.")


@pipeline_batch_app.command("jobs")
def pipeline_batch_jobs(
    source: Annotated[
        str,
        typer.Option(
            "--source", "-s", callback=_check_graph_source, help="A graph source's key, such as gats_business_cases."
        ),
    ] = "gats_business_cases",
    stage: Annotated[
        Stage | None, typer.Option("--stage", help="Only this stage: propositions or topics. The default is both.")
    ] = None,
) -> None:
    """List the batch jobs the ledger has documents submitted to, and where each one is.

    Read-only. Reads the real ledger table and asks Bedrock about each job, with your credentials.
    """
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    from dia.cli_helpers import current_names
    from dia.config import ExtractionConfig
    from dia.extraction.batch import BatchError, BatchSettings, BedrockBatch, JobRef
    from dia.naming import REGION, Bucket
    from dia.pipeline_ledger import DynamoLedger, Status

    stages: list[Stage] = [stage] if stage else [Stage.PROPOSITIONS, Stage.TOPICS]
    if any(s not in (Stage.PROPOSITIONS, Stage.TOPICS) for s in stages):
        raise typer.BadParameter("only propositions and topics use batch jobs.", param_hint="--stage")

    names = current_names()
    ledger = DynamoLedger.from_names(names)
    batch = BedrockBatch(
        boto3.client("bedrock", region_name=REGION),
        boto3.client("s3", region_name=REGION),
        ExtractionConfig(),
        BatchSettings("unused", names(Bucket.BATCH), "unused", "unused"),
    )
    typer.echo(f"Table:  {names('pipeline-ledger')}")
    typer.echo(f"Source: {source}")
    now = datetime.now(tz=UTC)
    found = 0
    for each in stages:
        jobs: dict[str, list[LedgerRecord]] = {}
        for record in ledger.records(source, each):
            if record.status is Status.SUBMITTED and record.job_arn:
                jobs.setdefault(record.job_arn, []).append(record)
        for arn, records in sorted(jobs.items(), key=lambda item: min(r.recorded_at for r in item[1])):
            found += 1
            job = JobRef(arn, str(records[0].manifest_key))
            try:
                status = batch.status(job).bedrock_status
                requests, padding = batch.job_size(job)
                size = f"{requests} requests, {padding} padding"
            except (ClientError, BotoCoreError, BatchError) as e:
                status, size = "unknown", f"({e.__class__.__name__})"
            age = now - min(r.recorded_at for r in records)
            typer.echo(f"\n{each.value}  {status}")
            typer.echo(f"  {len(records)} documents, {size}, submitted {_format_age(age)} ago")
            typer.echo(f"  {arn}")
    if not found:
        typer.echo("\nNo documents are submitted to a batch job.")


def _format_age(age: timedelta) -> str:
    """A duration as hours and minutes, or days and hours once it is over a day."""
    minutes = int(age.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes} minutes"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min"
    return f"{hours // 24} days {hours % 24} h"


def _print_propositions_summary(summary: PropositionsRunSummary) -> None:
    """Print what a propositions run did."""
    typer.echo("Documents")
    for label, value in (
        ("done by the chunk stage", summary.chunk_done),
        ("no chunk output", summary.no_chunk_output),
        ("already done", summary.already_done),
        ("other departments", summary.other_department),
    ):
        typer.echo(_format_summary_line(label, value))
    typer.echo("\nThis run")
    for label, value in (
        ("attempted", summary.attempted),
        ("done", summary.done),
        ("failed", len(summary.failed)),
        ("chunk output missing", len(summary.chunk_missing)),
        ("chunks sent to the model", summary.chunks),
        ("propositions written", summary.propositions),
    ):
        typer.echo(_format_summary_line(label, value))
    if summary.failed:
        typer.echo("\nFailed (skipped until the document changes or --retry-failed):")
        for key, reason in summary.failed[:10]:
            typer.echo(f"  {key}: {reason}")
    if summary.chunk_missing:
        typer.echo("\nChunk output missing or at another version (run `dia pipeline chunk` again):")
        for key in summary.chunk_missing[:10]:
            typer.echo(f"  {key}")


@pipeline_app.command("topics")
def topics(
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            min=1,
            help="Ask about at most N documents, the newest first. Required for a local run unless --estimate: "
            "each chunk is one call to the model. With --remote it is the size of the new batch job.",
        ),
    ] = None,
    departments: Annotated[
        str | None,
        typer.Option("--departments", help='Only these departments, comma-separated, ALBs included: "A,B".'),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            help="The model to ask. One of the approved models; the default is the extraction config's.",
        ),
    ] = None,
    estimate: Annotated[
        bool,
        typer.Option(
            "--estimate",
            help="Say how many chunks, tokens and roughly what cost a run would take, without calling the model "
            "or writing anything. Needs no --limit.",
        ),
    ] = False,
    input_from: Annotated[
        UpstreamInput,
        typer.Option(
            "--input",
            help="Where the propositions come from: 's3' (the real propositions records and outputs, read only) "
            "or 'local' (what a local `dia pipeline propositions` run left in ./output/).",
        ),
    ] = UpstreamInput.S3,
    ignore_ledger: Annotated[
        bool,
        typer.Option("--ignore-ledger", help="Start from an empty ledger, so every document is to do."),
    ] = False,
    retry_failed: Annotated[
        bool, typer.Option("--retry-failed", help="Do documents that failed at their current version again.")
    ] = False,
    remote: Annotated[
        bool,
        typer.Option(
            "--remote",
            help="Run as a task in the cloud, with Bedrock batch jobs: collect the answers of earlier jobs, "
            "submit the rest as a new job, and exit. Run it again later to collect.",
        ),
    ] = False,
    skip_confirmation_prompt: Annotated[
        bool, typer.Option("--yes", "-y", help="With --remote, skip the confirmation prompt.")
    ] = False,
    no_wait: Annotated[
        bool, typer.Option("--no-wait", help="With --remote, start the task and return without following it.")
    ] = False,
) -> None:
    """Ask the model for the topics, entities and facts of each chunk, as the fourth graph stage.

    A local run uses on-demand Bedrock calls, writes only to ./output/topics/, and works on a copy of the ledger.
    The model is billed by the call: answers are kept in ./cache/llm/, so asking again about the same chunk is
    free.

    With --remote it starts a task that uses Bedrock batch jobs, at half the price, on the propositions the
    propositions stage has written. A job can take more than a day, so the task does not wait for it: each run
    collects the answers of jobs that have finished, submits what is still pending as one new job, and exits. Run
    it again later, until it reports nothing submitted or waiting. The task writes to the graph-raw bucket and the
    real ledger, after a confirmation (always in production, and in dev unless there is a --limit).
    """
    from dia.preflight import running_in_ecs_task

    in_task: bool = running_in_ecs_task()
    _check_model_stage_options(
        remote=remote,
        in_task=in_task,
        skip_confirmation_prompt=skip_confirmation_prompt,
        no_wait=no_wait,
        ignore_ledger=ignore_ledger,
        input_from=input_from,
        estimate=estimate,
        limit=limit,
    )
    wanted: list[str] | None = _split_departments(departments)  # checks the value; a task parses it itself
    config: ExtractionConfig = extraction_config(model)  # checks the model

    if remote:
        _start_stage_task(
            "topics",
            limit,
            departments,
            model,
            retry_failed,
            skip_confirmation_prompt=skip_confirmation_prompt,
            wait=not no_wait,
        )
    elif in_task:
        _run_batch_stage_in_task(Stage.TOPICS, limit, wanted, retry_failed, config)
    else:
        _run_topics_here(limit, wanted, estimate, input_from, ignore_ledger, retry_failed, config)


def _run_topics_here(
    limit: int | None,
    departments: list[str] | None,
    estimate: bool,
    input_from: UpstreamInput,
    ignore_ledger: bool,
    retry_failed: bool,
    config: ExtractionConfig,
) -> None:
    """Run the topics stage on this machine: a copy of the ledger, outputs under ./output/. With `estimate`
    it only counts what a run would send."""
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError
    from graphrag_toolkit.lexical_graph.errors import ModelError

    from dia import __version__
    from dia.cli_helpers import detect_environment
    from dia.extraction.llm import build_llm, llm_client_config
    from dia.extraction.topics import Topicer
    from dia.naming import REGION, Bucket, Names
    from dia.pipeline.output_reader import read_propositions_output
    from dia.pipeline.run_options import RunOptions
    from dia.pipeline.topics_stage import estimate_topics_run, run_topics_stage
    from dia.pipeline_ledger import LOCAL_LEDGER_DIRECTORY, DynamoLedger, LocalLedger, open_ledger
    from dia.sources.definitions import SOURCES
    from dia.sources.gats_sidecars import SOURCE_NAME
    from dia.writers import LocalOutputWriter

    name_of: Names = Names(detect_environment())
    classifications: list[str] = SOURCES[SOURCE_NAME].document_type.entity_classifications
    propositions_where = (
        f"s3://{name_of(Bucket.GRAPH_RAW)}/" if input_from is UpstreamInput.S3 else f"{LOCAL_PROPOSITIONS_OUTPUT}/"
    )
    typer.echo(f"Propositions: {propositions_where}{SOURCE_NAME}/")
    typer.echo("Ledger:       a copy in ./output/ledger/" + (" (empty)" if ignore_ledger else ""))
    if estimate:
        typer.echo("Estimate only: the model is not called and nothing is written.")
    else:
        typer.echo(f"Output:       {LOCAL_TOPICS_OUTPUT}/{SOURCE_NAME}/")
        typer.echo(f"Model:        {config.extraction_model} (on-demand calls, answers cached in ./cache/llm/)")

    options = RunOptions(
        limit=limit, retry_failed=retry_failed, departments=tuple(departments) if departments else None
    )
    try:
        s3 = boto3.client("s3", region_name=REGION)
        extract: Topicer | None = None
        if not estimate:
            extract = Topicer(
                build_llm(
                    config,
                    boto3.client("bedrock-runtime", region_name=config.region, config=llm_client_config(config)),
                ),
                config,
                classifications,
            )
        propositions_records: list[LedgerRecord]
        if input_from is UpstreamInput.S3:
            propositions_records = DynamoLedger.from_names(name_of).records(SOURCE_NAME, Stage.PROPOSITIONS)
        else:
            propositions_records = LocalLedger(LOCAL_LEDGER_DIRECTORY).records(SOURCE_NAME, Stage.PROPOSITIONS)
        ledger: PipelineLedger = open_ledger(
            SOURCE_NAME, Stage.TOPICS, names=name_of, remote=False, ignore_ledger=ignore_ledger
        )
    except (ClientError, BotoCoreError) as e:
        typer.echo(f"Error: could not start the run: {e}")
        raise typer.Exit(code=1) from None

    if estimate:
        try:
            _print_topics_estimate(
                estimate_topics_run(
                    source=SOURCE_NAME,
                    model=config.extraction_model,
                    propositions_records=propositions_records,
                    ledger=ledger,
                    entity_classifications=classifications,
                    read_output=lambda location: read_propositions_output(location, s3),
                    options=options,
                )
            )
        except (ClientError, BotoCoreError, OSError) as e:
            typer.echo(f"Error: {e}")
            raise typer.Exit(code=1) from None
        return

    try:
        summary: TopicsRunSummary = run_topics_stage(
            source=SOURCE_NAME,
            propositions_records=propositions_records,
            ledger=ledger,
            writer=LocalOutputWriter(LOCAL_TOPICS_OUTPUT),
            output_root=LOCAL_TOPICS_OUTPUT,
            extract=extract,
            fingerprint=extract.fingerprint,
            code_version=__version__,
            read_output=lambda location: read_propositions_output(location, s3),
            options=options,
        )
    except (ClientError, BotoCoreError, OSError, ModelError) as e:
        typer.echo(f"Error: {e}")
        typer.echo("The run stopped. Documents recorded before the error stay recorded.")
        raise typer.Exit(code=1) from None

    typer.echo("")
    _print_topics_summary(summary)


def _print_topics_estimate(estimate: TopicsEstimate) -> None:
    """Print what a run would send to the model, and what it would roughly cost."""
    summary = estimate.summary
    typer.echo("")
    typer.echo("Would ask about")
    for label, value in (
        ("documents", summary.attempted),
        ("chunks (one model call each)", f"{estimate.chunks:,}"),
        ("input tokens (about)", f"{estimate.input_tokens:,}"),
        ("output tokens (guess)", f"{estimate.output_tokens:,}"),
        ("cost (about)", _format_cost(estimate.cost_gbp)),
    ):
        typer.echo(_format_summary_line(label, value))
    typer.echo("\nLeft out")
    for label, value in (
        ("already done", summary.already_done),
        ("no propositions output", summary.no_propositions_output),
        ("other departments", summary.other_department),
        ("propositions output missing", len(summary.propositions_missing)),
    ):
        typer.echo(_format_summary_line(label, value))
    typer.echo(
        "\nRough figures: about 4 characters a token, the model's on-demand list price, and an output a guessed "
        "share of the input. The prompt is long and is sent with every chunk. Chunks already in ./cache/llm/ "
        "would cost nothing. A real run gives the true numbers."
    )


def _print_topics_summary(summary: TopicsRunSummary) -> None:
    """Print what a topics run did."""
    typer.echo("Documents")
    for label, value in (
        ("done by the propositions stage", summary.propositions_done),
        ("no propositions output", summary.no_propositions_output),
        ("already done", summary.already_done),
        ("other departments", summary.other_department),
    ):
        typer.echo(_format_summary_line(label, value))
    typer.echo("\nThis run")
    for label, value in (
        ("attempted", summary.attempted),
        ("done", summary.done),
        ("failed", len(summary.failed)),
        ("propositions output missing", len(summary.propositions_missing)),
        ("chunks sent to the model", summary.chunks),
        ("topics written", summary.topics),
    ):
        typer.echo(_format_summary_line(label, value))
    if summary.failed:
        typer.echo("\nFailed (skipped until the document changes or --retry-failed):")
        for key, reason in summary.failed[:10]:
            typer.echo(f"  {key}: {reason}")
    if summary.propositions_missing:
        typer.echo("\nPropositions output missing or at another version (run `dia pipeline propositions` again):")
        for key in summary.propositions_missing[:10]:
            typer.echo(f"  {key}")


def _format_summary_line(label: str, value: object) -> str:
    """One indented `label: value` row of the text run summary, with the values lined up."""
    return f"  {label + ':':<34}{value}"


def _print_text_summary(summary: TextRunSummary) -> None:
    """Print what a text run did: the documents it found, what it left alone and why, and what it did."""
    from dia.sources.gats_sidecars import SOURCE_NAME

    unsupported = sum(summary.unsupported.values())
    by_type = ", ".join(f"{ext} {count}" for ext, count in summary.unsupported.most_common(5))

    documents = [
        ("PDF and Word files", summary.listed),
        ("already done", summary.already_done),
        ("no label (left for later)", summary.no_label),
        ("label does not parse", len(summary.bad_label)),
        ("files no extractor reads", f"{unsupported}" + (f" ({by_type})" if by_type else "")),
    ]
    this_run = [
        ("chosen", summary.attempted),
        ("done", summary.done),
        ("failed", len(summary.failed)),
        ("deleted since listing", summary.missing),
    ]

    typer.echo("Documents")
    for label, value in documents:
        typer.echo(_format_summary_line(label, value))
    typer.echo("\nThis run")
    for label, value in this_run:
        typer.echo(_format_summary_line(label, value))

    for name in summary.unmatched_departments:
        typer.echo(f"\nWarning: no document to do belongs to the department {name!r}.")
    if summary.bad_label:
        typer.echo("\nLabels that do not parse (fix the label and run again):")
        for key, reason in summary.bad_label[:10]:
            typer.echo(f"  {key}: {reason.splitlines()[0]}")
    if summary.failed:
        typer.echo("\nFailed (skipped until the document changes or --retry-failed):")
        for key, reason in summary.failed[:10]:
            typer.echo(f"  {key}: {reason}")
        if len(summary.failed) > 10:
            hint = f"dia pipeline ledger list --source {SOURCE_NAME} --stage text --failed"
            typer.echo(f"  ... and {len(summary.failed) - 10} more: {hint}")


@tasks_app.callback(invoke_without_command=True)
def tasks(
    ctx: typer.Context,
    mine: Annotated[bool, typer.Option("--mine", help="Only tasks you started.")] = False,
) -> None:
    """List the pipeline's running and recently stopped tasks, newest first."""
    if ctx.invoked_subcommand is not None:
        return

    from dia import remote

    config = _load_runtime_config()
    with _exit_on_remote_error():
        started_by = remote.caller_started_by() if mine else None
        infos = remote.list_tasks(config, started_by=started_by)

    if not infos:
        typer.echo("No tasks found.")
    for info in infos:
        created = info.created_at.strftime("%Y-%m-%d %H:%M:%S") if info.created_at else "-"
        code = "-" if info.exit_code is None else str(info.exit_code)
        typer.echo(f"{info.task_id}  {info.status:<12} exit={code:<3} {created}  {info.started_by}  {info.command}")
    typer.echo(f"\nECS keeps stopped tasks for {remote.STOPPED_TASK_RETENTION}.")


@tasks_app.command("logs")
def tasks_logs(
    task_id: Annotated[str, typer.Argument(help="The task ID (see `dia pipeline tasks`).")],
    follow: Annotated[bool, typer.Option("--follow", "-f", help="Keep printing until the task stops.")] = False,
) -> None:
    """Print a task's logs. With --follow, exits with the task's exit code."""
    from dia import remote

    config = _load_runtime_config()
    try:
        with _exit_on_remote_error():
            if follow:
                exit_code = remote.follow(config, task_id, typer.echo)
                if exit_code:
                    raise typer.Exit(code=exit_code)
                return
            page = remote.read_log_page(config, task_id)
    except KeyboardInterrupt:
        raise typer.Exit(code=130) from None

    if not page.lines:
        typer.echo(f"No logs yet for task {task_id}.")
    for line in page.lines:
        typer.echo(line)


@tasks_app.command("stop")
def tasks_stop(task_id: Annotated[str, typer.Argument(help="The task ID (see `dia pipeline tasks`).")]) -> None:
    """Stop a running task."""
    from dia import remote

    config = _load_runtime_config()
    with _exit_on_remote_error():
        remote.stop(config, task_id)
    typer.echo(f"Asked ECS to stop task {task_id}.")


@agent_app.command("ask")
def agent_ask(
    query: Annotated[str, typer.Option("--query", help="Natural-language question for the agent.")],
    department: Annotated[str | None, typer.Option("--department", help="Department to scope the query to.")] = None,
):
    from dia.agent import runtime
    from dia.agent.report import ReportUploader
    from dia.cli_helpers import current_names
    from dia.naming import Bucket

    response = runtime.ask(department, query, tunnel=True)
    typer.echo(response.output)

    names = current_names()
    uploader = ReportUploader(bucket=names(Bucket.AGENT_REPORTS))
    result = uploader.upload(response)

    typer.echo(f"\nMarkdown report: {result.markdown_download_url}")
    typer.echo(f"Word doc: {result.docx_download_url}")


@agent_app.command("status")
def agent_status():
    from dia.agent import runtime

    result = runtime.check(tunnel=True)
    for component, status in result.items():
        typer.echo(f"{component}: {status}")
    typer.echo("OK" if all(s == "OK" for s in result.values()) else "FAILED")
