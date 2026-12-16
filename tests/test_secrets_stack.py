import json

import pytest
from gds_idea_cdk_constructs import DeploymentEnvironment

from stacks.secrets import SecretsStack


@pytest.mark.parametrize(
    "environment,phase",
    [
        (DeploymentEnvironment.DEVELOPMENT, "dev"),
        (DeploymentEnvironment.PRODUCTION, "prod"),
    ],
)
def test_creates_four_secrets(synth, environment, phase):
    template = synth(SecretsStack, environment)
    template.resource_count_is("AWS::SecretsManager::Secret", 4)


@pytest.mark.parametrize(
    "environment,phase",
    [
        (DeploymentEnvironment.DEVELOPMENT, "dev"),
        (DeploymentEnvironment.PRODUCTION, "prod"),
    ],
)
def test_secret_names_follow_pattern(synth, environment, phase):
    template = synth(SecretsStack, environment)
    resources = template.find_resources("AWS::SecretsManager::Secret")
    for resource in resources.values():
        name = resource["Properties"]["Name"]
        assert name.startswith("dia-")
        assert name.endswith(f"-{phase}")


@pytest.mark.parametrize(
    "environment,phase,purpose",
    [
        (DeploymentEnvironment.DEVELOPMENT, "dev", "tavily"),
        (DeploymentEnvironment.DEVELOPMENT, "dev", "neptune-endpoint"),
        (DeploymentEnvironment.DEVELOPMENT, "dev", "aoss-endpoint"),
        (DeploymentEnvironment.PRODUCTION, "prod", "tavily"),
        (DeploymentEnvironment.PRODUCTION, "prod", "neptune-endpoint"),
        (DeploymentEnvironment.PRODUCTION, "prod", "aoss-endpoint"),
    ],
)
def test_expected_secret_exists(synth, environment, phase, purpose):
    template = synth(SecretsStack, environment)
    template.has_resource_properties(
        "AWS::SecretsManager::Secret",
        {"Name": f"dia-{purpose}-{phase}"},
    )


def test_there_is_no_kb_arns_secret(synth):
    """The agent gets its knowledge bases from the gateway, so no secret holds their IDs."""
    template = synth(SecretsStack)
    names = [r["Properties"]["Name"] for r in template.find_resources("AWS::SecretsManager::Secret").values()]

    assert not [name for name in names if "kb-arns" in name]
