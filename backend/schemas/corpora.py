from typing import Any

from pydantic import BaseModel, Field


class CorpusSummaryOut(BaseModel):
    corpus_id: str
    name: str
    slug: str


class CorpusDetailOut(BaseModel):
    corpus_id: str
    name: str
    slug: str
    config: dict[str, Any] | None = None
    created_at: str | None = None
    updated_at: str | None = None


class KbQueueOut(BaseModel):
    """One queue as chat retrieval sees it."""

    key: str
    label: str
    # Record verticals this queue searches (Document Import's ``kbdoc-*`` verticals excluded).
    topics: list[str]
    # Documents added through Document Import / SharePoint sync that this queue searches.
    imported_documents: int


class KnowledgeBaseOut(BaseModel):
    corpus_id: str
    name: str
    slug: str
    queues: list[KbQueueOut]


class KbQueueIn(BaseModel):
    name: str = Field(max_length=200)
    # Empty = one topic named like the queue.
    topics: list[str] = Field(default_factory=list, max_length=200)


class KnowledgeBaseCreate(BaseModel):
    name: str = Field(max_length=500)
    queues: list[KbQueueIn] = Field(min_length=1, max_length=100)
    # Existing knowledge base whose search settings (embedding endpoint/model, chunking) to copy.
    # Required while any knowledge base exists, so the new one embeds and searches like the others.
    copy_settings_from: str | None = None


class KnowledgeBaseUpdate(BaseModel):
    name: str = Field(max_length=500)


class KbQueueUpdate(BaseModel):
    key: str = Field(max_length=200)
    label: str | None = Field(default=None, max_length=200)
    topics: list[str] | None = Field(default=None, max_length=200)
