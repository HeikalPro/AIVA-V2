"""/api/corpora management endpoints against in-memory fakes (no database)."""
from __future__ import annotations

import copy
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import APIRouter, FastAPI, Request

from backend.auth.deps import RoleAssignment, UserContext, get_current_user
from backend.auth.role_constants import ROLE_ORG_ADMIN, ROLE_SUPER_ADMIN
from backend.dependencies import get_db, get_embedding_service
from backend.exceptions import UnauthorizedError
from backend.routers import corpora
from embedding_service.models.corpus_config import parse_corpus_config

HALAN_ID = "091B8D61C54645EF86DF0D78E0B9AE0C"
HALAN_CONFIG = {
    "adapter": "halan_records_v1",
    "embedder": {
        "type": "http",
        "model": "text-embedding-3-small",
        "base_url": "https://embeddings.example/v1",
        "api_key_env": "EXAMPLE_KEY",
        "dimension": 1536,
    },
    "queue_groups": {
        "HALAN": {"label": "Halan", "verticals": ["CF", "Pay", "kbdoc-7"]},
        "6-digits": {"label": "6-digits", "verticals": ["6-digits"]},
    },
}


class FakeKbDb:
    """``EmbeddingService.db``: the KB-pool connection, backed by the fake's rows."""

    def __init__(self, svc: FakeEmbeddingService) -> None:
        self._svc = svc
        self.locks = 0

    @contextmanager
    def connection(self) -> Iterator[Any]:
        yield _Conn(self)


class _Conn:
    def __init__(self, db: FakeKbDb) -> None:
        self._db = db

    def cursor(self) -> _Cursor:
        return _Cursor(self._db)


class _Cursor:
    def __init__(self, db: FakeKbDb) -> None:
        self._db = db
        self._row: Any = None

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any]) -> None:
        key = params["cid"].hex().upper()
        rows = self._db._svc.rows
        text = " ".join(sql.split())
        if text.startswith("SELECT config_json FROM kb_corpus") and "FOR UPDATE" in text:
            self._db.locks += 1
            self._row = (json.dumps(rows[key]["config"]),) if key in rows else None
        elif text.startswith("UPDATE kb_corpus SET config_json"):
            rows[key]["config"] = json.loads(params["cfg"])
        else:  # pragma: no cover
            raise AssertionError(f"unexpected SQL: {text}")

    def fetchone(self) -> Any:
        return self._row


class FakeEmbeddingService:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {
            HALAN_ID: {"name": "Halan Records", "slug": "halan", "config": copy.deepcopy(HALAN_CONFIG)}
        }
        self.db = FakeKbDb(self)

    def _out(self, cid: str) -> dict[str, Any]:
        r = self.rows[cid]
        return {"corpus_id": cid, "name": r["name"], "slug": r["slug"], "config": copy.deepcopy(r["config"])}

    def list_corpora(self) -> list[dict[str, Any]]:
        return [self._out(cid) for cid in self.rows]

    def get_corpus(self, corpus_id: str) -> dict[str, Any] | None:
        cid = corpus_id.upper()
        return self._out(cid) if cid in self.rows else None

    def create_corpus(self, name: str, slug: str, config: dict[str, Any]) -> dict[str, Any]:
        parse_corpus_config(config)
        if any(r["slug"] == slug for r in self.rows.values()):
            raise ValueError("Slug already exists")
        cid = uuid.uuid4().hex.upper()
        self.rows[cid] = {"name": name, "slug": slug, "config": json.loads(json.dumps(config))}
        return self._out(cid)

    def patch_corpus(self, corpus_id: str, *, name: str | None = None, config: Any = None) -> dict[str, Any]:
        cid = corpus_id.upper()
        if cid not in self.rows:
            raise LookupError("Corpus not found")
        if name is not None:
            self.rows[cid]["name"] = name
        return self._out(cid)


class FakeDb:
    def __init__(self) -> None:
        self.audits: list[dict[str, Any]] = []

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> None:
        assert "AIVA_audit_logs" in sql
        self.audits.append(dict(params or {}))


async def fake_current_user(request: Request) -> UserContext:
    role = request.headers.get("x-test-role")
    if not role:
        raise UnauthorizedError("Missing bearer token")
    return UserContext(
        id=5, email="admin@example.com", organization_id=1, first_name=None, last_name=None,
        status="ACTIVE", roles=[RoleAssignment(role_id=1, role_name=role)],
    )


class Harness:
    def __init__(self, client: httpx.AsyncClient, svc: FakeEmbeddingService, db: FakeDb) -> None:
        self.client, self.svc, self.db = client, svc, db

    async def call(self, method: str, path: str, role: str | None = ROLE_SUPER_ADMIN, **kw: Any) -> httpx.Response:
        headers = {"X-Test-Role": role} if role else {}
        return await self.client.request(method, f"/api/corpora{path}", headers=headers, **kw)


@pytest_asyncio.fixture
async def api() -> AsyncIterator[Harness]:
    svc, db = FakeEmbeddingService(), FakeDb()
    app = FastAPI()
    root = APIRouter(prefix="/api")
    root.include_router(corpora.router)
    app.include_router(root)
    app.dependency_overrides[get_current_user] = fake_current_user
    app.dependency_overrides[get_embedding_service] = lambda: svc
    app.dependency_overrides[get_db] = lambda: db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield Harness(client, svc, db)


def new_kb(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "Valu Support",
        "queues": [{"name": "Cards"}, {"name": "Loans", "topics": ["Loans", "CF"]}],
        "copy_settings_from": HALAN_ID,
    }
    body.update(overrides)
    return body


# ---- create -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_copies_search_settings_and_sets_its_own_queues(api: Harness):
    r = await api.call("POST", "", json=new_kb())
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["name"] == "Valu Support" and out["slug"] == "valu-support"
    assert out["queues"] == [
        {"key": "Cards", "label": "Cards", "topics": ["Cards"], "imported_documents": 0},
        {"key": "Loans", "label": "Loans", "topics": ["Loans", "CF"], "imported_documents": 0},
    ]
    stored = api.svc.rows[out["corpus_id"]]["config"]
    assert stored["embedder"]["base_url"] == "https://embeddings.example/v1"
    assert set(stored["queue_groups"]) == {"Cards", "Loans"}  # nothing of Halan's queues
    (audit,) = api.db.audits
    assert audit["entity_type"] == "kb_corpus" and audit["action_type"] == "CREATE"
    assert audit["entity_id"] == out["corpus_id"] and audit["user_id"] == 5

    listed = (await api.call("GET", "")).json()
    assert {c["slug"] for c in listed} == {"halan", "valu-support"}


@pytest.mark.asyncio
async def test_create_requires_a_settings_source_while_other_kbs_exist(api: Harness):
    r = await api.call("POST", "", json=new_kb(copy_settings_from=None))
    assert r.status_code == 400 and "copy search settings" in r.json()["detail"]
    r = await api.call("POST", "", json=new_kb(copy_settings_from="00" * 16))
    assert r.status_code == 400 and "not found" in r.json()["detail"]
    assert len(api.svc.rows) == 1 and api.db.audits == []


@pytest.mark.asyncio
async def test_create_first_kb_uses_defaults(api: Harness):
    api.svc.rows.clear()
    r = await api.call("POST", "", json=new_kb(copy_settings_from=None))
    assert r.status_code == 201, r.text


@pytest.mark.asyncio
async def test_create_refuses_duplicate_names_and_suffixes_slugs(api: Harness):
    r = await api.call("POST", "", json=new_kb(name="  halan   records "))
    assert r.status_code == 409
    r1 = await api.call("POST", "", json=new_kb(name="Valu Support"))
    r2 = await api.call("POST", "", json=new_kb(name="Valu Support!"))
    assert r1.status_code == r2.status_code == 201
    assert (r1.json()["slug"], r2.json()["slug"]) == ("valu-support", "valu-support-2")


@pytest.mark.asyncio
async def test_create_validates_queues(api: Harness):
    assert (await api.call("POST", "", json=new_kb(queues=[]))).status_code == 422
    r = await api.call("POST", "", json=new_kb(queues=[{"name": "Cards"}, {"name": "cards"}]))
    assert r.status_code == 409
    r = await api.call("POST", "", json=new_kb(queues=[{"name": "Cards", "topics": ["kbdoc-1"]}]))
    assert r.status_code == 400 and "reserved" in r.json()["detail"]
    r = await api.call("POST", "", json=new_kb(name="  "))
    assert r.status_code == 400
    assert len(api.svc.rows) == 1


@pytest.mark.asyncio
async def test_only_super_admin_manages_knowledge_bases(api: Harness):
    for method, path, body in [
        ("POST", "", new_kb()),
        ("PATCH", f"/{HALAN_ID}", {"name": "X"}),
        ("POST", f"/{HALAN_ID}/queues", {"name": "Cards"}),
        ("PATCH", f"/{HALAN_ID}/queues", {"key": "HALAN", "label": "X"}),
    ]:
        r = await api.call(method, path, role=ROLE_ORG_ADMIN, json=body)
        assert r.status_code == 403, (method, path)
        r = await api.call(method, path, role=None, json=body)
        assert r.status_code == 401, (method, path)
    assert api.svc.rows[HALAN_ID]["config"] == HALAN_CONFIG and api.svc.rows[HALAN_ID]["name"] == "Halan Records"
    assert api.db.audits == []
    # Reading the queues stays open to the roles that could already read knowledge bases.
    assert (await api.call("GET", f"/{HALAN_ID}/queues", role=ROLE_ORG_ADMIN)).status_code == 200


# ---- rename -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rename(api: Harness):
    r = await api.call("PATCH", f"/{HALAN_ID}", json={"name": "Halan   Main"})
    assert r.status_code == 200 and r.json()["name"] == "Halan Main" and r.json()["slug"] == "halan"
    assert api.db.audits[-1]["action_type"] == "UPDATE"
    # Renaming to its own name (other case) is fine; to another KB's name is not.
    assert (await api.call("PATCH", f"/{HALAN_ID}", json={"name": "halan main"})).status_code == 200
    other = (await api.call("POST", "", json=new_kb())).json()
    r = await api.call("PATCH", f"/{other['corpus_id']}", json={"name": "Halan Main"})
    assert r.status_code == 409
    assert (await api.call("PATCH", f"/{'00' * 16}", json={"name": "X"})).status_code == 404


# ---- queues -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_queues_hides_document_verticals(api: Harness):
    r = await api.call("GET", f"/{HALAN_ID}/queues")
    assert r.json() == [
        {"key": "6-digits", "label": "6-digits", "topics": ["6-digits"], "imported_documents": 0},
        {"key": "HALAN", "label": "Halan", "topics": ["CF", "Pay"], "imported_documents": 1},
    ]
    assert (await api.call("GET", f"/{'00' * 16}/queues")).status_code == 404


@pytest.mark.asyncio
async def test_add_queue_keeps_the_others(api: Harness):
    r = await api.call("POST", f"/{HALAN_ID}/queues", json={"name": "Cards", "topics": []})
    assert r.status_code == 201, r.text
    assert [q["key"] for q in r.json()] == ["6-digits", "Cards", "HALAN"]
    groups = api.svc.rows[HALAN_ID]["config"]["queue_groups"]
    assert groups["Cards"] == {"label": "Cards", "verticals": ["Cards"]}
    assert groups["HALAN"] == HALAN_CONFIG["queue_groups"]["HALAN"]
    assert api.svc.db.locks == 1
    assert api.db.audits[-1]["action_type"] == "ADD_QUEUE"


@pytest.mark.asyncio
async def test_add_queue_conflicts_and_missing_kb(api: Harness):
    r = await api.call("POST", f"/{HALAN_ID}/queues", json={"name": "halan"})
    assert r.status_code == 409
    r = await api.call("POST", f"/{'00' * 16}/queues", json={"name": "Cards"})
    assert r.status_code == 404
    assert api.svc.rows[HALAN_ID]["config"] == HALAN_CONFIG and api.db.audits == []


@pytest.mark.asyncio
async def test_update_queue_keeps_imported_documents(api: Harness):
    r = await api.call(
        "PATCH", f"/{HALAN_ID}/queues", json={"key": "HALAN", "label": "Halan Main", "topics": ["CF", "Gold"]}
    )
    assert r.status_code == 200, r.text
    assert api.svc.rows[HALAN_ID]["config"]["queue_groups"]["HALAN"] == {
        "label": "Halan Main",
        "verticals": ["CF", "Gold", "kbdoc-7"],
    }
    audit = api.db.audits[-1]
    assert audit["action_type"] == "UPDATE_QUEUE"
    assert json.loads(audit["old_value"])["label"] == "Halan" and json.loads(audit["new_value"])["label"] == "Halan Main"


@pytest.mark.asyncio
async def test_update_queue_errors(api: Harness):
    r = await api.call("PATCH", f"/{HALAN_ID}/queues", json={"key": "6-digits", "topics": []})
    assert r.status_code == 400 and "at least one topic" in r.json()["detail"]
    r = await api.call("PATCH", f"/{HALAN_ID}/queues", json={"key": "Nope", "label": "X"})
    assert r.status_code == 404
    r = await api.call("PATCH", f"/{HALAN_ID}/queues", json={"key": "6-digits", "label": "halan"})
    assert r.status_code == 409
    assert api.svc.rows[HALAN_ID]["config"] == HALAN_CONFIG and api.db.audits == []


@pytest.mark.asyncio
async def test_update_queue_without_changes_writes_no_audit(api: Harness):
    r = await api.call("PATCH", f"/{HALAN_ID}/queues", json={"key": "6-digits", "label": "6-digits"})
    assert r.status_code == 200 and api.db.audits == []
