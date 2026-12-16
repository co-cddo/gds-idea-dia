"""Preflight checks: can this process do what the pipeline needs?

`dia pipeline preflight` runs these checks, in order, and reports one line for
each. It is read-only: it only describes, lists and reads.

What is checked depends on where it runs:

- Anywhere (a laptop, or a task): identity, the runtime config, the ledger
  table, our buckets and access to the source data. These are what local runs
  and tasks both need.
- Inside an ECS task only: Neptune. Neptune is only reachable from inside the
  VPC, and only tasks talk to it, so a local run never checks it.

Each check returns a `CheckResult`. A check that cannot run because an earlier
one failed is reported as skipped, so one problem is not reported many times.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from gds_idea_cdk_constructs import DeploymentEnvironment

from dia.naming import REGION, Bucket, Names
from dia.runtime_config import RuntimeConfig, RuntimeConfigError
from dia.sources.definitions import graph_sources
from dia.sources.models import ResolvedLocation, resolve

# Buckets the buckets check heads: the ones the pipeline uses.
PREFLIGHT_BUCKETS: tuple[Bucket, ...] = (
    Bucket.TEXT_EXTRACTED,
    Bucket.CHUNKS,
    Bucket.GRAPH_RAW,
    Bucket.GRAPH_VALIDATED,
    Bucket.BATCH,
    Bucket.AGENT_REPORTS,
)

_CONNECT_TIMEOUT_SECONDS = 3

# ECS sets this variable in every task container (the task metadata endpoint):
# https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task-metadata-endpoint-v4-fargate.html
_ECS_TASK_MARKER = "ECS_CONTAINER_METADATA_URI_V4"


class Status(StrEnum):
    """Outcome of a check."""

    OK = "ok"
    FAIL = "fail"
    SKIP = "skip"


@dataclass(frozen=True)
class CheckResult:
    """The outcome of one check, with a short human-readable detail."""

    name: str
    status: Status
    detail: str


def _ok(name: str, detail: str) -> CheckResult:
    return CheckResult(name, Status.OK, detail)


def _fail(name: str, detail: str) -> CheckResult:
    return CheckResult(name, Status.FAIL, detail)


def _skip(name: str, detail: str) -> CheckResult:
    return CheckResult(name, Status.SKIP, detail)


def running_in_ecs_task() -> bool:
    """Whether this process is running inside an ECS task."""
    return bool(os.environ.get(_ECS_TASK_MARKER))


def check_identity(sts_client) -> tuple[CheckResult, DeploymentEnvironment | None]:
    """Who am I, and is it an environment we know?

    Args:
        sts_client: An STS client.

    Returns:
        The result, and the environment if the account is a known one (else None).
    """
    try:
        identity = sts_client.get_caller_identity()
    except (ClientError, BotoCoreError) as e:
        return _fail("identity", f"could not call STS (are your credentials valid?): {e}"), None

    account = identity["Account"]
    try:
        environment = DeploymentEnvironment.from_account_id(account)
    except ValueError:
        return _fail("identity", f"account {account} is not a known environment ({identity['Arn']})"), None

    return _ok("identity", f"{environment.short_name} (account {account}) as {identity['Arn']}"), environment


def check_runtime_config(names: Names, ssm_client=None) -> tuple[CheckResult, RuntimeConfig | None]:
    """Can the runtime config parameter be read and is it valid?

    Args:
        names: Names for the environment, used to build the parameter name.
        ssm_client: Optional injected SSM client (for testing).

    Returns:
        The result, and the config if it loaded (else None).
    """
    try:
        name = RuntimeConfig.parameter_name(names)
        config = RuntimeConfig.load_parameter(name, ssm_client=ssm_client)
    except RuntimeConfigError as e:
        return _fail("runtime config", str(e)), None

    return _ok("runtime config", f"{name}: Neptune {config.neptune_endpoint}, cluster {config.cluster_name}"), config


def check_ledger_table(names: Names, dynamodb_client) -> CheckResult:
    """Does the pipeline ledger table exist and can it be described?"""
    table = names("pipeline-ledger")
    try:
        status = dynamodb_client.describe_table(TableName=table)["Table"]["TableStatus"]
    except (ClientError, BotoCoreError) as e:
        return _fail("ledger table", f"{table}: {e}")
    return _ok("ledger table", f"{table} ({status})")


def check_bedrock_batch(bedrock_client) -> CheckResult:
    """Can Bedrock batch inference jobs be listed? Read only: it starts nothing."""
    try:
        bedrock_client.list_model_invocation_jobs(maxResults=1)
    except (ClientError, BotoCoreError) as e:
        return _fail("bedrock batch jobs", str(e))
    return _ok("bedrock batch jobs", "can list jobs")


def check_buckets(names: Names, s3_client) -> CheckResult:
    """Can every bucket the pipeline uses be reached?"""
    failures = []
    for bucket in PREFLIGHT_BUCKETS:
        name = names(bucket)
        try:
            s3_client.head_bucket(Bucket=name)
        except (ClientError, BotoCoreError) as e:
            failures.append(f"{name}: {e}")

    if failures:
        return _fail("buckets", "; ".join(failures))
    return _ok("buckets", f"all {len(PREFLIGHT_BUCKETS)} reachable")


def source_s3_client(
    role_arn: str | None, sts_client, session_name: str = "dia-preflight", config: Config | None = None
):
    """An S3 client that can read production source data.

    Without a role (production) it reads directly. With one (dev) it reads
    through that role.

    Args:
        role_arn: The cross-account role from the runtime config, or None.
        sts_client: An STS client, used to assume the role.
        session_name: Names the role session, which shows in CloudTrail.
        config: Client settings, for example a larger connection pool.

    Returns:
        A boto3 S3 client.

    Raises:
        ClientError: If the role cannot be assumed.
    """
    if role_arn is None:
        return boto3.client("s3", region_name=REGION, config=config)

    credentials = sts_client.assume_role(RoleArn=role_arn, RoleSessionName=session_name)["Credentials"]
    return boto3.client(
        "s3",
        region_name=REGION,
        aws_access_key_id=credentials["AccessKeyId"],
        aws_secret_access_key=credentials["SecretAccessKey"],
        aws_session_token=credentials["SessionToken"],
        config=config,
    )


def check_source_access(name: str, location: ResolvedLocation, role_arn: str | None, sts_client) -> CheckResult:
    """Can one object be listed from a source's real location?

    Args:
        name: The source's key.
        location: Where the source is read from in this environment.
        role_arn: The cross-account role from the runtime config, or None.
        sts_client: An STS client, used to assume the role.
    """
    check = f"source {name}"
    path = f"s3://{location.bucket}/{location.prefix}"

    if location.cross_account and role_arn is None:
        return _fail(check, f"{path} is read through the cross-account role, but the runtime config has none")

    via_role = role_arn if location.cross_account else None
    via = f" via {via_role}" if via_role else ""

    try:
        s3 = source_s3_client(via_role, sts_client)
        response = s3.list_objects_v2(Bucket=location.bucket, Prefix=location.prefix, MaxKeys=1)
    except (ClientError, BotoCoreError) as e:
        return _fail(check, f"could not list {path}{via}: {e}")

    found = "has objects" if response.get("KeyCount", 0) else "is empty"
    return _ok(check, f"{path} {found}{via}")


def _tcp_connect(host: str, port: int) -> str | None:
    """Try to open a TCP connection.

    Returns:
        None if it worked, otherwise why it did not, with what to check first.
    """
    try:
        with socket.create_connection((host, port), timeout=_CONNECT_TIMEOUT_SECONDS):
            return None
    except socket.gaierror:
        return (
            "could not resolve the hostname (is the endpoint in the runtime config right, and is this task in the VPC?)"
        )
    except ConnectionRefusedError:
        return "connection refused (nothing is listening on that port: check the port in the runtime config)"
    except TimeoutError:
        return (
            f"timed out after {_CONNECT_TIMEOUT_SECONDS}s (a stopped cluster looks like this: check it is running, "
            "then the task's subnet and security group)"
        )
    except OSError as e:
        return f"{str(e) or type(e).__name__} (check the task's subnet and security group)"


def check_neptune(
    config: RuntimeConfig,
    *,
    connect: Callable[[str, int], str | None] = _tcp_connect,
    client_factory: Callable[..., object] = boto3.client,
) -> CheckResult:
    """Is Neptune reachable, and does IAM authentication work?

    Only meaningful inside the VPC, so it is only run inside a task.

    Args:
        config: The runtime config, which holds the Neptune endpoint and port.
        connect: Opens a TCP connection to a host and port. Returns None if it worked,
            otherwise the reason it did not (replaceable for testing).
        client_factory: Builds the boto3 client used for the status call
            (replaceable for testing).

    Returns:
        The result of the check.
    """
    endpoint, port = config.neptune_endpoint, config.neptune_port

    problem = connect(endpoint, port)
    if problem is not None:
        return _fail("neptune", f"cannot connect to {endpoint}:{port}: {problem}")

    try:
        client = client_factory(
            "neptunedata",
            endpoint_url=f"https://{endpoint}:{port}",
            region_name=REGION,
            config=Config(retries={"total_max_attempts": 1}, connect_timeout=5, read_timeout=10),
        )
        status = client.get_engine_status()["status"]
    except (ClientError, BotoCoreError) as e:
        return _fail("neptune", f"connected to {endpoint}:{port} but the status call failed: {e}")

    return _ok("neptune", f"{endpoint}:{port} is {status}")


def run_preflight() -> list[CheckResult]:
    """Run every check that applies where this is running, and return the results."""
    in_task = running_in_ecs_task()
    region = {"region_name": REGION}
    sts = boto3.client("sts", **region)

    identity, environment = check_identity(sts)
    results = [identity]
    if environment is None:
        return [*results, *_skipped_after_identity(in_task)]

    names = Names(environment)
    config_result, config = check_runtime_config(names)
    results.append(config_result)
    results.append(check_ledger_table(names, boto3.client("dynamodb", **region)))
    results.append(check_buckets(names, boto3.client("s3", **region)))
    results.append(check_bedrock_batch(boto3.client("bedrock", **region)))
    results.extend(_check_sources(environment, config, sts))

    if in_task:
        results.append(check_neptune(config) if config else _skip("neptune", "needs the runtime config"))

    return results


def _check_sources(environment: DeploymentEnvironment, config: RuntimeConfig | None, sts_client) -> list[CheckResult]:
    """Check access to each graph source. One read through the cross-account role needs the runtime config."""
    results = []
    for name, source in graph_sources().items():
        location = resolve(source.location, environment)
        if location.cross_account and config is None:
            results.append(_skip(f"source {name}", "needs the runtime config"))
            continue
        role_arn = config.cross_account_role_arn if config else None
        results.append(check_source_access(name, location, role_arn, sts_client))
    return results


def _skipped_after_identity(in_task: bool) -> list[CheckResult]:
    reason = "needs a known environment"
    names = [
        "runtime config",
        "ledger table",
        "buckets",
        "bedrock batch jobs",
        *(f"source {s}" for s in graph_sources()),
    ]
    if in_task:
        names.append("neptune")
    return [_skip(name, reason) for name in names]
