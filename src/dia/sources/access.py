"""S3 access for reading a source's documents.

A source bucket is read in one of two ways, decided by `ResolvedLocation.cross_account`:

- Directly, with the caller's own credentials. This is production, and any bucket of ours.
- Through the shared cross-account role, from dev. That role can read all of production,
  so the session is narrowed with a session policy to reading one bucket and prefix. The
  credentials come from a role chain, which lasts at most an hour, so they refresh
  themselves: a long run does not stop with `ExpiredToken`.
"""

from __future__ import annotations

import json
from typing import Any

import boto3
from botocore.config import Config
from botocore.credentials import RefreshableCredentials
from botocore.session import get_session

from dia.naming import REGION
from dia.sources.models import ResolvedLocation


def build_read_only_policy(bucket: str, prefix: str) -> dict[str, Any]:
    """The session policy that allows reading one bucket's objects under a prefix, and nothing else.

    A session policy only narrows what the role allows, so this cannot grant more than the
    role already has.

    Args:
        bucket: The bucket name.
        prefix: Only keys that start with this can be read or listed, for example `files/`.

    Returns:
        An IAM policy document: `s3:GetObject` on the keys under the prefix, and
        `s3:ListBucket` limited to the prefix.
    """
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "s3:GetObject",
                "Resource": f"arn:aws:s3:::{bucket}/{prefix}*",
            },
            {
                "Effect": "Allow",
                "Action": "s3:ListBucket",
                "Resource": f"arn:aws:s3:::{bucket}",
                "Condition": {"StringLike": {"s3:prefix": f"{prefix}*"}},
            },
        ],
    }


def narrowed_session(role_arn: str, sts_client: Any, location: ResolvedLocation, session_name: str) -> boto3.Session:
    """A boto3 session that reads one location through a role, and gets new credentials before they expire.

    Args:
        role_arn: The cross-account role to assume.
        sts_client: An STS client, used to assume the role now and again on each refresh.
        location: The only bucket and prefix the session can read.
        session_name: Names the role session, which shows in CloudTrail.

    Returns:
        A session whose credentials are assumed with a session policy from `build_read_only_policy`.

    Raises:
        botocore.exceptions.ClientError: If the role cannot be assumed, now or on a later refresh.
    """
    policy = json.dumps(build_read_only_policy(location.bucket, location.prefix))

    def fetch() -> dict[str, Any]:
        credentials = sts_client.assume_role(RoleArn=role_arn, RoleSessionName=session_name, Policy=policy)[
            "Credentials"
        ]
        return {
            "access_key": credentials["AccessKeyId"],
            "secret_key": credentials["SecretAccessKey"],
            "token": credentials["SessionToken"],
            "expiry_time": credentials["Expiration"].isoformat(),
        }

    refreshable = RefreshableCredentials.create_from_metadata(
        metadata=fetch(), refresh_using=fetch, method="sts-assume-role"
    )
    # boto3 has no public way to give a session refreshing credentials: this is the usual one. It is a private
    # attribute, so `tests/test_source_access.py` checks that credentials really are fetched again near expiry.
    botocore_session = get_session()
    botocore_session._credentials = refreshable  # noqa: SLF001
    return boto3.Session(botocore_session=botocore_session, region_name=REGION)


def reader_client(
    location: ResolvedLocation,
    role_arn: str | None,
    sts_client: Any,
    *,
    session_name: str,
    config: Config | None = None,
) -> Any:
    """An S3 client that reads one source location.

    Args:
        location: The resolved bucket and prefix to read.
        role_arn: The cross-account role from the runtime config. Needed only if
            `location.cross_account`, and ignored otherwise.
        sts_client: An STS client, used to assume the role.
        session_name: Names the role session, which shows in CloudTrail.
        config: Client settings, for example a larger connection pool.

    Returns:
        A boto3 S3 client. For a cross-account location it can only read that bucket and prefix.

    Raises:
        ValueError: If the location is cross-account and there is no role.
        botocore.exceptions.ClientError: If the role cannot be assumed.
    """
    if not location.cross_account:
        return boto3.client("s3", region_name=REGION, config=config)
    if role_arn is None:
        raise ValueError(
            f"s3://{location.bucket}/{location.prefix} is read through the cross-account role, but there is none"
        )
    return narrowed_session(role_arn, sts_client, location, session_name).client("s3", config=config)
