# SPDX-FileCopyrightText: 2026 AFKeeper contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Service-level errors mapped to HTTP responses in one place."""

from __future__ import annotations


class ServiceError(RuntimeError):
    status_code = 400
    code = "error"


class Unauthorized(ServiceError):
    status_code = 401
    code = "unauthorized"


class NotFound(ServiceError):
    status_code = 404
    code = "not_found"


class Conflict(ServiceError):
    status_code = 409
    code = "conflict"


class ReauthRequired(ServiceError):
    status_code = 409
    code = "reauth_required"


class UpstreamError(ServiceError):
    status_code = 502
    code = "upstream_unavailable"


class Forbidden(ServiceError):
    status_code = 403
    code = "forbidden"


class RateLimited(ServiceError):
    status_code = 429
    code = "rate_limited"
