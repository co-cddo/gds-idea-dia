"""IAM helpers shared by more than one stack."""

from __future__ import annotations

from collections.abc import Sequence

from aws_cdk import aws_iam as iam
from constructs import Construct

from config import AppConfig


def grant_bedrock_invoke(grantee: iam.IGrantable, *, region: str, model_ids: Sequence[str]) -> None:
    """Let `grantee` call `bedrock:InvokeModel` on `model_ids`, and no other model.

    Args:
        grantee: The role to grant to.
        region: The region the models are called in.
        model_ids: Foundation models, such as `ExtractionConfig().embeddings_model`.
    """
    grantee.grant_principal.add_to_principal_policy(
        iam.PolicyStatement(
            sid="InvokeEmbeddingModel",
            actions=["bedrock:InvokeModel"],
            resources=[f"arn:aws:bedrock:{region}::foundation-model/{model_id}" for model_id in model_ids],
        )
    )


_EU_PROFILE_PREFIX = "eu."


def _batch_model_arns(*, region: str, account: str, model_ids: Sequence[str]) -> list[str]:
    """The resources a batch job on each model is created against.

    A model with the `eu.` prefix is a cross-region inference profile. AWS asks for the profile itself, and for
    the foundation model in every region the profile may route to, so that one gets a `*` region.
    """
    arns: list[str] = []
    for model_id in model_ids:
        if model_id.startswith(_EU_PROFILE_PREFIX):
            arns.append(f"arn:aws:bedrock:{region}:{account}:inference-profile/{model_id}")
            arns.append(f"arn:aws:bedrock:*::foundation-model/{model_id.removeprefix(_EU_PROFILE_PREFIX)}")
        else:
            arns.append(f"arn:aws:bedrock:{region}::foundation-model/{model_id}")
    return arns


def grant_bedrock_batch(
    grantee: iam.IGrantable, *, region: str, account: str, batch_role_arn: str, model_ids: Sequence[str]
) -> None:
    """Let `grantee` start, check and stop Bedrock batch jobs on `model_ids`, handing the job `batch_role_arn`.

    It cannot list jobs, tag them, or call the models directly. A job is started with a role that Bedrock
    assumes to read and write the batch bucket, so `iam:PassRole` is allowed on that one role, and only to Bedrock.

    Args:
        grantee: The role to grant to.
        region: The region the jobs run in.
        account: The AWS account the jobs are created in.
        batch_role_arn: The batch service role (`StorageStack.batch_inference_role`).
        model_ids: The models a job may use, such as the approved extraction models.
    """
    jobs = f"arn:aws:bedrock:{region}:{account}:model-invocation-job/*"  # a job's ID is only known once it exists
    principal = grantee.grant_principal
    principal.add_to_principal_policy(
        iam.PolicyStatement(
            sid="CreateBatchJobs",
            actions=["bedrock:CreateModelInvocationJob"],
            resources=[jobs, *_batch_model_arns(region=region, account=account, model_ids=model_ids)],
        )
    )
    principal.add_to_principal_policy(
        iam.PolicyStatement(
            sid="ManageBatchJobs",
            actions=["bedrock:GetModelInvocationJob", "bedrock:StopModelInvocationJob"],
            resources=[jobs],
        )
    )
    principal.add_to_principal_policy(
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
