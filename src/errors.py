"""Consistent application error hierarchy."""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """Base application error carrying an HTTP status and machine-readable code."""

    status_code: int = 500
    code: str = "internal_error"

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error": {
                "code": self.code,
                "message": self.message,
            }
        }
        if self.details:
            payload["error"]["details"] = self.details
        return payload


class ConfigurationError(AppError):
    status_code = 500
    code = "configuration_error"


class RetrievalError(AppError):
    status_code = 500
    code = "retrieval_error"


class LLMError(AppError):
    status_code = 502
    code = "llm_error"


class DraftNotFoundError(AppError):
    status_code = 404
    code = "draft_not_found"


class ApprovalRequiredError(AppError):
    status_code = 403
    code = "approval_required"


class ApprovalHashMismatchError(AppError):
    status_code = 409
    code = "approval_hash_mismatch"


class InvalidOperatorError(AppError):
    status_code = 400
    code = "invalid_operator"


class CRMError(AppError):
    status_code = 502
    code = "crm_error"

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        code: str = "crm_error",
        retryable: bool = False,
        ambiguous_save: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        merged_details = dict(details or {})
        merged_details["retryable"] = retryable
        merged_details["ambiguous_save"] = ambiguous_save
        super().__init__(
            message,
            status_code=status_code,
            code=code,
            details=merged_details,
        )
        self.retryable = retryable
        self.ambiguous_save = ambiguous_save
