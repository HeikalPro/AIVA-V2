"""Chat answers through the document tools, for the accounts listed in CHAT_DOC_TOOLS_ACCOUNTS.

`answer_with_doc_tools` returns None whenever this mode cannot answer (account not listed,
no published document with a saved extraction in the chat's queues, or the model rejected
the very first call), and the caller then runs the normal top-k chat unchanged.

Read-only: one SELECT on AIVA_kb_documents and AIVA_chat_messages, and the normalized.json
files inside the Document Import storage folder. Nothing is written here.
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from backend.config import Settings
from backend.database import Database
from backend.doc_intel.constants import KB_VERTICAL_PREFIX
from backend.doc_intel.kb_repo import parse_queue_keys
from backend.doc_intel.settings import get_doc_intel_settings
from backend.doc_intel.storage import normalized_path
from backend.services.rag import (
    StreamResult,
    _build_llm_client,
    build_kb_sources,
    format_llm_error,
    load_active_prompt,
    load_llm_config,
    search_knowledge,
)
from backend.services.sovereign_catalog import estimate_llm_cost_egp
from embedding_service.service import EmbeddingService

from .loop import build_system_prompt, run_tool_turn
from .store import Document, load_document
from .tools import DocTools

_log = logging.getLogger(__name__)

HISTORY_MESSAGES = 12          # the latest messages of the session given to the model
KNOWLEDGE_TOP_K = 6


def enabled_account_ids(settings: Settings) -> set[int]:
    out: set[int] = set()
    for part in str(getattr(settings, "chat_doc_tools_accounts", "") or "").replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out


def doc_tools_enabled(settings: Settings, account_id: int) -> bool:
    return int(account_id) in enabled_account_ids(settings)


def _iso(value: Any) -> str:
    if value is None:
        return ""
    iso = getattr(value, "isoformat", None)
    return iso() if callable(iso) else str(value)


def _inside(path: Path, root: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return root in resolved.parents


async def load_chat_documents(db: Database, *, account_id: int, verticals: list[str] | None) -> list[Document]:
    """The account's PUBLISHED documents in the chat's queues that have a saved extraction."""
    binds: dict[str, Any] = {"account_id": int(account_id)}
    where = ""
    if verticals is not None:
        doc_verticals = [v for v in verticals if str(v).startswith(KB_VERTICAL_PREFIX)][:200]
        if not doc_verticals:
            return []
        names = []
        for i, v in enumerate(doc_verticals):
            binds[f"v{i}"] = v
            names.append(f":v{i}")
        where = f" AND vertical IN ({', '.join(names)})"
    rows = await db.fetch_all(
        "SELECT id, filename, vertical, queue_keys, storage_dir, created_at, published_at "
        "FROM AIVA_kb_documents WHERE account_id = :account_id AND status = 'PUBLISHED'" + where
        + " ORDER BY id",
        binds,
    )
    root = (get_doc_intel_settings().storage_path / "kb").resolve()
    docs: list[Document] = []
    for row in rows:
        raw_dir = row.get("storage_dir")
        if not raw_dir:
            continue
        path = normalized_path(Path(str(raw_dir)))
        if not _inside(path, root) or not path.is_file():
            continue
        try:
            doc = await asyncio.to_thread(
                load_document,
                path,
                doc_id=str(row.get("vertical") or f"{KB_VERTICAL_PREFIX}{row['id']}"),
                filename=str(row.get("filename") or ""),
                uploaded=_iso(row.get("published_at") or row.get("created_at")),
                queues=parse_queue_keys(row.get("queue_keys")),
            )
        except Exception:
            _log.warning("doc_tools: could not read the extraction of document %s", row.get("id"), exc_info=True)
            continue
        docs.append(doc)
    return docs


async def load_recent_history(db: Database, session_id: int, user_message: str) -> list[dict[str, str]]:
    """The latest messages of the session, oldest first, without the message being answered."""
    rows = await db.fetch_all(
        """
        SELECT sender_type, message_text
        FROM AIVA_chat_messages
        WHERE session_id = :session_id
        ORDER BY created_at DESC, id DESC
        FETCH FIRST :limit ROWS ONLY
        """,
        {"session_id": session_id, "limit": HISTORY_MESSAGES + 1},
    )
    messages = [{"role": "assistant" if str(r["sender_type"]).upper() in ("AI", "ASSISTANT") else "user",
                 "content": str(r["message_text"] or "")} for r in reversed(rows)]
    if messages and messages[-1]["role"] == "user" and messages[-1]["content"].strip() == user_message.strip():
        messages.pop()               # the router stores the question before answering it
    return [m for m in messages if m["content"].strip()][-HISTORY_MESSAGES:]


async def answer_with_doc_tools(
    db: Database,
    embedding_svc: EmbeddingService,
    *,
    account_id: int,
    corpus_id: str,
    session_id: int,
    user_message: str,
    verticals: list[str] | None,
    kb_base: str,
    settings: Settings,
    started: float,
) -> tuple[str, StreamResult] | None:
    """(answer, result) from the document tools, or None to use the normal chat instead."""
    load_start = time.perf_counter()
    documents = await load_chat_documents(db, account_id=account_id, verticals=verticals)
    if not documents:
        _log.info("doc_tools: account %s has no published extraction in this chat; normal chat used", account_id)
        return None
    load_ms = int((time.perf_counter() - load_start) * 1000)

    found_chunks: list[dict[str, Any]] = []

    async def knowledge(query: str) -> list[dict[str, Any]]:
        chunks = await search_knowledge(embedding_svc, corpus_id, query, top_k=KNOWLEDGE_TOP_K, verticals=verticals)
        found_chunks.extend(chunks)
        return chunks

    tools = DocTools(documents, knowledge_search=knowledge)
    account_prompt, _ = await load_active_prompt(db, account_id)
    llm_row = await load_llm_config(db, account_id)
    history = await load_recent_history(db, session_id, user_message)
    max_tokens = int(llm_row["max_tokens"]) if llm_row and llm_row.get("max_tokens") is not None else None

    client = _build_llm_client(llm_row, settings)
    try:
        turn = await run_tool_turn(
            client,
            tools,
            system_prompt=build_system_prompt(account_prompt, tools),
            history=history,
            user_message=user_message,
            temperature=0.0,
            max_tokens=max_tokens,
        )
    finally:
        await client.provider.aclose()

    if turn.error is not None and turn.llm_calls == 0:
        _log.warning("doc_tools: first model call failed for account %s (%s); normal chat used",
                     account_id, format_llm_error(turn.error))
        return None

    trace_chunks = [{"text": f"[document tools] {step['summary']}", "parent_id": None, "chunk_index": i}
                    for i, step in enumerate(turn.trace)]
    result = StreamResult(
        full_text=turn.text,
        prompt_tokens=turn.prompt_tokens or None,
        completion_tokens=turn.completion_tokens or None,
        provider_cost=turn.provider_cost,
        model_name=str((llm_row or {}).get("model_name") or settings.llm_default_model),
        provider=str((llm_row or {}).get("provider") or settings.llm_default_provider),
        chunks_used=trace_chunks,
        sources=build_kb_sources(found_chunks, kb_base, max_count=settings.kb_source_max_count),
        top_k_used=0,
        verticals_used=list(verticals or []),
        retrieval_ms=load_ms,
        retrieval_status="SUCCESS" if tools.used else "EMPTY",
        retrieval_error=None,
    )
    if turn.error is not None:
        result.error = format_llm_error(turn.error)
    result.latency_ms = int((time.perf_counter() - started) * 1000)
    result.total_cost = await estimate_llm_cost_egp(
        model_name=result.model_name,
        input_tokens=result.prompt_tokens,
        output_tokens=result.completion_tokens,
        provider_cost=result.provider_cost,
        settings=settings,
    )
    _log.info("doc_tools: account %s answered with %d model call(s), %d tool call(s), %d document(s), %d ms",
              account_id, turn.llm_calls, len(turn.trace), len(documents), result.latency_ms)
    return turn.text, result
