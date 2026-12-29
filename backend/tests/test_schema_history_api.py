"""WP14 isolated authenticated historical API regression coverage."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID

import pytest

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.dependencies.auth import require_authenticated_session
from app.api.routes import schema_history as routes
from app.db.session import get_db


SOURCE = UUID(int=301)
USER = UUID(int=101)
FIRST = UUID(int=401)
SECOND = UUID(int=402)
BASE = f"/api/v1/schema-history/{SOURCE}"


@pytest.fixture
def context():
    application = FastAPI()
    application.include_router(
        routes.router,
        prefix="/api/v1/schema-history",
    )

    db = MagicMock()

    def authentication():
        return SimpleNamespace(
            user=SimpleNamespace(id=USER)
        )

    def database():
        return db

    application.dependency_overrides[
        require_authenticated_session
    ] = authentication

    application.dependency_overrides[get_db] = database

    with TestClient(application) as client:
        yield SimpleNamespace(
            app=application,
            client=client,
            db=db,
        )


def scan(scan_id=FIRST):
    now = datetime.now(timezone.utc)

    return {
        "scan_id": scan_id,
        "data_source_id": SOURCE,
        "previous_scan_id": None,
        "started_at": now,
        "completed_at": now,
        "created_at": now,
        "format_version": "1.0",
    }


def test_history_api_list(context, monkeypatch):
    service = MagicMock(
        return_value={
            "data_source_id": SOURCE,
            "offset": 0,
            "limit": 25,
            "total": 1,
            "items": [scan()],
        }
    )

    monkeypatch.setattr(routes, "list_schema_history", service)

    response = context.client.get(BASE)

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.headers["cache-control"] == "no-store"

    service.assert_called_once_with(
        context.db,
        user_id=USER,
        data_source_id=SOURCE,
        offset=0,
        limit=25,
    )


def test_history_api_pagination(context, monkeypatch):
    service = MagicMock(
        return_value={
            "data_source_id": SOURCE,
            "offset": 10,
            "limit": 5,
            "total": 0,
            "items": [],
        }
    )

    monkeypatch.setattr(routes, "list_schema_history", service)

    response = context.client.get(
        BASE,
        params={"offset": 10, "limit": 5},
    )

    assert response.status_code == 200
    assert service.call_args.kwargs["offset"] == 10
    assert service.call_args.kwargs["limit"] == 5


def test_history_api_detail(context, monkeypatch):
    service = MagicMock(
        return_value={
            "scan": scan(),
            "object_count": 0,
            "field_count": 0,
            "objects": [],
        }
    )

    monkeypatch.setattr(routes, "get_schema_snapshot", service)

    response = context.client.get(f"{BASE}/{FIRST}")

    assert response.status_code == 200
    assert response.json()["scan"]["scan_id"] == str(FIRST)
    assert response.headers["cache-control"] == "no-store"

    service.assert_called_once_with(
        context.db,
        user_id=USER,
        data_source_id=SOURCE,
        scan_id=FIRST,
    )


def test_history_api_compare(context, monkeypatch):
    service = MagicMock(
        return_value={
            "data_source_id": SOURCE,
            "previous_scan_id": FIRST,
            "current_scan_id": SECOND,
            "total": 0,
            "offset": 0,
            "limit": 25,
            "severity": {
                "high": 0,
                "medium": 0,
                "informational": 0,
            },
            "changes": [],
        }
    )

    monkeypatch.setattr(routes, "compare_schema_history", service)

    response = context.client.get(
        f"{BASE}/compare",
        params={
            "previous_scan_id": str(FIRST),
            "current_scan_id": str(SECOND),
        },
    )

    assert response.status_code == 200
    assert response.json()["total"] == 0
    assert response.headers["cache-control"] == "no-store"
    assert service.call_args.kwargs["user_id"] == USER
    assert service.call_args.kwargs["previous_scan_id"] == FIRST
    assert service.call_args.kwargs["current_scan_id"] == SECOND


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": -1},
        {"limit": 101},
        {"offset": -1},
        {"offset": 1000001},
        {"limit": "invalid"},
    ],
)
def test_history_api_invalid_pagination(context, params):
    response = context.client.get(BASE, params=params)

    assert response.status_code == 422


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/schema-history/invalid",
        f"{BASE}/invalid",
        f"{BASE}/compare",
    ],
)
def test_history_api_invalid_identifiers(context, path):
    response = context.client.get(path)

    assert response.status_code == 422


@pytest.mark.parametrize(
    "method",
    ["POST", "PUT", "PATCH", "DELETE"],
)
def test_history_api_write_methods_rejected(context, method):
    response = context.client.request(method, BASE)

    assert response.status_code == 405


@pytest.mark.parametrize(
    "path",
    [
        BASE,
        f"{BASE}/{FIRST}",
        f"{BASE}/compare?previous_scan_id={FIRST}&current_scan_id={SECOND}",
    ],
)
def test_history_api_authentication_required(context, path):
    def deny():
        raise HTTPException(
            status_code=401,
            detail="Authentication required.",
        )

    context.app.dependency_overrides[
        require_authenticated_session
    ] = deny

    response = context.client.get(path)

    assert response.status_code == 401


@pytest.mark.parametrize(
    ("service_name", "path"),
    [
        ("list_schema_history", BASE),
        ("get_schema_snapshot", f"{BASE}/{FIRST}"),
        (
            "compare_schema_history",
            f"{BASE}/compare?previous_scan_id={FIRST}&current_scan_id={SECOND}",
        ),
    ],
)
def test_history_api_authorization_denied(
    context, monkeypatch, service_name, path
):
    service = MagicMock(
        side_effect=HTTPException(
            status_code=404,
            detail="Schema history not found.",
        )
    )

    monkeypatch.setattr(routes, service_name, service)

    response = context.client.get(path)

    assert response.status_code == 404
    assert response.json() == {
        "detail": "Schema history not found."
    }


def test_history_api_openapi_routes(context):
    paths = context.app.openapi()["paths"]

    assert len(paths) == 3

    for definition in paths.values():
        assert set(definition) == {"get"}


def test_history_api_disabled_by_default():
    from app.main import app

    assert not any(
        path.startswith("/api/v1/schema-history")
        for path in app.openapi()["paths"]
    )
