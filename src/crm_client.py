"""HTTP client for the standalone mock CRM with timeout and error handling."""

from __future__ import annotations

from typing import Any

import httpx

from src.errors import CRMError
from src.models import CRMLeadRecord, CRMLeadSubmission, CRMWriteResponse


class CRMClient:
    """Talks to the separate mock CRM HTTP service with explicit error semantics."""

    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: float = 3.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout_seconds,
            transport=self._transport,
        )

    def submit_lead(self, submission: CRMLeadSubmission) -> CRMWriteResponse:
        """Send an explicitly approved lead record to the mock CRM."""
        try:
            with self._client() as client:
                response = client.post(
                    "/leads",
                    json=submission.model_dump(mode="json"),
                )
        except httpx.TimeoutException as exc:
            raise CRMError(
                "CRM request timed out. The lead may already have been saved; "
                "retrying the exact same approved record is safe and will not create a duplicate.",
                status_code=504,
                code="crm_timeout",
                retryable=True,
                ambiguous_save=True,
            ) from exc
        except httpx.HTTPError as exc:
            raise CRMError(
                f"Could not reach the CRM service: {exc}",
                status_code=502,
                code="crm_connection_error",
                retryable=True,
                ambiguous_save=False,
            ) from exc

        if response.status_code == 504:
            raise CRMError(
                "CRM timed out while processing the request. The lead may already have been saved; "
                "retrying the exact same approved record is safe and will not create a duplicate.",
                status_code=504,
                code="crm_timeout",
                retryable=True,
                ambiguous_save=True,
                details={"crm_detail": _extract_detail(response)},
            )

        if response.status_code >= 500:
            raise CRMError(
                f"CRM rejected the request with HTTP {response.status_code}: {_extract_detail(response)}",
                status_code=502,
                code="crm_server_error",
                retryable=True,
                ambiguous_save=False,
            )

        if response.status_code >= 400:
            raise CRMError(
                f"CRM rejected the lead payload (HTTP {response.status_code}): {_extract_detail(response)}",
                status_code=422,
                code="crm_validation_error",
                retryable=False,
                ambiguous_save=False,
            )

        try:
            return CRMWriteResponse.model_validate(response.json())
        except Exception as exc:
            raise CRMError(
                f"CRM returned an unreadable response: {exc}",
                status_code=502,
                code="crm_invalid_response",
                retryable=True,
                ambiguous_save=True,
            ) from exc

    def list_leads(self) -> list[CRMLeadRecord]:
        try:
            with self._client() as client:
                response = client.get("/leads")
                response.raise_for_status()
            return [CRMLeadRecord.model_validate(item) for item in response.json()]
        except httpx.HTTPError as exc:
            raise CRMError(
                f"Failed to list leads from CRM: {exc}",
                status_code=502,
                code="crm_read_error",
                retryable=True,
            ) from exc

    def health(self) -> dict[str, Any]:
        try:
            with self._client() as client:
                response = client.get("/health")
                response.raise_for_status()
            return dict(response.json())
        except httpx.HTTPError as exc:
            raise CRMError(
                f"CRM health check failed: {exc}",
                status_code=502,
                code="crm_health_error",
                retryable=True,
            ) from exc


def _extract_detail(response: httpx.Response) -> str:
    try:
        data = response.json()
        if isinstance(data, dict) and "detail" in data:
            return str(data["detail"])
    except Exception:
        pass
    return response.text.strip() or "Unknown CRM error"
