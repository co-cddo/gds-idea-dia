"""Connection to the AgentCore Gateway that serves the agent's data tools.

The gateway only accepts requests signed with AWS SigV4 (IAM auth). The MCP
client sends plain HTTP, so `gateway_transport` gives it an HTTP client that
signs every request with the current boto3 credentials.

The gateway is required: if it cannot be reached or a request cannot be signed,
the agent fails when it is built.
"""

from collections.abc import AsyncIterator, Generator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from functools import cache
from typing import Any

import boto3
import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from mcp.client.streamable_http import streamable_http_client

from dia.agent.config import settings
from dia.clients.session import get_session

SIGNING_NAME = "bedrock-agentcore"

# Bedrock rejects tool names longer than this.
MAX_TOOL_NAME_LENGTH = 64

# The MCP SDK's own defaults: 30 s for a request, 5 minutes between events on a stream.
_TIMEOUT = httpx.Timeout(30.0, read=300.0)

# The only request header that is signed besides the ones the signer adds itself.
_SIGNED_REQUEST_HEADERS = ("content-type",)

# Headers the signer produces, copied back onto the outgoing request.
_SIGNATURE_HEADERS = ("authorization", "x-amz-date", "x-amz-security-token")


class SigV4HttpxAuth(httpx.Auth):
    """Signs each httpx request with SigV4, reading credentials fresh every time.

    Reading the credentials per request keeps a long agent run working when the
    session's temporary credentials refresh.
    """

    requires_request_body = True

    def __init__(self, session: boto3.Session, *, service: str, region: str) -> None:
        """Create the signer.

        Args:
            session: boto3 session that supplies the credentials.
            service: SigV4 signing name of the target service.
            region: AWS region of the target endpoint.
        """
        self._session = session
        self._service = service
        self._region = region

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        """Add the SigV4 headers to `request` before it is sent.

        Raises:
            RuntimeError: If the session has no credentials. Nothing here catches it: it
                propagates through httpx and the MCP client, and surfaces when the agent is
                built (or as FAILED in `dia agent status`).
        """
        credentials = self._session.get_credentials()
        if credentials is None:
            raise RuntimeError("No AWS credentials found to sign the gateway request.")

        to_sign = AWSRequest(
            method=request.method,
            url=str(request.url),
            data=request.content,
            headers={name: request.headers[name] for name in _SIGNED_REQUEST_HEADERS if name in request.headers},
        )
        SigV4Auth(credentials.get_frozen_credentials(), self._service, self._region).add_auth(to_sign)

        for name in _SIGNATURE_HEADERS:
            if name in to_sign.headers:
                request.headers[name] = to_sign.headers[name]
        yield request


def gateway_url_parameter(gateway_name: str) -> str:
    """Return the SSM parameter name that holds a gateway's URL.

    Args:
        gateway_name: Name of the gateway, as deployed by gds-idea-agentcore-gateway.
    """
    return f"/gds-idea/gateways/{gateway_name}/url"


@cache
def gateway_url(gateway_name: str | None = None) -> str:
    """Read a gateway's URL from SSM Parameter Store, once per process.

    Args:
        gateway_name: Name of the gateway. Defaults to `settings.gateway_name`.

    Returns:
        The gateway's MCP endpoint URL.

    Raises:
        botocore.exceptions.ClientError: if the parameter is missing or unreadable.
    """
    ssm = get_session().client("ssm", region_name=settings.aws_region)
    name = gateway_name or settings.gateway_name
    return ssm.get_parameter(Name=gateway_url_parameter(name))["Parameter"]["Value"]


def gateway_transport() -> AbstractAsyncContextManager[tuple[Any, Any, Any]]:
    """Return an MCP streamable-HTTP transport to the gateway that signs each request.

    Strands calls this inside its background event loop, so the SSM lookup of the gateway URL
    runs there too. It counts towards the MCP client's start-up timeout.

    Returns:
        An async context manager, for `strands.tools.mcp.MCPClient` to use as its transport.
    """
    return _open_transport(gateway_url())


@asynccontextmanager
async def _open_transport(url: str) -> AsyncIterator[tuple[Any, Any, Any]]:
    auth = SigV4HttpxAuth(get_session(), service=SIGNING_NAME, region=settings.aws_region)
    # Redirects are not followed: httpx does not sign a redirected request again, and the
    # signature only covers the original URL. The gateway should not redirect.
    async with httpx.AsyncClient(auth=auth, follow_redirects=False, timeout=_TIMEOUT) as client:
        async with streamable_http_client(url, http_client=client) as streams:
            yield streams
