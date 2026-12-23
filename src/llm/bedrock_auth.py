"""Sign the final HTTPX request, including the exact JSON bytes sent to AWS."""

from __future__ import annotations

from typing import Any

import httpx

from src.llm.native_types import (
    DeploymentSpec,
    NativeAuthenticationError,
    NativeConfigError,
)


def bedrock_request_auth(
    entry: DeploymentSpec, secrets: list[str], target: str
) -> dict[str, Any]:
    """Keep the HTTP client's default auth for all other routes."""
    if entry.auth_mode != "bedrock_sigv4":
        return {}

    def sign(request: httpx.Request) -> httpx.Request:
        if (
            str(request.url) != target
            or request.url.scheme != "https"
            or request.url.host != httpx.URL(entry.endpoint_url).host
            or request.headers["host"] != request.url.host
        ):
            raise NativeConfigError(
                "Bedrock signing destination changed", provider=entry.provider
            )
        if "authorization" in request.headers:
            return request
        try:
            from botocore.auth import SigV4Auth
            from botocore.awsrequest import AWSRequest
            from botocore.exceptions import BotoCoreError, ClientError
            from botocore.session import get_session
        except ImportError:
            raise NativeConfigError(
                "Install botocore to use Bedrock with AWS credentials.",
                provider=entry.provider,
                error_code="bedrock_auth_dependency_missing",
            ) from None

        region = request.url.host.split(".")[1]
        service = "bedrock-mantle" if entry.provider == "bedrock_mantle" else "bedrock"
        try:
            credentials = get_session().get_credentials()
            if credentials is None:
                raise NativeAuthenticationError("AWS credentials unavailable")
            frozen = credentials.get_frozen_credentials()
            aws_request = AWSRequest(
                method=request.method,
                url=str(request.url),
                data=request.content,
                headers={"Content-Type": request.headers["content-type"]},
            )
            SigV4Auth(frozen, service, region).add_auth(aws_request)
        except (BotoCoreError, ClientError, OSError, ValueError):
            raise NativeAuthenticationError(
                "Could not sign the Bedrock request. Check the active AWS profile or role.",
                provider=entry.provider,
                status_code=401,
                error_code="bedrock_credentials_unavailable",
            ) from None
        request.headers.update(dict(aws_request.headers))
        secrets.extend([frozen.access_key, request.headers["authorization"]])
        if frozen.token:
            secrets.append(frozen.token)
        return request

    return {"auth": sign}
