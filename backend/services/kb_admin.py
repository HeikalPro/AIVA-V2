"""Knowledge-base (corpus) administration: pure helpers, no I/O.

A queue is a key of ``config_json.queue_groups`` -> ``{label, verticals[]}`` (see
``backend.services.kb_queue_groups``). The admin UI calls a queue's verticals its
*topics*: records whose ``vertical`` matches one of them are searched for that queue.

Verticals named ``kbdoc-<id>`` belong to Document Import (one per imported document).
They are never shown or accepted as topics, and a queue edit here always keeps them,
so editing a queue can never hide an imported document.

Every function returns a NEW config and preserves everything it does not own (other
top-level keys, other queues, unknown per-queue keys such as ``ivr_hint``).
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from backend.doc_intel.constants import KB_VERTICAL_PREFIX
from backend.doc_intel.queue_config import ensure_queue_groups, to_plain
from backend.services.kb_queue_groups import get_queue_groups_from_config
from embedding_service.models.corpus_config import default_corpus_config, parse_corpus_config

# kb_corpus.name is VARCHAR2(256) and AIVA_agent_queue_access.queue_key is VARCHAR2(64), both in bytes.
KB_NAME_MAX_CHARS = 120
KB_NAME_MAX_BYTES = 256
QUEUE_NAME_MAX_BYTES = 64
TOPIC_MAX_CHARS = 100
MAX_TOPICS_PER_QUEUE = 100
MAX_QUEUES = 50
# kb_corpus.slug is VARCHAR2(128); leave room for a "-NN" suffix.
_SLUG_MAX_BYTES = 100
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class KbAdminError(ValueError):
    """Invalid input; the message is shown to the admin as-is (HTTP 400)."""


class QueueExistsError(KbAdminError):
    """A queue with the same name (case-insensitive) already exists (HTTP 409)."""


class QueueNotFoundError(KbAdminError):
    """The queue to edit is not in the knowledge base (HTTP 404)."""


def _utf8_len(value: str) -> int:
    return len(value.encode("utf-8"))


def _clean_text(value: Any, what: str) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise KbAdminError(f"{what} is required")
    if _CONTROL.search(text):
        raise KbAdminError(f"{what} contains invalid characters")
    return text


def clean_kb_name(value: Any) -> str:
    name = _clean_text(value, "Knowledge base name")
    if len(name) > KB_NAME_MAX_CHARS or _utf8_len(name) > KB_NAME_MAX_BYTES:
        raise KbAdminError(f"Knowledge base name is too long (at most {KB_NAME_MAX_CHARS} characters)")
    return name


def clean_queue_name(value: Any) -> str:
    name = _clean_text(value, "Queue name")
    if _utf8_len(name) > QUEUE_NAME_MAX_BYTES:
        raise KbAdminError(
            f"Queue name is too long (at most {QUEUE_NAME_MAX_BYTES} bytes: about 64 English or 32 Arabic letters)"
        )
    return name


def clean_topics(values: Any) -> list[str]:
    """Trimmed, de-duplicated topics (order kept). Empty input gives an empty list."""
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise KbAdminError("Topics must be a list")
    out: list[str] = []
    for raw in values:
        topic = " ".join(str(raw or "").split())
        if not topic or topic in out:
            continue
        if _CONTROL.search(topic):
            raise KbAdminError("A topic contains invalid characters")
        if len(topic) > TOPIC_MAX_CHARS:
            raise KbAdminError(f"Topic is too long (at most {TOPIC_MAX_CHARS} characters): {topic[:40]}…")
        if topic.startswith(KB_VERTICAL_PREFIX):
            raise KbAdminError(f"Topics starting with '{KB_VERTICAL_PREFIX}' are reserved for imported documents")
        out.append(topic)
    if len(out) > MAX_TOPICS_PER_QUEUE:
        raise KbAdminError(f"A queue can have at most {MAX_TOPICS_PER_QUEUE} topics")
    return out


def make_slug(name: str) -> str:
    """URL-ish identifier from a name: lower-case letters (any script) and digits joined by '-'."""
    text = unicodedata.normalize("NFKC", name).casefold()
    slug = re.sub(r"[\W_]+", "-", text).strip("-")
    while slug and _utf8_len(slug) > _SLUG_MAX_BYTES:
        slug = slug[:-1]
    return slug.strip("-") or "kb"


def unique_slug(base: str, taken: set[str]) -> str:
    """``base``, or ``base-2``, ``base-3``, ... whichever is not in ``taken`` (compared case-insensitively)."""
    used = {s.casefold() for s in taken}
    if base.casefold() not in used:
        return base
    n = 2
    while f"{base}-{n}".casefold() in used:
        n += 1
    return f"{base}-{n}"


def new_corpus_config(
    template_config: dict[str, Any] | None,
    queues: list[tuple[str, list[str]]],
) -> dict[str, Any]:
    """Config for a new corpus: the template's pipeline settings plus its own queues.

    Only the known pipeline settings are taken from the template (adapter, chunking,
    embedder endpoint/model, distance metric), so the new knowledge base embeds and
    searches exactly like the template. Content-specific keys (``queue_groups`` and
    anything unknown) are not copied. Without a template, the built-in defaults apply.
    """
    if not queues:
        raise KbAdminError("Add at least one queue")
    if template_config is not None:
        base = parse_corpus_config(to_plain(template_config)).model_dump()
    else:
        base = default_corpus_config()
    groups: dict[str, Any] = {}
    seen: set[str] = set()
    for name, topics in queues:
        folded = name.casefold()
        if folded in seen:
            raise QueueExistsError(f"Queue '{name}' is listed twice")
        seen.add(folded)
        groups[name] = {"label": name, "verticals": list(topics) or [name]}
    if len(groups) > MAX_QUEUES:
        raise KbAdminError(f"A knowledge base can have at most {MAX_QUEUES} queues")
    base["queue_groups"] = groups
    return base


def queue_views(config: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The queues retrieval sees (sorted by key), with Document Import verticals counted, not listed."""
    groups = get_queue_groups_from_config(to_plain(config) if isinstance(config, dict) else None)
    out: list[dict[str, Any]] = []
    for key in sorted(groups):
        verticals = [str(v) for v in groups[key].get("verticals") or []]
        imported = [v for v in verticals if v.startswith(KB_VERTICAL_PREFIX)]
        out.append(
            {
                "key": key,
                "label": str(groups[key].get("label") or key),
                "topics": [v for v in verticals if not v.startswith(KB_VERTICAL_PREFIX)],
                "imported_documents": len(imported),
            }
        )
    return out


def _find_entry(groups: dict[str, Any], key: str) -> dict[str, Any] | None:
    """The raw entry retrieval resolves for catalog ``key`` (stripped match; the last one wins)."""
    found: dict[str, Any] | None = None
    for raw_key, entry in groups.items():
        if (
            str(raw_key).strip() == key
            and isinstance(entry, dict)
            and isinstance(entry.get("verticals"), list)
        ):
            found = entry
    return found


def add_queue(config: dict[str, Any] | None, name: str, topics: list[str]) -> dict[str, Any]:
    """Copy of ``config`` with a new queue ``name`` searching ``topics`` (default: ``[name]``).

    A corpus that still relies on the built-in default queues gets them written out
    first, so adding a queue never makes the existing ones disappear.
    """
    cfg = ensure_queue_groups(config)
    groups: dict[str, Any] = cfg["queue_groups"]
    catalog = get_queue_groups_from_config(cfg)
    if len(catalog) >= MAX_QUEUES:
        raise KbAdminError(f"A knowledge base can have at most {MAX_QUEUES} queues")
    folded = name.casefold()
    for key, group in catalog.items():
        if key.casefold() == folded or str(group.get("label") or "").strip().casefold() == folded:
            raise QueueExistsError(f"A queue named '{name}' already exists")
    groups[name] = {"label": name, "verticals": list(topics) or [name]}
    return cfg


def update_queue(
    config: dict[str, Any] | None,
    key: str,
    *,
    label: str | None = None,
    topics: list[str] | None = None,
) -> dict[str, Any]:
    """Copy of ``config`` with queue ``key`` relabelled and/or given new topics.

    The key itself never changes: agents' queue access, chat sessions and the widget
    store it. Document Import verticals stay in the queue whatever ``topics`` says.
    """
    cfg = ensure_queue_groups(config)
    groups: dict[str, Any] = cfg["queue_groups"]
    entry = _find_entry(groups, key)
    if entry is None:
        raise QueueNotFoundError(f"Queue '{key}' was not found in this knowledge base")
    if label is not None:
        folded = label.casefold()
        for other_key, group in get_queue_groups_from_config(cfg).items():
            if other_key == key:
                continue
            if other_key.casefold() == folded or str(group.get("label") or "").strip().casefold() == folded:
                raise QueueExistsError(f"Another queue is already named '{label}'")
        entry["label"] = label
    if topics is not None:
        imported = [v for v in entry["verticals"] if str(v).startswith(KB_VERTICAL_PREFIX)]
        merged = list(topics) + imported
        if not merged:
            # An empty queue would make chat search the WHOLE knowledge base (no vertical filter).
            raise KbAdminError("A queue needs at least one topic")
        entry["verticals"] = merged
    return cfg
