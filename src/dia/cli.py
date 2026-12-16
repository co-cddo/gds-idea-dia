"""CLI entry point for dia."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

from dia import __version__
from dia.pipeline_ledger import Stage

if TYPE_CHECKING:
    from gds_idea_cdk_constructs import DeploymentEnvironment

    from dia.naming import Names
    from dia.pipeline.chunk_stage import ChunkRunSummary
    from dia.pipeline.text_stage import TextRunSummary
    from dia.pipeline_ledger import LedgerRecord
    from dia.sources.models import ResolvedLocation
    from dia.sources.sidecar_plan import SidecarPlan
    from dia.writers import OutputWriter

app = typer.Typer(
    name="dia",
    help="Department Intelligence Agent - knowledge graph extraction pipeline.",
    no_args_is_help=True,
)

ledger_app = typer.Typer(help="Inspect and manage the old processing ledger, used by `extract-text`.")
app.add_typer(ledger_app, name="ledger")

pipeline_app = typer.Typer(help="Run and check the document pipeline.")
app.add_typer(pipeline_app, name="pipeline")

pipeline_ledger_app = typer.Typer(help="Inspect what the pipeline has done to each document.")
pipeline_app.add_typer(pipeline_ledger_app, name="ledger")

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


@ledger_app.command("list")
def ledger_list(
    source: Annotated[str, typer.Option("--source", "-s", help="Source name to list records for.")],
):
    """List processed documents for a source."""
    from dia.cli_helpers import current_names
    from dia.ledger.dynamodb import DynamoDBLedger

    table_name = current_names()("ledger")
    ledger = DynamoDBLedger(table_name=table_name)
    records = ledger.list_records(source)

    if not records:
        typer.echo(f"No records found for source {source!r} in table {table_name}")
        raise typer.Exit()

    typer.echo(f"Source: {source}")
    typer.echo(f"Table:  {table_name}")
    typer.echo(f"Count:  {len(records)}")
    typer.echo("")

    for record in records:
        key = record.get("document_key", "")
        processed_at = record.get("processed_at", "?")
        code_version = record.get("code_version", "?")
        # Extract the document key portion (after source_name#)
        parts = key.split("#", 1)
        doc_key = parts[1] if len(parts) > 1 else key
        typer.echo(f"  {doc_key:<50} ({processed_at})  {code_version}")


@ledger_app.command("clear")
def ledger_clear(
    source: Annotated[str | None, typer.Option("--source", "-s", help="Source name to clear.")] = None,
    all_sources: Annotated[bool, typer.Option("--all", help="Clear ALL records across all sources.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview what would be deleted.")] = False,
):
    """Clear processed records from the ledger.

    Use --source to clear a single source, or --all to clear everything.
    Use --dry-run to preview without deleting.
    """
    from dia.cli_helpers import current_names
    from dia.ledger.dynamodb import DynamoDBLedger

    if not source and not all_sources:
        typer.echo("Error: Provide --source <name> or --all")
        raise typer.Exit(code=1)

    table_name = current_names()("ledger")
    ledger = DynamoDBLedger(table_name=table_name)

    if all_sources:
        if dry_run:
            # Count all records via a scan
            records = []
            for src in _discover_sources(ledger):
                records.extend(ledger.list_records(src))
            typer.echo(f"Would delete {len(records)} records from table {table_name}")
            typer.echo("Run without --dry-run to apply.")
            raise typer.Exit()

        deleted = ledger.clear_all()
        typer.echo(f"Deleted {deleted} records from table {table_name}")
    else:
        records = ledger.list_records(source)
        if dry_run:
            typer.echo(f"Would delete {len(records)} records for source {source!r}")
            typer.echo("Run without --dry-run to apply.")
            raise typer.Exit()

        deleted = ledger.clear(source)
        typer.echo(f"Deleted {deleted} records for source {source!r} from table {table_name}")


@ledger_app.command("clone")
def ledger_clone(
    to: Annotated[
        str, typer.Option("--to", "-t", help="Path to write the local ledger JSON file.")
    ] = "output/ledger.json",
):
    """Clone the entire ledger from DynamoDB to a local JSON file.

    Copies every record from the production DynamoDB ledger into a local
    file compatible with JsonFileLedger. Use this to seed a local run so
    it skips already-processed documents.

    Overwrites the target file if it already exists.
    """
    import json
    from pathlib import Path

    from dia.cli_helpers import current_names
    from dia.ledger.dynamodb import DynamoDBLedger

    table_name = current_names()("ledger")
    remote = DynamoDBLedger(table_name=table_name)

    records = remote.list_all_records()
    if not records:
        typer.echo(f"No records found in table {table_name}")
        raise typer.Exit()

    # Build the local ledger dict (same format JsonFileLedger uses on disk)
    data = {record["document_key"]: {k: v for k, v in record.items() if k != "document_key"} for record in records}

    target_path = Path(to)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    typer.echo(f"Cloned {len(records)} records from {table_name} → {target_path}")


def _discover_sources(ledger) -> set[str]:
    """Find all unique source names present in the ledger."""
    return {record["source_name"] for record in ledger.list_all_records() if record.get("source_name")}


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
        detail = record.reason or record.output_location or ""
        typer.echo(
            f"  {record.status.value:<6} {record.document_key}  {record.version}  {record.code_version}  {detail}"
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
    typer.echo(f"  {'stage':<14}{'done':>8}{'failed':>8}")
    for stage in Stage:
        records = ledger.records(source, stage)
        done = sum(record.status is Status.DONE for record in records)
        typer.echo(f"  {stage.value:<14}{done:>8}{len(records) - done:>8}")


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
    output_root = "output/text-extracted"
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
        int,
        typer.Option(
            "--limit", min=1, help="Chunk at most N documents, the newest first. Required: embedding is slow."
        ),
    ],
    input_from: Annotated[
        str,
        typer.Option(
            "--input",
            help="Where the text comes from: 's3' (the real text records and outputs, read only) or 'local' "
            "(what a local `dia pipeline text` run left in ./output/).",
        ),
    ] = "s3",
    ignore_ledger: Annotated[
        bool, typer.Option("--ignore-ledger", help="Start from an empty ledger, so every document is to do.")
    ] = False,
    retry_failed: Annotated[
        bool, typer.Option("--retry-failed", help="Do documents that failed at their current version again.")
    ] = False,
) -> None:
    """Split the text of the GATS documents into chunks, as the second graph stage.

    A local run only: it reads the text stage's output, embeds the sentence windows with on-demand
    Bedrock calls, and writes only to ./output/chunks/, with a copy of the ledger.
    """
    from dia.preflight import running_in_ecs_task

    if input_from not in ("s3", "local"):
        raise typer.BadParameter("must be 's3' or 'local'.", param_hint="--input")
    if running_in_ecs_task():
        raise typer.BadParameter("this command only runs on a laptop for now.")
    _run_chunk_here(limit, input_from, ignore_ledger, retry_failed)


def _run_chunk_here(limit: int, input_from: str, ignore_ledger: bool, retry_failed: bool) -> None:
    """Run the chunk stage in this process, writing only to ./output/."""
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError

    from dia import __version__
    from dia.chunking.embedder import CONCURRENCY, TitanEmbedder
    from dia.cli_helpers import detect_environment
    from dia.config import ExtractionConfig
    from dia.naming import REGION, Bucket, Names
    from dia.pipeline.chunk_stage import run_chunk_stage
    from dia.pipeline.text_reader import read_text_output
    from dia.pipeline_ledger import LOCAL_LEDGER_DIRECTORY, DynamoLedger, LocalLedger, open_ledger
    from dia.sources.definitions import SOURCES
    from dia.sources.gats_sidecars import SOURCE_NAME
    from dia.writers import LocalOutputWriter

    name_of = Names(detect_environment())
    chunking = SOURCES[SOURCE_NAME].document_type.chunking
    embeddings_model = ExtractionConfig().embeddings_model
    output_root = "output/chunks"

    text_where = f"s3://{name_of(Bucket.TEXT_EXTRACTED)}/" if input_from == "s3" else "./output/text-extracted/"
    typer.echo(f"Text:      {text_where}{SOURCE_NAME}/")
    typer.echo("Ledger:    a copy in ./output/ledger/" + (" (empty)" if ignore_ledger else ""))
    typer.echo(f"Output:    {output_root}/{SOURCE_NAME}/")
    splitting = "on" if chunking.use_semantic_splitting else "off"
    typer.echo(f"Embedding: {embeddings_model} (on-demand calls), semantic splitting {splitting}")

    try:
        s3 = boto3.client("s3", region_name=REGION)
        bedrock = boto3.client(
            "bedrock-runtime",
            region_name=REGION,
            config=Config(
                retries={"max_attempts": 8, "mode": "adaptive"},
                max_pool_connections=CONCURRENCY * 2,
                read_timeout=120,
            ),
        )
        if input_from == "s3":
            text_records = DynamoLedger.from_names(name_of).records(SOURCE_NAME, Stage.TEXT)
        else:
            text_records = LocalLedger(LOCAL_LEDGER_DIRECTORY).records(SOURCE_NAME, Stage.TEXT)
        ledger = open_ledger(SOURCE_NAME, Stage.CHUNK, names=name_of, remote=False, ignore_ledger=ignore_ledger)
    except (ClientError, BotoCoreError) as e:
        typer.echo(f"Error: could not start the run: {e}")
        raise typer.Exit(code=1) from None

    try:
        summary = run_chunk_stage(
            source=SOURCE_NAME,
            text_records=text_records,
            ledger=ledger,
            writer=LocalOutputWriter(output_root),
            output_root=output_root,
            embed=TitanEmbedder(bedrock, model_id=embeddings_model),
            config=chunking,
            embeddings_model=embeddings_model,
            code_version=__version__,
            read_text=lambda location: read_text_output(location, s3),
            limit=limit,
            retry_failed=retry_failed,
        )
    except (ClientError, BotoCoreError, OSError) as e:
        typer.echo(f"Error: {e}")
        typer.echo("The run stopped. Documents recorded before the error stay recorded.")
        raise typer.Exit(code=1) from None

    typer.echo("")
    _print_chunk_summary(summary)


def _print_chunk_summary(summary: ChunkRunSummary) -> None:
    """Print what a chunk run did."""
    typer.echo("Documents")
    for label, value in (
        ("done by the text stage", summary.text_done),
        ("no text output (legacy import)", summary.no_text_output),
        ("already chunked", summary.already_done),
    ):
        typer.echo(_format_summary_line(label, value))
    typer.echo("\nThis run")
    for label, value in (
        ("attempted", summary.attempted),
        ("done", summary.done),
        ("failed", len(summary.failed)),
        ("text output missing (left for later)", len(summary.text_missing)),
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


@app.command("extract-text")
def extract_text(
    source: Annotated[str, typer.Option("--source", "-s", help="Source name (e.g. gats-business-cases).")],
    departments: Annotated[
        str | None, typer.Option("--departments", "-d", help="Comma-separated department filter.")
    ] = None,
    execute: Annotated[bool, typer.Option("--execute", help="Run locally: writes to output/.")] = False,
    live: Annotated[bool, typer.Option("--live", help="Run in production: writes to S3 + DynamoDB.")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip the confirmation prompt for --live.")] = False,
    force: Annotated[bool, typer.Option("--force", "-f", help="Ignore the ledger and reprocess everything.")] = False,
    inmemory_ledger: Annotated[
        bool, typer.Option("--inmemory-ledger", help="Use an ephemeral ledger (only with --execute).")
    ] = False,
):
    """Extract text from documents in a source.

    Default (no --execute, no --live) is a preview: lists what would be
    processed without writing anything. Use --execute for a local run
    (writes to output/), or --live for a production run (writes to S3 +
    DynamoDB, with a confirmation prompt).
    """
    from dia.metadata import MetadataDepartmentFilter, load_metadata
    from dia.sources.known import KNOWN_SOURCES, get_source
    from dia.sources.s3 import S3DocumentSource

    if execute and live:
        typer.echo("Error: --execute and --live are mutually exclusive")
        raise typer.Exit(code=1)

    if inmemory_ledger and not execute:
        typer.echo("Error: --inmemory-ledger is only valid with --execute")
        raise typer.Exit(code=1)

    try:
        data_source = get_source(source)
    except KeyError:
        typer.echo(f"Error: Unknown source {source!r}. Known sources: {', '.join(sorted(KNOWN_SOURCES))}")
        raise typer.Exit(code=1) from None

    typer.echo(f"Source: {source}")

    s3_source = S3DocumentSource(data_source)
    typer.echo("Listing documents...", nl=False)
    all_refs = s3_source.list_documents()
    typer.echo(f" {len(all_refs)} found")

    typer.echo("Loading metadata...", nl=False)
    metadata = load_metadata(source, data_source.prefix, document_keys=[ref.key for ref in all_refs])
    typer.echo(" none configured" if metadata is None else f" {len(metadata)} entries loaded")

    filters = []
    if departments:
        if metadata is None:
            typer.echo(f"Error: Source {source!r} does not support department filtering")
            raise typer.Exit(code=1)
        department_list = [d.strip() for d in departments.split(",") if d.strip()]
        filters.append(MetadataDepartmentFilter(metadata, department_list))

    filtered_refs = all_refs
    for f in filters:
        filtered_refs = f.filter(filtered_refs)

    if not execute and not live:
        _preview(source, all_refs, filtered_refs, force)
        return

    if execute:
        _run_local(source, data_source, s3_source, metadata, filters, force, inmemory_ledger)
    else:
        _run_live(source, data_source, s3_source, metadata, filters, filtered_refs, force, yes)


def _preview(source: str, all_refs: list, filtered_refs: list, force: bool) -> None:
    """Report what --execute would do, without writing anything.

    Checks the local JsonFileLedger (output/ledger.json) rather than
    DynamoDB — this reports against the same ledger --execute would use,
    so it reflects local progress (e.g. an interrupted previous run).
    Use `dia ledger clone` to seed output/ledger.json from production,
    or `--live` to see production state directly.
    """
    from dia.ledger.file import JsonFileLedger

    if len(filtered_refs) != len(all_refs):
        typer.echo(f"After department filter: {len(filtered_refs)} (removed {len(all_refs) - len(filtered_refs)})")

    if force:
        typer.echo(f"To extract: {len(filtered_refs)} (--force: ignoring ledger)")
    else:
        ledger = JsonFileLedger("output/ledger.json")
        typer.echo("Checking ledger (output/ledger.json)...", nl=False)
        pending = ledger.get_unprocessed(filtered_refs, source, "text")
        already_done = len(filtered_refs) - len(pending)
        typer.echo(f" {already_done} already done, {len(pending)} to extract")

        if already_done == 0:
            typer.echo("Tip: run `dia ledger clone` to seed from production.")

    typer.echo("")
    typer.echo("Run with --execute for a local run, or --live for production.")


def _run_local(source, data_source, s3_source, metadata, filters, force, inmemory_ledger) -> None:
    """Run extraction locally: output/ writer, file-backed (or in-memory) ledger."""
    from dia.config import TextExtractionConfig
    from dia.ledger.file import JsonFileLedger
    from dia.ledger.memory import InMemoryLedger
    from dia.pipeline import TextExtractionRunner
    from dia.writers.local import LocalOutputWriter

    ledger = InMemoryLedger() if inmemory_ledger else JsonFileLedger("output/ledger.json")
    writer = LocalOutputWriter("output/")

    runner = TextExtractionRunner(
        source=s3_source,
        ledger=ledger,
        config=TextExtractionConfig(),
        writer=writer,
        metadata=metadata,
        filters=filters,
        force=force,
    )
    result = runner.run()
    _report_result(result)


def _run_live(source, data_source, s3_source, metadata, filters, filtered_refs, force, yes) -> None:
    """Run extraction in production: S3 writer, DynamoDB ledger, with confirmation."""
    from dia.cli_helpers import current_names
    from dia.config import TextExtractionConfig
    from dia.ledger.dynamodb import DynamoDBLedger
    from dia.naming import Bucket
    from dia.pipeline import TextExtractionRunner
    from dia.writers.s3 import S3OutputWriter

    names = current_names()
    table_name = names("ledger")
    bucket = names(Bucket.TEXT_EXTRACTED)
    ledger = DynamoDBLedger(table_name=table_name)
    writer = S3OutputWriter(bucket)

    if force:
        count = len(filtered_refs)
        verb = "REPROCESS"
        suffix = " (ignoring ledger)"
    else:
        typer.echo("Checking ledger...", nl=False)
        pending = ledger.get_unprocessed(filtered_refs, source, "text")
        count = len(pending)
        verb = "process"
        suffix = ""
        typer.echo(f" {count} to extract")

    typer.echo(f"About to {verb} {count} documents{suffix} against production ({table_name} -> s3://{bucket}/)")

    if count == 0:
        typer.echo("Nothing to do.")
        raise typer.Exit()

    if not yes and not typer.confirm("Continue?", default=False):
        typer.echo("Aborted.")
        raise typer.Exit()

    runner = TextExtractionRunner(
        source=s3_source,
        ledger=ledger,
        config=TextExtractionConfig(),
        writer=writer,
        metadata=metadata,
        filters=filters,
        force=force,
    )
    result = runner.run()
    _report_result(result)


def _report_result(result) -> None:
    """Print a summary of a TextExtractionResult."""
    typer.echo(f"Total:     {result.total}")
    if result.filtered_out:
        typer.echo(f"Filtered:  {result.filtered_out}")
    typer.echo(f"Processed: {result.processed}")
    typer.echo(f"Skipped:   {result.skipped}")
    typer.echo(f"Failed:    {result.failed}")
    if result.failed_keys:
        typer.echo(f"Failed keys: {', '.join(result.failed_keys)}")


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
