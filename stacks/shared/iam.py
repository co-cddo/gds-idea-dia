"""IAM helpers shared by more than one stack."""

from __future__ import annotations

from collections.abc import Sequence

from aws_cdk import aws_iam as iam
from constructs import Construct

from config import AppConfig


def foundation_model_arn(region: str, model_id: str) -> str:
    """The ARN of a Bedrock foundation model. It has no account."""
    return f"arn:aws:bedrock:{region}::foundation-model/{model_id}"


def grant_bedrock_batch_jobs(
    grantee: iam.IGrantable,
    *,
    config: AppConfig,
    model_ids: Sequence[str],
    batch_role_arn: str,
) -> None:
    """Let `grantee` run and follow Bedrock batch inference jobs on `model_ids`.

    Creating a job needs the model and the job's own ARN. Reading a job needs its ARN. The role
    the job runs as is passed to Bedrock, and only to Bedrock. Stopping a job is not granted.

    Args:
        grantee: The role to grant to.
        config: The CDK config, for the region and account.
        model_ids: Foundation models the jobs may use.
        batch_role_arn: The role the jobs run as.
    """
    jobs = f"arn:aws:bedrock:{config.region}:{config.account_number}:model-invocation-job/*"
    grantee.grant_principal.add_to_principal_policy(
        iam.PolicyStatement(
            sid="CreateBatchJobs",
            actions=["bedrock:CreateModelInvocationJob"],
            resources=[jobs, *(foundation_model_arn(config.region, model_id) for model_id in model_ids)],
        )
    )
    grantee.grant_principal.add_to_principal_policy(
        iam.PolicyStatement(sid="ReadBatchJobs", actions=["bedrock:GetModelInvocationJob"], resources=[jobs])
    )
    grantee.grant_principal.add_to_principal_policy(
        iam.PolicyStatement(
            sid="ListBatchJobs",
            actions=["bedrock:ListModelInvocationJobs"],
            resources=["*"],  # The list action has no resource-level permissions.
        )
    )
    grantee.grant_principal.add_to_principal_policy(
        iam.PolicyStatement(
            sid="PassBatchRoleToBedrock",
            actions=["iam:PassRole"],
            resources=[batch_role_arn],
            conditions={"StringEquals": {"iam:PassedToService": "bedrock.amazonaws.com"}},
        )
    )


def permissions_boundary(scope: Construct, construct_id: str, *, config: AppConfig) -> iam.IManagedPolicy:
    """The account's `DenyUserPermissionsPolicy`, for use as a role's permissions boundary.

    The policy allows everything except creating and changing IAM users and
    access keys, so it removes nothing a pipeline role needs. It is the same
    boundary the CI deploy roles carry. To stop putting a boundary on this
    project's roles, remove the calls to this function.

    Args:
        scope: The construct to import the policy into.
        construct_id: ID for the imported policy. Must be unique within `scope`.
        config: The CDK config, for the account number.

    Returns:
        The imported managed policy.
    """
    return iam.ManagedPolicy.from_managed_policy_arn(
        scope,
        construct_id,
        f"arn:aws:iam::{config.account_number}:policy/DenyUserPermissionsPolicy",
    )
