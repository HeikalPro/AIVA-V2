"""Knowledge-base administration: the pure config transforms (no I/O)."""
from __future__ import annotations

import copy

import pytest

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
from backend.services.kb_queue_groups import DEFAULT_QUEUE_GROUPS, get_queue_groups_from_config, resolve_verticals

TEMPLATE = {
    "adapter": "halan_records_v1",
    "chunk_max_chars": 2000,
    "embedder": {
        "type": "http",
        "model": "text-embedding-3-small",
        "base_url": "https://embeddings.example/v1",
        "api_key_env": "EXAMPLE_KEY",
        "dimension": 1536,
    },
    "queue_groups": {"HALAN": {"label": "Halan", "verticals": ["CF", "kbdoc-3"]}},
    "custom_prompt": "only for the template",
}


def test_names_are_trimmed_and_limited():
    assert clean_kb_name("  Valu   Support ") == "Valu Support"
    with pytest.raises(KbAdminError, match="required"):
        clean_kb_name("   ")
    with pytest.raises(KbAdminError, match="too long"):
        clean_kb_name("x" * 121)
    assert clean_queue_name("Cards") == "Cards"
    # queue_key is VARCHAR2(64) bytes: 32 Arabic letters fit, 33 do not.
    assert clean_queue_name("ب" * 32)
    with pytest.raises(KbAdminError, match="too long"):
        clean_queue_name("ب" * 33)


def test_topics_are_cleaned_and_document_verticals_are_reserved():
    assert clean_topics([" Cards ", "", "Cards", "Pay  Later"]) == ["Cards", "Pay Later"]
    assert clean_topics(None) == []
    with pytest.raises(KbAdminError, match="reserved"):
        clean_topics(["kbdoc-12"])
    with pytest.raises(KbAdminError, match="too long"):
        clean_topics(["x" * 101])


@pytest.mark.parametrize(
    "name, slug",
    [
        ("Valu Support", "valu-support"),
        ("  Valu -- Support!! ", "valu-support"),
        ("خدمة العملاء", "خدمة-العملاء"),
        ("!!!", "kb"),
    ],
)
def test_make_slug(name, slug):
    assert make_slug(name) == slug


def test_make_slug_fits_the_column():
    assert len(make_slug("ب" * 200).encode("utf-8")) <= 100


def test_unique_slug():
    assert unique_slug("valu", {"halan"}) == "valu"
    assert unique_slug("valu", {"VALU", "valu-2"}) == "valu-3"


def test_new_corpus_config_copies_pipeline_settings_only():
    cfg = new_corpus_config(TEMPLATE, [("Cards", []), ("Loans", ["Loans", "CF"])])
    assert cfg["embedder"]["base_url"] == "https://embeddings.example/v1"
    assert cfg["embedder"]["api_key_env"] == "EXAMPLE_KEY"
    assert "custom_prompt" not in cfg
    assert cfg["queue_groups"] == {
        "Cards": {"label": "Cards", "verticals": ["Cards"]},
        "Loans": {"label": "Loans", "verticals": ["Loans", "CF"]},
    }
    assert TEMPLATE["queue_groups"] == {"HALAN": {"label": "Halan", "verticals": ["CF", "kbdoc-3"]}}


def test_new_corpus_config_needs_distinct_queues():
    with pytest.raises(KbAdminError, match="at least one queue"):
        new_corpus_config(None, [])
    with pytest.raises(QueueExistsError):
        new_corpus_config(None, [("Cards", []), ("cards", [])])


def test_new_corpus_without_template_uses_defaults_but_never_the_halan_queues():
    cfg = new_corpus_config(None, [("Cards", [])])
    assert cfg["embedder"]["model"] == "text-embedding-3-small"
    assert set(get_queue_groups_from_config(cfg)) == {"Cards"}


def test_queue_views_hide_document_verticals_and_count_them():
    views = queue_views(TEMPLATE)
    assert views == [{"key": "HALAN", "label": "Halan", "topics": ["CF"], "imported_documents": 1}]
    # No queue_groups at all = the built-in defaults retrieval falls back to.
    assert [v["key"] for v in queue_views({})] == sorted(DEFAULT_QUEUE_GROUPS)


def test_add_queue_keeps_existing_queues():
    cfg = add_queue(TEMPLATE, "Cards", [])
    assert cfg["queue_groups"]["Cards"] == {"label": "Cards", "verticals": ["Cards"]}
    assert cfg["queue_groups"]["HALAN"] == TEMPLATE["queue_groups"]["HALAN"]
    assert cfg["custom_prompt"] == "only for the template"


def test_add_queue_to_a_corpus_on_default_queues_writes_the_defaults_out():
    cfg = add_queue({"adapter": "halan_records_v1"}, "Cards", ["Cards"])
    assert set(get_queue_groups_from_config(cfg)) == set(DEFAULT_QUEUE_GROUPS) | {"Cards"}


@pytest.mark.parametrize("name", ["halan", "HALAN", "Halan"])
def test_add_queue_refuses_duplicates_by_key_or_label(name):
    with pytest.raises(QueueExistsError):
        add_queue(TEMPLATE, name, [])


def test_update_queue_keeps_imported_documents_and_key():
    original = copy.deepcopy(TEMPLATE)
    cfg = update_queue(TEMPLATE, "HALAN", label="Halan Main", topics=["CF", "Pay"])
    assert cfg["queue_groups"]["HALAN"] == {"label": "Halan Main", "verticals": ["CF", "Pay", "kbdoc-3"]}
    assert TEMPLATE == original  # input untouched
    assert resolve_verticals(cfg, ["HALAN"]) == ["CF", "Pay", "kbdoc-3"]


def test_update_queue_refuses_a_queue_that_would_search_everything():
    cfg = {"queue_groups": {"Cards": {"label": "Cards", "verticals": ["Cards"]}}}
    with pytest.raises(KbAdminError, match="at least one topic"):
        update_queue(cfg, "Cards", topics=[])
    # A queue that still has imported documents may drop all its topics.
    assert update_queue(TEMPLATE, "HALAN", topics=[])["queue_groups"]["HALAN"]["verticals"] == ["kbdoc-3"]


def test_update_queue_errors():
    with pytest.raises(QueueNotFoundError):
        update_queue(TEMPLATE, "Nope", label="X")
    cfg = add_queue(TEMPLATE, "Cards", [])
    with pytest.raises(QueueExistsError):
        update_queue(cfg, "Cards", label="halan")
    # Relabelling a queue to its own key is fine.
    assert update_queue(cfg, "HALAN", label="HALAN")["queue_groups"]["HALAN"]["label"] == "HALAN"
