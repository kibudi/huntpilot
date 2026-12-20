"""Tests for the ``/api/agent`` router: the key check, and the routes behind it."""

from typing import Any

import pytest
from conftest import PAYLOAD, TEST_DB, create, require_test_database
from httpx import AsyncClient
from pydantic import SecretStr

from app.config import settings

AGENT_KEY = "test-agent-key-not-a-real-secret"
HEADERS = {"X-API-Key": AGENT_KEY}

AGENT_ROUTES = [
    ("GET", "/api/agent/applications"),
    ("GET", "/api/agent/applications/check?url=https://example.com/jobs/1"),
    ("POST", "/api/agent/applications"),
    ("PATCH", "/api/agent/applications/000000000000000000000000"),
    ("GET", "/api/agent/profile"),
    ("GET", "/api/agent/postings"),
]
"""Every agent route, so a route added without the router's key check fails the refusal tests."""


@pytest.fixture(autouse=True)
def agent_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configures a known key for every test, independent of whatever the local .env holds."""
    monkeypatch.setattr(settings, "huntpilot_agent_api_key", SecretStr(AGENT_KEY))


async def send(api: AsyncClient, method: str, path: str, **kwargs: Any) -> Any:
    """Sends one request with a body that would be valid for the route, so only the key can fail."""
    if method in {"POST", "PATCH"}:
        kwargs.setdefault("json", PAYLOAD if method == "POST" else {"notes": "x"})
    return await api.request(method, path, **kwargs)


@pytest.mark.parametrize(("method", "path"), AGENT_ROUTES)
async def test_request_without_key_is_rejected(api: AsyncClient, method: str, path: str) -> None:
    """No header is a 401 on every route, and nothing is written."""
    response = await send(api, method, path)
    assert response.status_code == 401
    assert (await api.get("/api/applications")).json() == []


@pytest.mark.parametrize(("method", "path"), AGENT_ROUTES)
async def test_request_with_wrong_key_is_rejected(
    api: AsyncClient, method: str, path: str
) -> None:
    """A wrong key, including the right one with a character missing, is a 401."""
    for wrong_key in ["nope", AGENT_KEY[:-1], AGENT_KEY + "x"]:
        response = await send(api, method, path, headers={"X-API-Key": wrong_key})
        assert response.status_code == 401


@pytest.mark.parametrize("unset_value", [None, SecretStr(""), SecretStr("   ")])
@pytest.mark.parametrize(("method", "path"), AGENT_ROUTES)
async def test_unset_key_refuses_everything(
    api: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    unset_value: SecretStr | None,
) -> None:
    """With no key configured, every agent route refuses, even a request sending some key."""
    monkeypatch.setattr(settings, "huntpilot_agent_api_key", unset_value)
    for headers in [{}, HEADERS, {"X-API-Key": ""}]:
        response = await send(api, method, path, headers=headers)
        assert response.status_code == 503


async def test_correct_key_succeeds(api: AsyncClient) -> None:
    """The right key reaches the route and gets the same application shape the dashboard gets."""
    created = await create(api)
    response = await api.get("/api/agent/applications", headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == [created]


async def test_key_never_appears_in_responses(api: AsyncClient) -> None:
    """Neither a refusal nor a success echoes the key back."""
    for headers in [{}, {"X-API-Key": "wrong"}, HEADERS]:
        response = await api.get("/api/agent/applications", headers=headers)
        assert AGENT_KEY not in response.text
        assert AGENT_KEY not in str(response.headers)


async def test_dashboard_routes_stay_open(api: AsyncClient) -> None:
    """Adding the agent router leaves the existing routes working with no key."""
    assert (await api.post("/api/applications", json=PAYLOAD)).status_code == 201
    assert (await api.get("/api/applications")).status_code == 200


async def test_create_duplicate_url_returns_existing_record(api: AsyncClient) -> None:
    """A second create with a tracked url is a 409 carrying the record that already has it."""
    first = await api.post("/api/agent/applications", json=PAYLOAD, headers=HEADERS)
    assert first.status_code == 201

    second = await api.post(
        "/api/agent/applications", json=PAYLOAD | {"company": "Other"}, headers=HEADERS
    )
    assert second.status_code == 409
    assert second.json()["detail"]["existing"] == first.json()
    assert len((await api.get("/api/applications")).json()) == 1


async def test_blank_url_records_can_be_created_twice(api: AsyncClient) -> None:
    """Blank urls never collide, matching the partial unique index."""
    for company in ["Agency A", "Agency B"]:
        response = await api.post(
            "/api/agent/applications",
            json=PAYLOAD | {"company": company, "url": ""},
            headers=HEADERS,
        )
        assert response.status_code == 201
    assert len((await api.get("/api/applications")).json()) == 2


async def test_check_finds_existing_url(api: AsyncClient) -> None:
    """A tracked url reports exists, with its record."""
    created = await create(api)
    response = await api.get(
        "/api/agent/applications/check", params={"url": PAYLOAD["url"]}, headers=HEADERS
    )
    assert response.status_code == 200
    assert response.json() == {"exists": True, "application": created}


async def test_check_reports_missing_url(api: AsyncClient) -> None:
    """An untracked url reports no duplicate, and a near-miss is not a match."""
    await create(api)
    for url in ["https://example.com/jobs/2", PAYLOAD["url"] + "/"]:
        response = await api.get(
            "/api/agent/applications/check", params={"url": url}, headers=HEADERS
        )
        assert response.json() == {"exists": False, "application": None}


async def test_check_blank_url_reports_no_duplicate(api: AsyncClient) -> None:
    """A blank or missing url is never a duplicate, even when blank-url records exist."""
    await create(api, url="")
    for params in [{"url": ""}, {}]:
        response = await api.get(
            "/api/agent/applications/check", params=params, headers=HEADERS
        )
        assert response.status_code == 200
        assert response.json() == {"exists": False, "application": None}


async def test_update_status_and_refresh_updated_at(api: AsyncClient) -> None:
    """A status change is stored and moves ``updated_at`` forward."""
    created = await create(api)
    response = await api.patch(
        f"/api/agent/applications/{created['id']}",
        json={"status": "interview", "notes": "Call on Monday", "applied_date": "2026-12-01"},
        headers=HEADERS,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "interview"
    assert body["notes"] == "Call on Monday"
    assert body["applied_date"] == "2026-12-01"
    assert body["updated_at"] > created["updated_at"]


@pytest.mark.parametrize("bad_status", ["hired", "APPLIED", "", None])
async def test_update_rejects_invalid_status(api: AsyncClient, bad_status: str | None) -> None:
    """A status outside the six states is a 422 and the record is unchanged."""
    created = await create(api)
    response = await api.patch(
        f"/api/agent/applications/{created['id']}",
        json={"status": bad_status},
        headers=HEADERS,
    )
    assert response.status_code == 422
    assert (await api.get("/api/applications")).json() == [created]


async def test_update_onto_tracked_url_returns_existing_record(api: AsyncClient) -> None:
    """Moving a url onto one another record holds is a 409 carrying that record."""
    holder = await create(api)
    mover = await create(api, url="https://example.com/jobs/2")
    response = await api.patch(
        f"/api/agent/applications/{mover['id']}",
        json={"url": PAYLOAD["url"]},
        headers=HEADERS,
    )
    assert response.status_code == 409
    assert response.json()["detail"]["existing"] == holder


async def test_update_unknown_id_is_404(api: AsyncClient) -> None:
    """An id that matches nothing is a 404."""
    response = await api.patch(
        "/api/agent/applications/000000000000000000000000",
        json={"status": "applied"},
        headers=HEADERS,
    )
    assert response.status_code == 404


async def test_list_filters_by_status_and_search(api: AsyncClient) -> None:
    """Status and search narrow the list, and search ignores case across company, role and url."""
    gong = await create(api, status="applied")
    wix = await create(
        api,
        company="Wix",
        role="Solutions Engineer",
        url="https://careers.wix.com/a?b=1",
        status="saved",
    )

    async def ids(**params: str) -> list[str]:
        """Returns the ids the agent list answers with for these filters."""
        response = await api.get("/api/agent/applications", params=params, headers=HEADERS)
        return [record["id"] for record in response.json()]

    assert await ids(status="applied") == [gong["id"]]
    assert await ids(search="GONG") == [gong["id"]]
    assert await ids(search="solutions") == [wix["id"]]
    assert await ids(search="careers.wix") == [wix["id"]]
    assert await ids(search="a?b=1") == [wix["id"]]
    assert await ids(search="wix", status="applied") == []
    assert sorted(await ids()) == sorted([gong["id"], wix["id"]])


async def test_profile_and_postings_are_read_only(api: AsyncClient) -> None:
    """The agent can read the profile and postings, and cannot write either."""
    profile = await api.get("/api/agent/profile", headers=HEADERS)
    assert profile.status_code == 200
    assert profile.json() == (await api.get("/api/profile")).json()

    postings = await api.get("/api/agent/postings", headers=HEADERS)
    assert postings.status_code == 200
    assert postings.json() == []

    put = await api.put("/api/agent/profile", json=profile.json(), headers=HEADERS)
    assert put.status_code == 405
    for method in ["POST", "DELETE"]:
        response = await api.request(method, "/api/agent/postings", headers=HEADERS)
        assert response.status_code == 405


@pytest.mark.parametrize("name", ["huntpilot", "production", ""])
def test_database_guard_refuses_non_test_names(name: str) -> None:
    """The conftest guard stops the run for any database not named as a test one."""
    with pytest.raises(pytest.UsageError):
        require_test_database(name)


def test_database_guard_accepts_the_suite_database() -> None:
    """The name the suite actually uses passes the guard."""
    require_test_database(TEST_DB)
