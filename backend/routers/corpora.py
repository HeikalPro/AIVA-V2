import asyncio
from collections.abc import Callable
from typing import Annotated, Any

import oracledb
from fastapi import APIRouter, Depends, HTTPException, status

from backend.auth.deps import (
    ROLE_ACCOUNT_MANAGER,
    ROLE_DEVELOPER,
    ROLE_ORG_ADMIN,
    ROLE_SUPER_ADMIN,
    ROLE_SUPERVISOR,
    UserContext,
    require_roles,
    require_roles_or_nav_permission,
)
from backend.dependencies import DbDep, EmbeddingServiceDep
from backend.doc_intel.kb_store import KbStore, PublishFailed
from backend.exceptions import BadRequestError, ConflictError, NotFoundError
from backend.schemas.corpora import (
    CorpusDetailOut,
    CorpusSummaryOut,
    KbQueueIn,
    KbQueueOut,
    KbQueueUpdate,
    KnowledgeBaseCreate,
    KnowledgeBaseOut,
    KnowledgeBaseUpdate,
)
from backend.services.audit import write_audit_log
from backend.services.kb_admin import (
    KbAdminError,
    QueueExistsError,
    QueueNotFoundError,
    add_queue,
    clean_kb_name,
    clean_queue_name,
    clean_topics,
    make_slug,
    new_corpus_config,
    queue_views,
    unique_slug,
    update_queue,
)

router = APIRouter(prefix="/corpora", tags=["corpora"])

_READ_ROLES = (ROLE_SUPER_ADMIN, ROLE_ORG_ADMIN, ROLE_ACCOUNT_MANAGER, ROLE_DEVELOPER, ROLE_SUPERVISOR)

# Knowledge bases are not scoped to an organization (any account can point at any of them),
# so creating and editing them is a platform-level action.
_ManageUser = Annotated[UserContext, Depends(require_roles(ROLE_SUPER_ADMIN))]
_ReadUser = Annotated[UserContext, Depends(require_roles_or_nav_permission("ingestion", *_READ_ROLES))]


def get_kb_store(embedding_svc: EmbeddingServiceDep) -> KbStore:
    return KbStore(embedding_svc.db.connection)


KbStoreDep = Annotated[KbStore, Depends(get_kb_store)]


@router.get("", response_model=list[CorpusSummaryOut])
async def list_corpora(
    _user: _ReadUser,
    embedding_svc: EmbeddingServiceDep,
) -> list[CorpusSummaryOut]:
    rows = embedding_svc.list_corpora()
    return [
        CorpusSummaryOut(
            corpus_id=str(r["corpus_id"]),
            name=str(r["name"]),
            slug=str(r["slug"]),
        )
        for r in rows
    ]


@router.get("/{corpus_id}", response_model=CorpusDetailOut)
async def get_corpus(
    corpus_id: str,
    _user: _ReadUser,
    embedding_svc: EmbeddingServiceDep,
) -> CorpusDetailOut:
    row = embedding_svc.get_corpus(corpus_id)
    if not row:
        raise NotFoundError("Knowledge base not found")
    return CorpusDetailOut(
        corpus_id=str(row["corpus_id"]),
        name=str(row["name"]),
        slug=str(row["slug"]),
        config=row.get("config"),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


# ---- management (Super Admin) ---------------------------------------------------------------


def _kb_out(row: dict[str, Any]) -> KnowledgeBaseOut:
    config = row.get("config")
    return KnowledgeBaseOut(
        corpus_id=str(row["corpus_id"]),
        name=str(row["name"]),
        slug=str(row["slug"]),
        queues=[KbQueueOut(**q) for q in queue_views(config if isinstance(config, dict) else None)],
    )


def _queues_out(config: dict[str, Any] | None) -> list[KbQueueOut]:
    return [KbQueueOut(**q) for q in queue_views(config)]


def _admin_http_error(ex: KbAdminError) -> HTTPException:
    if isinstance(ex, QueueNotFoundError):
        return NotFoundError(str(ex))
    if isinstance(ex, QueueExistsError):
        return ConflictError(str(ex))
    return BadRequestError(str(ex))


def _store_http_error(ex: PublishFailed) -> HTTPException:
    if ex.code == "corpus_not_found":
        return NotFoundError("Knowledge base not found")
    if ex.code == "locked":
        return ConflictError(ex.reason)
    if ex.is_database_error:
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=ex.reason)
    return BadRequestError(ex.reason)


def _name_taken(rows: list[dict[str, Any]], name: str, *, except_id: str | None = None) -> bool:
    folded = name.casefold()
    for r in rows:
        if except_id is not None and str(r["corpus_id"]).lower() == except_id.lower():
            continue
        if " ".join(str(r.get("name") or "").split()).casefold() == folded:
            return True
    return False


async def _edit_queues(
    kb: KbStore,
    corpus_id: str,
    transform: Callable[[dict[str, Any]], dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    try:
        return await asyncio.to_thread(kb.update_config, corpus_id_hex=corpus_id, transform=transform)
    except KbAdminError as ex:
        raise _admin_http_error(ex) from None
    except PublishFailed as ex:
        raise _store_http_error(ex) from None


def _queue_view(config: dict[str, Any], key: str) -> dict[str, Any] | None:
    return next((q for q in queue_views(config) if q["key"] == key), None)


@router.post("", response_model=KnowledgeBaseOut, status_code=201)
async def create_corpus(
    body: KnowledgeBaseCreate,
    user: _ManageUser,
    db: DbDep,
    embedding_svc: EmbeddingServiceDep,
) -> KnowledgeBaseOut:
    try:
        name = clean_kb_name(body.name)
        queues: list[tuple[str, list[str]]] = []
        for q in body.queues:
            q_name = clean_queue_name(q.name)
            queues.append((q_name, clean_topics(q.topics)))
    except KbAdminError as ex:
        raise _admin_http_error(ex) from None

    existing = await asyncio.to_thread(embedding_svc.list_corpora)
    if _name_taken(existing, name):
        raise ConflictError(f"A knowledge base named '{name}' already exists")

    template: dict[str, Any] | None = None
    if body.copy_settings_from:
        source = await asyncio.to_thread(embedding_svc.get_corpus, body.copy_settings_from)
        if not source:
            raise BadRequestError("The knowledge base to copy search settings from was not found")
        template = source.get("config") if isinstance(source.get("config"), dict) else {}
    elif existing:
        raise BadRequestError("Choose a knowledge base to copy search settings from")

    try:
        config = new_corpus_config(template, queues)
    except KbAdminError as ex:
        raise _admin_http_error(ex) from None
    except ValueError:  # pydantic: the template's own settings do not validate
        raise BadRequestError("The knowledge base to copy settings from has invalid search settings") from None

    slug = unique_slug(make_slug(name), {str(r["slug"]) for r in existing})
    try:
        row = await asyncio.to_thread(embedding_svc.create_corpus, name, slug, config)
    except ValueError as ex:  # "Slug already exists": created concurrently
        raise ConflictError(f"Couldn't create the knowledge base: {ex}. Try again.") from None
    except oracledb.IntegrityError:
        raise ConflictError("A knowledge base with this name was just created. Refresh and try again.") from None
    except oracledb.DatabaseError as ex:
        first = (str(ex).strip().splitlines() or [type(ex).__name__])[0]
        raise HTTPException(status_code=503, detail=f"Knowledge base database error: {first[:300]}") from None

    await write_audit_log(
        db,
        user_id=user.id,
        entity_type="kb_corpus",
        entity_id=str(row["corpus_id"]),
        action_type="CREATE",
        new_value={
            "name": name,
            "slug": slug,
            "queues": {k: v["verticals"] for k, v in config["queue_groups"].items()},
            "copied_settings_from": body.copy_settings_from,
        },
    )
    return _kb_out(row)


@router.patch("/{corpus_id}", response_model=KnowledgeBaseOut)
async def rename_corpus(
    corpus_id: str,
    body: KnowledgeBaseUpdate,
    user: _ManageUser,
    db: DbDep,
    embedding_svc: EmbeddingServiceDep,
) -> KnowledgeBaseOut:
    try:
        name = clean_kb_name(body.name)
    except KbAdminError as ex:
        raise _admin_http_error(ex) from None
    old = await asyncio.to_thread(embedding_svc.get_corpus, corpus_id)
    if not old:
        raise NotFoundError("Knowledge base not found")
    existing = await asyncio.to_thread(embedding_svc.list_corpora)
    if _name_taken(existing, name, except_id=str(old["corpus_id"])):
        raise ConflictError(f"A knowledge base named '{name}' already exists")
    try:
        row = await asyncio.to_thread(embedding_svc.patch_corpus, corpus_id, name=name)
    except LookupError:
        raise NotFoundError("Knowledge base not found") from None
    await write_audit_log(
        db,
        user_id=user.id,
        entity_type="kb_corpus",
        entity_id=str(row["corpus_id"]),
        action_type="UPDATE",
        old_value={"name": old["name"]},
        new_value={"name": name},
    )
    return _kb_out(row)


@router.get("/{corpus_id}/queues", response_model=list[KbQueueOut])
async def list_corpus_queues(
    corpus_id: str,
    _user: _ReadUser,
    embedding_svc: EmbeddingServiceDep,
) -> list[KbQueueOut]:
    row = await asyncio.to_thread(embedding_svc.get_corpus, corpus_id)
    if not row:
        raise NotFoundError("Knowledge base not found")
    config = row.get("config")
    return _queues_out(config if isinstance(config, dict) else None)


@router.post("/{corpus_id}/queues", response_model=list[KbQueueOut], status_code=201)
async def add_corpus_queue(
    corpus_id: str,
    body: KbQueueIn,
    user: _ManageUser,
    db: DbDep,
    kb: KbStoreDep,
) -> list[KbQueueOut]:
    try:
        name = clean_queue_name(body.name)
        topics = clean_topics(body.topics)
    except KbAdminError as ex:
        raise _admin_http_error(ex) from None
    _before, after = await _edit_queues(kb, corpus_id, lambda cfg: add_queue(cfg, name, topics))
    await write_audit_log(
        db,
        user_id=user.id,
        entity_type="kb_corpus",
        entity_id=corpus_id,
        action_type="ADD_QUEUE",
        new_value=_queue_view(after, name),
    )
    return _queues_out(after)


@router.patch("/{corpus_id}/queues", response_model=list[KbQueueOut])
async def update_corpus_queue(
    corpus_id: str,
    body: KbQueueUpdate,
    user: _ManageUser,
    db: DbDep,
    kb: KbStoreDep,
) -> list[KbQueueOut]:
    key = body.key.strip()
    try:
        label = clean_queue_name(body.label) if body.label is not None else None
        topics = clean_topics(body.topics) if body.topics is not None else None
    except KbAdminError as ex:
        raise _admin_http_error(ex) from None
    before, after = await _edit_queues(
        kb, corpus_id, lambda cfg: update_queue(cfg, key, label=label, topics=topics)
    )
    if after != before:
        await write_audit_log(
            db,
            user_id=user.id,
            entity_type="kb_corpus",
            entity_id=corpus_id,
            action_type="UPDATE_QUEUE",
            old_value=_queue_view(before, key),
            new_value=_queue_view(after, key),
        )
    return _queues_out(after)
