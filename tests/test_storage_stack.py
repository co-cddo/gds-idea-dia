import pytest
from aws_cdk import assertions
from gds_idea_cdk_constructs import DeploymentEnvironment

from stacks.storage import StorageStack


@pytest.mark.parametrize(
    "environment,phase",
    [
        (DeploymentEnvironment.DEVELOPMENT, "dev"),
        (DeploymentEnvironment.PRODUCTION, "prod"),
    ],
)
def test_creates_eleven_buckets(synth, environment, phase):
    template = synth(StorageStack, environment)
    template.resource_count_is("AWS::S3::Bucket", 11)


@pytest.mark.parametrize(
    "environment,phase",
    [
        (DeploymentEnvironment.DEVELOPMENT, "dev"),
        (DeploymentEnvironment.PRODUCTION, "prod"),
    ],
)
def test_creates_the_old_and_the_pipeline_ledger_tables(synth, environment, phase):
    template = synth(StorageStack, environment)
    template.resource_count_is("AWS::DynamoDB::Table", 2)


@pytest.mark.parametrize(
    "environment,phase",
    [
        (DeploymentEnvironment.DEVELOPMENT, "dev"),
        (DeploymentEnvironment.PRODUCTION, "prod"),
    ],
)
def test_bucket_names_follow_pattern(synth, environment, phase):
    template = synth(StorageStack, environment)
    resources = template.find_resources("AWS::S3::Bucket")
    for resource in resources.values():
        name = resource["Properties"]["BucketName"]
        assert name.startswith("gds-idea-dia-")
        assert name.endswith(f"-{phase}")


@pytest.mark.parametrize(
    "environment,phase,purpose",
    [
        (DeploymentEnvironment.DEVELOPMENT, "dev", "text-extracted"),
        (DeploymentEnvironment.DEVELOPMENT, "dev", "chunks"),
        (DeploymentEnvironment.DEVELOPMENT, "dev", "graph-raw"),
        (DeploymentEnvironment.DEVELOPMENT, "dev", "graph-validated"),
        (DeploymentEnvironment.DEVELOPMENT, "dev", "batch"),
        (DeploymentEnvironment.DEVELOPMENT, "dev", "agent-reports"),
        (DeploymentEnvironment.DEVELOPMENT, "dev", "dbr-reports"),
        (DeploymentEnvironment.DEVELOPMENT, "dev", "sr25-bids"),
        (DeploymentEnvironment.DEVELOPMENT, "dev", "sr21-bids"),
        (DeploymentEnvironment.DEVELOPMENT, "dev", "nao-reports"),
        (DeploymentEnvironment.DEVELOPMENT, "dev", "reports"),
        (DeploymentEnvironment.PRODUCTION, "prod", "text-extracted"),
        (DeploymentEnvironment.PRODUCTION, "prod", "chunks"),
        (DeploymentEnvironment.PRODUCTION, "prod", "graph-raw"),
        (DeploymentEnvironment.PRODUCTION, "prod", "graph-validated"),
        (DeploymentEnvironment.PRODUCTION, "prod", "batch"),
        (DeploymentEnvironment.PRODUCTION, "prod", "agent-reports"),
        (DeploymentEnvironment.PRODUCTION, "prod", "dbr-reports"),
        (DeploymentEnvironment.PRODUCTION, "prod", "sr25-bids"),
        (DeploymentEnvironment.PRODUCTION, "prod", "sr21-bids"),
        (DeploymentEnvironment.PRODUCTION, "prod", "nao-reports"),
        (DeploymentEnvironment.PRODUCTION, "prod", "reports"),
    ],
)
def test_expected_bucket_exists(synth, environment, phase, purpose):
    template = synth(StorageStack, environment)
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {"BucketName": f"gds-idea-dia-{purpose}-{phase}"},
    )


def test_batch_bucket_has_lifecycle_rule(synth):
    template = synth(StorageStack)
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "BucketName": "gds-idea-dia-batch-dev",
            "LifecycleConfiguration": assertions.Match.any_value(),
        },
    )


@pytest.mark.parametrize(
    "purpose",
    [
        "text-extracted",
        "chunks",
        "graph-raw",
        "graph-validated",
        "agent-reports",
        "dbr-reports",
        "sr25-bids",
        "sr21-bids",
        "nao-reports",
        "reports",
    ],
)
def test_data_buckets_are_versioned(synth, purpose):
    template = synth(StorageStack)
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "BucketName": f"gds-idea-dia-{purpose}-dev",
            "VersioningConfiguration": {"Status": "Enabled"},
        },
    )


@pytest.mark.parametrize("environment", [DeploymentEnvironment.DEVELOPMENT, DeploymentEnvironment.PRODUCTION])
def test_dbr_reports_bucket_is_retained(synth, environment):
    phase = environment.short_name
    template = synth(StorageStack, environment)
    buckets = template.find_resources(
        "AWS::S3::Bucket",
        {"Properties": {"BucketName": f"gds-idea-dia-dbr-reports-{phase}"}},
    )
    (bucket,) = buckets.values()
    assert bucket["DeletionPolicy"] == "Retain"
    assert bucket["UpdateReplacePolicy"] == "Retain"


def test_dbr_reports_bucket_is_private_and_encrypted(synth):
    template = synth(StorageStack)
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "BucketName": "gds-idea-dia-dbr-reports-dev",
            "BucketEncryption": {
                "ServerSideEncryptionConfiguration": [
                    {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}},
                ]
            },
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            },
        },
    )


# --- Ledger table ---


@pytest.mark.parametrize(
    "environment,phase",
    [
        (DeploymentEnvironment.DEVELOPMENT, "dev"),
        (DeploymentEnvironment.PRODUCTION, "prod"),
    ],
)
def test_ledger_table_name_follows_pattern(synth, environment, phase):
    template = synth(StorageStack, environment)
    template.has_resource_properties(
        "AWS::DynamoDB::Table",
        {"TableName": f"dia-ledger-{phase}"},
    )


def test_ledger_table_has_pay_per_request(synth):
    template = synth(StorageStack)
    template.has_resource_properties(
        "AWS::DynamoDB::Table",
        {"BillingMode": "PAY_PER_REQUEST"},
    )


def test_ledger_table_has_point_in_time_recovery(synth):
    template = synth(StorageStack)
    template.has_resource_properties(
        "AWS::DynamoDB::Table",
        {"PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True}},
    )


def test_ledger_table_partition_key(synth):
    template = synth(StorageStack)
    template.has_resource_properties(
        "AWS::DynamoDB::Table",
        {
            "KeySchema": [{"AttributeName": "document_key", "KeyType": "HASH"}],
            "AttributeDefinitions": [{"AttributeName": "document_key", "AttributeType": "S"}],
        },
    )


def _pipeline_ledger(template) -> dict:
    tables = template.find_resources(
        "AWS::DynamoDB::Table",
        {"Properties": {"TableName": assertions.Match.string_like_regexp("^dia-pipeline-ledger-")}},
    )
    (table,) = tables.values()
    return table


@pytest.mark.parametrize(
    "environment,phase",
    [
        (DeploymentEnvironment.DEVELOPMENT, "dev"),
        (DeploymentEnvironment.PRODUCTION, "prod"),
    ],
)
def test_pipeline_ledger_table_name_follows_pattern(synth, environment, phase):
    template = synth(StorageStack, environment)
    template.has_resource_properties("AWS::DynamoDB::Table", {"TableName": f"dia-pipeline-ledger-{phase}"})


def test_pipeline_ledger_table_is_keyed_by_source_and_stage_then_document_and_version(synth):
    table = _pipeline_ledger(synth(StorageStack))["Properties"]
    assert table["KeySchema"] == [
        {"AttributeName": "pk", "KeyType": "HASH"},
        {"AttributeName": "sk", "KeyType": "RANGE"},
    ]


def test_pipeline_ledger_table_is_on_demand_with_point_in_time_recovery_and_is_kept(synth):
    table = _pipeline_ledger(synth(StorageStack))
    assert table["Properties"]["BillingMode"] == "PAY_PER_REQUEST"
    assert table["Properties"]["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": True}
    assert table["DeletionPolicy"] == "Retain"


# --- Batch inference role ---


@pytest.mark.parametrize(
    "environment,phase",
    [
        (DeploymentEnvironment.DEVELOPMENT, "dev"),
        (DeploymentEnvironment.PRODUCTION, "prod"),
    ],
)
def test_batch_inference_role_name_follows_pattern(synth, environment, phase):
    template = synth(StorageStack, environment)
    template.has_resource_properties(
        "AWS::IAM::Role",
        {"RoleName": f"dia-batch-inference-{phase}"},
    )


def test_batch_inference_role_trust_policy(synth):
    template = synth(StorageStack)
    template.has_resource_properties(
        "AWS::IAM::Role",
        {
            "AssumeRolePolicyDocument": {
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"Service": "bedrock.amazonaws.com"},
                        "Action": "sts:AssumeRole",
                        "Condition": {"StringEquals": {"aws:SourceAccount": "992382722318"}},
                    }
                ],
            }
        },
    )


def test_batch_inference_role_has_permissions_boundary(synth):
    template = synth(StorageStack)
    template.has_resource_properties(
        "AWS::IAM::Role",
        {"PermissionsBoundary": "arn:aws:iam::992382722318:policy/DenyUserPermissionsPolicy"},
    )


def test_batch_inference_role_grants_access_to_batch_bucket(synth):
    template = synth(StorageStack)

    buckets = template.find_resources("AWS::S3::Bucket")
    (batch_bucket_id,) = [
        logical_id
        for logical_id, resource in buckets.items()
        if resource["Properties"]["BucketName"] == "gds-idea-dia-batch-dev"
    ]

    policies = template.find_resources("AWS::IAM::Policy")
    (policy,) = [
        p for p in policies.values() if p["Properties"]["PolicyName"].startswith("BatchInferenceRoleDefaultPolicy")
    ]
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    (statement,) = [s for s in statements if s.get("Action") not in ("bedrock:InvokeModel", ["bedrock:InvokeModel"])]
    resources = statement["Resource"]

    assert statement["Effect"] == "Allow"
    assert resources[0] == {"Fn::GetAtt": [batch_bucket_id, "Arn"]}
    assert resources[1] == {"Fn::Join": ["", [{"Fn::GetAtt": [batch_bucket_id, "Arn"]}, "/*"]]}


def test_batch_inference_role_can_only_invoke_the_embedding_model(synth):
    template = synth(StorageStack)

    policies = template.find_resources("AWS::IAM::Policy")
    (policy,) = [
        p for p in policies.values() if p["Properties"]["PolicyName"].startswith("BatchInferenceRoleDefaultPolicy")
    ]
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    (statement,) = [s for s in statements if s.get("Sid") == "InvokeBatchModels"]

    assert statement["Effect"] == "Allow"
    assert statement["Action"] == "bedrock:InvokeModel"
    assert statement["Resource"] == "arn:aws:bedrock:eu-west-2::foundation-model/amazon.titan-embed-text-v2:0"


@pytest.mark.parametrize(
    "environment,phase",
    [
        (DeploymentEnvironment.DEVELOPMENT, "dev"),
        (DeploymentEnvironment.PRODUCTION, "prod"),
    ],
)
def test_chunks_bucket_is_kept_when_the_stack_goes(synth, environment, phase):
    template = synth(StorageStack, environment)

    (bucket,) = template.find_resources(
        "AWS::S3::Bucket", {"Properties": {"BucketName": f"gds-idea-dia-chunks-{phase}"}}
    ).values()

    assert bucket["DeletionPolicy"] == "Retain"
    assert bucket["UpdateReplacePolicy"] == "Retain"


def test_outputs_batch_inference_role_arn(synth):
    template = synth(StorageStack)
    outputs = template.find_outputs("*")
    assert any("BatchInferenceRoleArn" in key for key in outputs)


SOURCE_BUCKETS = ["sr25-bids", "sr21-bids", "nao-reports", "reports"]


@pytest.mark.parametrize("environment", [DeploymentEnvironment.DEVELOPMENT, DeploymentEnvironment.PRODUCTION])
@pytest.mark.parametrize("purpose", SOURCE_BUCKETS)
def test_source_buckets_are_retained(synth, environment, purpose):
    phase = environment.short_name
    template = synth(StorageStack, environment)
    buckets = template.find_resources(
        "AWS::S3::Bucket", {"Properties": {"BucketName": f"gds-idea-dia-{purpose}-{phase}"}}
    )

    assert len(buckets) == 1
    (bucket,) = buckets.values()
    assert bucket["DeletionPolicy"] == "Retain"
    assert bucket["UpdateReplacePolicy"] == "Retain"


@pytest.mark.parametrize("purpose", SOURCE_BUCKETS)
def test_source_buckets_are_private_and_encrypted(synth, purpose):
    template = synth(StorageStack)
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "BucketName": f"gds-idea-dia-{purpose}-dev",
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            },
            "BucketEncryption": assertions.Match.any_value(),
        },
    )
