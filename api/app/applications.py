"""Reads and writes of tracked applications, shared by the dashboard routes and the agent router.

Both routers answer with the same records and must refuse the same duplicates, so the queries live
here once rather than in each set of routes. Nothing in this module knows about HTTP: failures are
raised as the exceptions below, and each router decides what status code and body they become.
"""

import re
from datetime import UTC, datetime
from typing import Any

from beanie import PydanticObjectId
from pymongo.errors import DuplicateKeyError

from app.models import Application, Status
from app.schemas import ApplicationCreate, ApplicationRead, ApplicationUpdate


class ApplicationNotFound(Exception):
    """No application has the requested identifier."""


class DuplicateUrl(Exception):
    """Another application already tracks this posting link.

    Carries the link rather than the record that holds it. The refusal comes from the unique index,
    which names no document, and only a caller that wants the existing record needs to pay for the
    read that finds it.
    """

    def __init__(self, url: str) -> None:
        """Records the link that collided."""
        super().__init__("An application with this url is already tracked")
        self.url = url


async def list_applications(
    status: Status | None = None, search: str | None = None
) -> list[ApplicationRead]:
    """Returns tracked applications, most recently updated first, optionally filtered.

    ``search`` matches company, role or url, case insensitively. It is escaped before becoming a
    regular expression, so a term such as ``c++`` or a url with ``?`` in it is matched literally
    instead of being read as pattern syntax. A blank term filters nothing.

    The sort key is given as a string rather than ``-Application.updated_at`` because the operator
    form is not expressible in the type system: the attribute is annotated ``datetime``, which has
    no unary minus.
    """
    filters: dict[str, Any] = {}
    if status is not None:
        filters["status"] = status.value
    if search:
        pattern = {"$regex": re.escape(search), "$options": "i"}
        filters["$or"] = [{"company": pattern}, {"role": pattern}, {"url": pattern}]
    documents = await Application.find(filters).sort("-updated_at").to_list()
    return [ApplicationRead.model_validate(document) for document in documents]


async def find_by_url(url: str) -> ApplicationRead | None:
    """Returns the application tracking exactly this link, or None.

    A blank link is never a match, because the unique index exempts blanks: agency jobs and
    undisclosed employers are all stored with ``""``, and reporting one of them as the duplicate of
    another would refuse a record the database itself accepts.
    """
    if url == "":
        return None
    document = await Application.find_one(Application.url == url)
    return None if document is None else ApplicationRead.model_validate(document)


async def create_application(payload: ApplicationCreate) -> ApplicationRead:
    """Tracks a new application and returns it as stored.

    The document is re-read before being returned rather than serialised from memory. BSON stores
    milliseconds while Python holds microseconds, so the in-memory object does not match what a
    later read will produce, and a client comparing the two would see them differ.

    Both timestamps are set from one instant rather than left to their separate defaults, so a
    never-modified document satisfies ``created_at == updated_at``. Two independent calls can fall
    either side of a millisecond boundary and break that.

    The duplicate check is left to the unique index rather than a lookup before the insert: a
    lookup and an insert are two operations, and two requests arriving together both pass the
    lookup before either writes. Blank links are exempt, since a job from an agency or an
    undisclosed employer has none.

    Raises:
        DuplicateUrl: If another application already has this url.
        ApplicationNotFound: If the document cannot be read back, which should not occur.
    """
    now = datetime.now(UTC)
    try:
        document = await Application(
            **payload.model_dump(), created_at=now, updated_at=now
        ).insert()
    except DuplicateKeyError as error:
        raise DuplicateUrl(payload.url) from error
    stored = await Application.get(document.id)
    if stored is None:
        raise ApplicationNotFound("Application disappeared after creation")
    return ApplicationRead.model_validate(stored)


async def update_application(
    application_id: PydanticObjectId, payload: ApplicationUpdate
) -> ApplicationRead:
    """Applies changes to one application and returns it as stored.

    Only fields present in the request body are written, so omitting a field leaves it alone.
    ``updated_at`` is bumped here because MongoDB has no on-update mechanism and Beanie does not
    supply one; a write that skipped this would leave the sort order and the bot's staleness
    checks wrong.

    An empty body is accepted and changes nothing, including ``updated_at``: nothing was modified,
    so claiming otherwise would be a lie the dashboard sorts on.

    Moving ``url`` onto a link another application already holds is refused, for the same reason
    creation refuses one: it would turn two records into duplicates through the back door.

    Raises:
        ApplicationNotFound: If no application has this identifier.
        DuplicateUrl: If the new url is already tracked by another application.
    """
    changes = payload.model_dump(exclude_unset=True)
    document = await Application.get(application_id)
    if document is None:
        raise ApplicationNotFound("Application not found")

    if changes:
        try:
            await document.set({**changes, "updated_at": datetime.now(UTC)})
        except DuplicateKeyError as error:
            raise DuplicateUrl(str(changes.get("url", ""))) from error
        refreshed = await Application.get(application_id)
        if refreshed is None:
            raise ApplicationNotFound("Application disappeared during update")
        document = refreshed

    return ApplicationRead.model_validate(document)
