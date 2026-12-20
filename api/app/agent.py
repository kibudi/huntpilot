"""Routes for an external agent, under ``/api/agent`` and behind an API key.

A separate router rather than a key on the existing routes, so the dashboard keeps working on this
machine exactly as before, with no key, while anything reaching the API from another device has to
present one. Every route here inherits the key check from the router, including the read-only
profile and postings routes that ``main`` registers onto it.

A conflict answers with the existing record, not only a message. An agent that is told "already
tracked" needs the record's id to update it instead, and without it would have to list and search
for something the server already knew.
"""

import hmac
from http import HTTPStatus

from beanie import PydanticObjectId
from fastapi import APIRouter, HTTPException, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel

from app import applications as application_store
from app.applications import ApplicationNotFound, DuplicateUrl
from app.config import settings
from app.models import Status
from app.schemas import ApplicationCreate, ApplicationRead, ApplicationUpdate

agent_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
"""Reads ``X-API-Key``. ``auto_error`` is off so every refusal comes from one place."""


async def require_agent_key(provided_key: str | None = Security(agent_key_header)) -> None:
    """Refuses the request unless it carries the configured agent key.

    The expected key is read per request rather than at import, so setting or rotating it takes
    effect on restart without a code path that caches a stale value, and tests can set it directly.

    The comparison is ``hmac.compare_digest`` over bytes, which takes the same time whether the
    first or the last character differs, so response timing reveals nothing about how close a guess
    was. Neither the expected nor the provided key ever appears in a response or a log line.

    Raises:
        HTTPException: 503 if no key is configured, so the agent routes stay closed by default.
        HTTPException: 401 if the key is missing or wrong.
    """
    configured_key = settings.huntpilot_agent_api_key
    expected_key = "" if configured_key is None else configured_key.get_secret_value()
    if expected_key.strip() == "":
        raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE, "Agent access is not configured")
    if provided_key is None or not hmac.compare_digest(
        provided_key.encode("utf-8"), expected_key.encode("utf-8")
    ):
        raise HTTPException(
            HTTPStatus.UNAUTHORIZED,
            "Missing or invalid API key",
            headers={"WWW-Authenticate": "ApiKey"},
        )


router = APIRouter(
    prefix="/api/agent", tags=["agent"], dependencies=[Security(require_agent_key)]
)


class DuplicateCheck(BaseModel):
    """Whether a posting link is already tracked, and the record that tracks it if so."""

    exists: bool
    application: ApplicationRead | None


async def conflict_with_existing(error: DuplicateUrl) -> HTTPException:
    """Builds the 409 for a colliding url, carrying the record that already holds it.

    The record is read after the refusal rather than before the write, because the unique index is
    what decides. ``existing`` can still come back null if that record was deleted in between.
    """
    existing = await application_store.find_by_url(error.url)
    return HTTPException(
        HTTPStatus.CONFLICT,
        {
            "message": str(error),
            "existing": None if existing is None else existing.model_dump(mode="json"),
        },
    )


@router.get("/applications")
async def list_applications(
    status: Status | None = None, search: str | None = None
) -> list[ApplicationRead]:
    """Returns tracked applications, filtered by status and a case-insensitive search term.

    ``search`` matches company, role or url. Both filters are optional and combine with AND.
    """
    return await application_store.list_applications(status=status, search=search)


@router.get("/applications/check")
async def check_application(url: str = "") -> DuplicateCheck:
    """Reports whether an application with exactly this url exists, for a check before applying.

    A blank or missing url always reports no duplicate, matching the unique index, which lets any
    number of blank-url records coexist.
    """
    existing = await application_store.find_by_url(url)
    return DuplicateCheck(exists=existing is not None, application=existing)


@router.post("/applications", status_code=HTTPStatus.CREATED)
async def create_application(payload: ApplicationCreate) -> ApplicationRead:
    """Tracks a new application and returns it as stored.

    Raises:
        HTTPException: 409 with the existing record if the url is already tracked.
        HTTPException: 404 if the document cannot be read back, which should not occur.
    """
    try:
        return await application_store.create_application(payload)
    except DuplicateUrl as error:
        raise await conflict_with_existing(error) from error
    except ApplicationNotFound as error:
        raise HTTPException(HTTPStatus.NOT_FOUND, str(error)) from error


@router.patch("/applications/{application_id}")
async def update_application(
    application_id: PydanticObjectId, payload: ApplicationUpdate
) -> ApplicationRead:
    """Changes the fields sent, refreshes ``updated_at``, and returns the application as stored.

    Status values are checked by ``ApplicationUpdate``, so anything outside the six states is a 422.

    Raises:
        HTTPException: 404 if no application has this identifier.
        HTTPException: 409 with the existing record if the new url is already tracked.
    """
    try:
        return await application_store.update_application(application_id, payload)
    except ApplicationNotFound as error:
        raise HTTPException(HTTPStatus.NOT_FOUND, str(error)) from error
    except DuplicateUrl as error:
        raise await conflict_with_existing(error) from error
