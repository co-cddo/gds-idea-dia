"""Tests for dia.agent.gateway: request signing and the gateway URL lookup."""

import re
from unittest.mock import MagicMock, patch

import boto3
import httpx
import pytest
from botocore.credentials import Credentials

from dia.agent import gateway
from dia.agent.gateway import SigV4HttpxAuth, gateway_transport, gateway_url, gateway_url_parameter

URL = "https://gw-abc.gateway.bedrock-agentcore.eu-west-2.amazonaws.com/mcp"


def _session(credentials: Credentials | None) -> MagicMock:
    session = MagicMock(spec=boto3.Session)
    session.get_credentials.return_value = credentials
    return session


def _sign(session, body: bytes = b'{"jsonrpc": "2.0"}') -> httpx.Request:
    request = httpx.Request("POST", URL, content=body, headers={"content-type": "application/json"})
    flow = SigV4HttpxAuth(session, "bedrock-agentcore", "eu-west-2").auth_flow(request)
    return next(flow)


def test_signs_with_sigv4_for_the_service_and_region():
    request = _sign(_session(Credentials("AKIDEXAMPLE", "secret")))

    authorization = request.headers["authorization"]
    assert authorization.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/eu-west-2/bedrock-agentcore/aws4_request" in authorization
    assert re.fullmatch(r"\d{8}T\d{6}Z", request.headers["x-amz-date"])


def test_session_token_is_sent_for_temporary_credentials():
    request = _sign(_session(Credentials("AKIDEXAMPLE", "secret", token="the-token")))

    assert request.headers["x-amz-security-token"] == "the-token"


def test_no_session_token_header_for_long_lived_credentials():
    request = _sign(_session(Credentials("AKIDEXAMPLE", "secret")))

    assert "x-amz-security-token" not in request.headers


def test_signature_depends_on_the_body():
    session = _session(Credentials("AKIDEXAMPLE", "secret"))

    one = _sign(session, b'{"id": 1}').headers["authorization"]
    two = _sign(session, b'{"id": 2}').headers["authorization"]

    signature = lambda value: value.rsplit("Signature=", 1)[1]  # noqa: E731
    assert signature(one) != signature(two)


def test_request_body_and_other_headers_are_left_alone():
    request = _sign(_session(Credentials("AKIDEXAMPLE", "secret")), b"payload")

    assert request.content == b"payload"
    assert request.headers["content-type"] == "application/json"


def test_credentials_are_read_for_every_request():
    session = _session(Credentials("AKIDEXAMPLE", "secret"))

    _sign(session)
    _sign(session)

    assert session.get_credentials.call_count == 2


def test_missing_credentials_raise_a_clear_error():
    with pytest.raises(RuntimeError, match="No AWS credentials"):
        _sign(_session(None))


def test_signer_asks_httpx_to_read_the_body_first():
    assert SigV4HttpxAuth.requires_request_body is True


def test_gateway_url_parameter_name():
    assert gateway_url_parameter("gds-idea-mcp") == "/gds-idea/gateways/gds-idea-mcp/url"


def test_gateway_url_reads_ssm_once_per_gateway():
    gateway_url.cache_clear()
    ssm = MagicMock()
    ssm.get_parameter.return_value = {"Parameter": {"Value": URL}}
    with patch.object(gateway, "get_session") as get_session:
        get_session.return_value.client.return_value = ssm

        assert gateway_url("gds-idea-mcp") == URL
        assert gateway_url("gds-idea-mcp") == URL

    ssm.get_parameter.assert_called_once_with(Name="/gds-idea/gateways/gds-idea-mcp/url")
    gateway_url.cache_clear()


def test_gateway_transport_looks_up_the_url_before_opening():
    with (
        patch.object(gateway, "gateway_url", return_value=URL) as lookup,
        patch.object(gateway, "_open_transport") as op,
    ):
        gateway_transport()

    lookup.assert_called_once_with()
    op.assert_called_once_with(URL)


def test_gateway_transport_uses_a_given_url_without_ssm():
    with patch.object(gateway, "gateway_url") as lookup, patch.object(gateway, "_open_transport") as op:
        gateway_transport("https://example.test/mcp")

    lookup.assert_not_called()
    op.assert_called_once_with("https://example.test/mcp")
