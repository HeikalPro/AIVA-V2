"""Document tools for chat: parsing, deterministic tools, the tool loop, and the fall-back rules.

All documents and numbers here are made up. No database, network or real storage is used.
"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from backend.services.doc_tools import chat as chat_mod
from backend.services.doc_tools.loop import RULES, build_system_prompt, run_tool_turn
from backend.services.doc_tools.store import (
    CACHE,
    load_document,
    parse_date,
    parse_markdown_table,
    parse_normalized,
    parse_number,
)
from backend.services.doc_tools.tools import DocTools, calculate

GRID = """| Sample Hotel / Dates | Sample Hotel / Dates | Sample Hotel / Season | Discount Level | Garden Room / Single | Garden Room / Double | Garden Room with Terrace / Double |
| --- | --- | --- | --- | --- | --- | --- |
| 1-Mar-31 | 10-Mar-31 | Busy | 30% | 111 | 121 | 141 |
| 11-Mar-31 | 20-Mar-31 | Quiet | 41% | 101 | 1,111 | 131 |
| 21-Mar-31 | 31-Mar-31 | Busy | 30% | 112 | Built-in | 142 |"""

MEALS = """| Season | Meal Plan | Adult Supplement (AED) |
| --- | --- | --- |
| Busy | Half Board | 77 |
| Quiet | Half Board | 61 |"""


def normalized(grid: str = GRID) -> dict[str, Any]:
    return {
        "schema": "x", "filename": "sample.pdf", "page_count": 2,
        "blocks": [
            {"kind": "paragraph", "text": "Sample Hotel rates - issued on 01 February 2031", "pages": [1]},
            {"kind": "table", "text": grid, "pages": [1]},
            {"kind": "paragraph", "text": "Meal supplements:", "pages": [1]},
            {"kind": "table", "text": MEALS, "pages": [1]},
            {"kind": "list_item", "text": "A rollaway bed is charged at AED 37 per night.", "pages": [2]},
            {"kind": "list_item", "text": "يتم احتساب سرير إضافي للأطفال مجاناً", "pages": [2]},
        ],
    }


def sample(doc_id: str = "kbdoc-1", uploaded: str = "2031-02-01T10:00:00", queues: list[str] | None = None,
           grid: str = GRID) -> Any:
    return parse_normalized(normalized(grid), doc_id=doc_id, filename=f"{doc_id}.pdf", uploaded=uploaded,
                            queues=queues if queues is not None else ["Q1"])


# ---- parsing ------------------------------------------------------------------------------------


def test_dates_and_numbers_are_parsed_as_printed():
    assert str(parse_date("1-Mar-31")) == "2031-03-01"
    assert str(parse_date("09th Dec 2031")) == "2031-12-09"
    assert str(parse_date("2031-12-09")) == "2031-12-09"
    assert parse_date("Busy") is None
    assert parse_number("1,111") == Decimal("1111")
    assert parse_number("AED 37") == Decimal("37")
    assert parse_number("92.50") == Decimal("92.50")
    assert parse_number("30%") is None and parse_number("Built-in") is None


def test_markdown_table_header_columns_and_escaped_pipes():
    header, body = parse_markdown_table("| A | B \\| C |\n| --- | --- |\n| 1 | 2 |")
    assert header == ["A", "B | C"] and body == [["1", "2"]]
    assert parse_markdown_table("not a table") is None


def test_tables_get_unique_columns_and_date_columns_found_from_the_cells():
    doc = sample()
    grid, meals = doc.tables
    assert grid.columns[:2] == ["Sample Hotel / Dates", "Sample Hotel / Dates (2)"]
    assert grid.date_columns == ["Sample Hotel / Dates", "Sample Hotel / Dates (2)"]
    assert meals.date_columns == []
    assert [str(d) for d in grid.coverage()] == ["2031-03-01", "2031-03-31"]
    assert grid.context.startswith("Sample Hotel rates")
    assert meals.context == "Meal supplements:"


def test_cache_rereads_a_changed_file(tmp_path: Path):
    path = tmp_path / "normalized.json"
    path.write_text(json.dumps(normalized()), encoding="utf-8")
    first = load_document(path, doc_id="kbdoc-9", filename="a.pdf")
    changed = normalized(GRID.replace("| 121 |", "| 127 |"))
    path.write_text(json.dumps(changed) + " ", encoding="utf-8")       # new size, so a new cache stamp
    second = load_document(path, doc_id="kbdoc-9", filename="a.pdf")
    assert first.tables[0].rows[0].cells["Garden Room / Double"] == "121"
    assert second.tables[0].rows[0].cells["Garden Room / Double"] == "127"
    CACHE._items.clear()


# ---- tools --------------------------------------------------------------------------------------


def test_get_value_reads_the_row_whose_dates_contain_the_day():
    tools = DocTools([sample()])
    out = tools.get_value("kbdoc-1:T1", "2031-03-11", "Garden Room / Double")
    assert out["found"] and out["number"] == 1111 and out["row"] == 2
    assert out["date_range"] == ["2031-03-11", "2031-03-20"]
    assert out["row_labels"]["Sample Hotel / Season"] == "Quiet"
    assert tools.used == ["kbdoc-1"]


def test_get_value_outside_the_table_is_not_found():
    out = DocTools([sample()]).get_value("kbdoc-1:T1", "2031-05-01", "Garden Room / Double")
    assert out["found"] is False and out["coverage"] == ["2031-03-01", "2031-03-31"]


def test_columns_resolve_to_the_closest_name_or_report_candidates():
    tools = DocTools([sample()])
    table = tools._table("kbdoc-1:T1")
    assert tools.resolve_column(table, "garden double")[0] == "Garden Room / Double"
    assert tools.resolve_column(table, "garden terrace double")[0] == "Garden Room with Terrace / Double"
    assert tools.resolve_column(table, "terrace")[0] == "Garden Room with Terrace / Double"
    col, cands = tools.resolve_column(table, "double")                  # which room? ask, do not pick
    assert col is None and {"Garden Room / Double", "Garden Room with Terrace / Double"} <= set(cands)
    col, cands = tools.resolve_column(table, "penthouse double")
    assert col is None and cands
    with pytest.raises(ValueError, match="ambiguous"):
        tools.get_value("kbdoc-1:T1", "2031-03-02", "double")


def test_sum_over_nights_charges_check_in_to_the_night_before_check_out_across_ranges():
    out = DocTools([sample()]).sum_over_nights("kbdoc-1:T1", "Garden Room / Double", "2031-03-09", "2031-03-12")
    assert out["nights"] == 3 and out["check_out"] == "2031-03-12"
    assert [p["night"] for p in out["per_night"]] == ["2031-03-09", "2031-03-10", "2031-03-11"]
    assert [p["value"] for p in out["per_night"]] == [121, 121, 1111]
    assert out["total"] == 1353 and out["complete"] is True


def test_sum_over_nights_reports_nights_it_cannot_price_instead_of_guessing():
    out = DocTools([sample()]).sum_over_nights("kbdoc-1:T1", "Garden Room / Double", "2031-03-30", nights=3)
    assert out["complete"] is False
    assert out["nights_without_value"] == ["2031-03-30", "2031-03-31", "2031-04-01"]   # "Built-in", then no row
    assert out["total"] == 0


def test_sum_over_nights_multiplier_and_inconsistent_nights():
    tools = DocTools([sample()])
    out = tools.sum_over_nights("kbdoc-1:T1", "Garden Room / Single", "2031-03-01", nights=2, multiplier=3)
    assert out["sum_of_nights"] == 222 and out["total"] == 666
    with pytest.raises(ValueError):
        tools.sum_over_nights("kbdoc-1:T1", "Garden Room / Single", "2031-03-01", "2031-03-03", nights=5)


def test_lowest_value_and_rows_by_date_and_filters():
    tools = DocTools([sample()])
    low = tools.lowest_value("2031-03-01", "2031-03-31", columns=["Garden Room / Single"])
    assert [x["value"] for x in low["lowest"][:2]] == [101, 111]
    found = tools.find_rows_by_date("2031-03-21")
    assert found["results"][0]["rows"][0]["row"] == 3
    rows = tools.get_table_rows("kbdoc-1:T2", filters={"season": "quiet"})
    assert rows["matched"] == 1 and rows["rows"][0]["cells"]["Adult Supplement (AED)"] == "61"


def test_search_finds_text_and_table_rows_also_in_arabic():
    tools = DocTools([sample()])
    hit = tools.search_documents("rollaway bed")["results"][0]
    assert "AED 37" in hit["text"] and hit["page"] == 2
    assert "سرير" in tools.search_documents("سرير إضافي")["results"][0]["text"]
    assert tools.search_documents("half board quiet")["results"][0]["row"] == 2


def test_calculator_is_exact_and_refuses_anything_but_arithmetic():
    assert calculate("1,111 + 2 x 121") == Decimal("1353.00")
    assert calculate("1000 * (1 - 17%)") == Decimal("830.00")
    assert calculate("10 / 3") == Decimal("3.33")
    for bad in ("__import__('os')", "2 ** 999999", "abs(-1)", "1/0"):
        with pytest.raises((ValueError, ArithmeticError, SyntaxError)):
            calculate(bad)


@pytest.mark.asyncio
async def test_tool_errors_come_back_as_results_not_exceptions():
    tools = DocTools([sample()])
    assert "error" in await tools.run("get_value", {"table": "nope", "date": "2031-03-01", "column": "x"})
    assert "error" in await tools.run("get_value", {"table": "kbdoc-1:T1", "date": "someday", "column": "x"})
    assert "error" in await tools.run("os_system", {})
    assert "error" in await tools.run("calculate", {"expression": "1/0"})
    assert "knowledge_search" not in {s["function"]["name"] for s in tools.schemas()}


def test_newest_document_of_a_queue_is_marked_and_listed_first():
    old = sample("kbdoc-1", uploaded="2031-01-01T00:00:00")
    new = sample("kbdoc-2", uploaded="2031-02-01T00:00:00")
    other = sample("kbdoc-3", uploaded="2030-01-01T00:00:00", queues=["Q2"])
    tools = DocTools([old, other, new])
    listed = tools.list_documents()["documents"]
    assert [d["document"] for d in listed] == ["kbdoc-2", "kbdoc-1", "kbdoc-3"]
    assert {d["document"]: d["newest_in_queue"] for d in listed} == {"kbdoc-2": True, "kbdoc-1": False, "kbdoc-3": True}
    assert "OLDER" in tools.overview()


def test_overview_prints_text_and_small_tables_but_only_describes_date_tables():
    text = DocTools([sample()]).overview()
    assert "rollaway bed is charged at AED 37" in text
    assert "| Quiet | Half Board | 61 |" in text
    assert "[TABLE kbdoc-1:T1: 3 rows, dates 2031-03-01 to 2031-03-31" in text
    assert "1,111" not in text                       # grid values only through the tools


def test_overview_is_capped_and_points_to_read_document():
    docs = [sample(f"kbdoc-{i}", uploaded=f"2031-01-0{i}") for i in range(1, 6)]
    text = DocTools(docs).overview(max_chars=1500)
    assert len(text) < 2200
    assert "read_document" in text


# ---- the loop -----------------------------------------------------------------------------------


class FakeClient:
    """Plays back scripted responses and records what it was sent."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []
        self.provider = SimpleNamespace(aclose=self._aclose)
        self.closed = False

    async def _aclose(self) -> None:
        self.closed = True

    async def achat(self, messages, **kwargs):
        self.calls.append({"messages": [dict(m) for m in messages], **kwargs})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def reply(content: str = "", calls: list[tuple[str, dict]] | None = None, tokens: tuple[int, int] = (10, 5)):
    tool_calls = [{"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
                  for i, (n, a) in enumerate(calls or [])] or None
    usage = SimpleNamespace(prompt_tokens=tokens[0], completion_tokens=tokens[1], cost_usd=None)
    return SimpleNamespace(content=content, tool_calls=tool_calls, usage=usage)


@pytest.mark.asyncio
async def test_loop_runs_tools_and_returns_the_answer_with_usage_and_trace():
    tools = DocTools([sample()])
    client = FakeClient([
        reply(calls=[("sum_over_nights", {"table": "kbdoc-1:T1", "column": "garden double",
                                          "check_in": "2031-03-09", "check_out": "2031-03-12"})]),
        reply(calls=[("calculate", {"expression": "1353 + 3 * 37"})]),
        reply("Total: AED 1,464"),
    ])
    turn = await run_tool_turn(client, tools, system_prompt="sys", history=[], user_message="q")
    assert turn.text == "Total: AED 1,464" and turn.error is None
    assert turn.llm_calls == 3 and turn.prompt_tokens == 30 and turn.completion_tokens == 15
    assert [t["tool"] for t in turn.trace] == ["sum_over_nights", "calculate"]
    assert "total 1353" in turn.trace[0]["summary"] and "= 1464" in turn.trace[1]["summary"]
    tool_msgs = [m for m in client.calls[2]["messages"] if m["role"] == "tool"]
    assert json.loads(tool_msgs[0]["content"])["total"] == 1353
    assert client.calls[0]["temperature"] == 0.0 and client.calls[0]["tools"]


@pytest.mark.asyncio
async def test_loop_stops_after_the_step_budget_with_a_final_call_without_tools():
    tools = DocTools([sample()])
    loop_reply = reply(calls=[("list_documents", {})])
    client = FakeClient([loop_reply, loop_reply, reply("best effort")])
    turn = await run_tool_turn(client, tools, system_prompt="s", history=[], user_message="q", max_steps=2)
    assert turn.stopped and turn.text == "best effort"
    assert "tools" not in client.calls[-1] or not client.calls[-1].get("tools")


@pytest.mark.asyncio
async def test_loop_reports_llm_errors_and_bad_arguments():
    tools = DocTools([sample()])
    bad_args = SimpleNamespace(content="", usage=None, tool_calls=[
        {"id": "x", "type": "function", "function": {"name": "get_value", "arguments": "{not json"}}])
    client = FakeClient([bad_args, RuntimeError("provider down")])
    turn = await run_tool_turn(client, tools, system_prompt="s", history=[], user_message="q")
    assert isinstance(turn.error, RuntimeError) and turn.llm_calls == 1
    assert "not valid JSON" in turn.trace[0]["summary"]


def test_system_prompt_keeps_the_account_prompt_and_adds_rules_and_documents():
    prompt = build_system_prompt("You are the hotel desk. {context}", DocTools([sample()]))
    assert prompt.startswith("You are the hotel desk.") and "{context}" not in prompt
    assert RULES.strip() in prompt and "## Document kbdoc-1" in prompt


# ---- chat wiring (fake database, fake model) ------------------------------------------------------


class FakeDb:
    def __init__(self, documents: list[dict], messages: list[dict]) -> None:
        self.documents, self.messages = documents, messages
        self.sql: list[tuple[str, dict]] = []

    async def fetch_all(self, sql: str, params: dict | None = None):
        self.sql.append((sql, dict(params or {})))
        if "AIVA_kb_documents" in sql:
            wanted = {v for k, v in (params or {}).items() if k.startswith("v")}
            return [d for d in self.documents if not wanted or d["vertical"] in wanted]
        if "AIVA_chat_messages" in sql:
            return list(reversed(self.messages))[: params["limit"]]
        raise AssertionError(sql)


def store_doc(root: Path, name: str, data: dict) -> str:
    folder = root / "kb" / name
    folder.mkdir(parents=True)
    (folder / "normalized.json").write_text(json.dumps(data), encoding="utf-8")
    return str(folder)


@pytest.fixture
def wired(tmp_path: Path, monkeypatch):
    CACHE._items.clear()
    monkeypatch.setattr(chat_mod, "get_doc_intel_settings", lambda: SimpleNamespace(storage_path=tmp_path))
    seen: dict[str, Any] = {}

    async def prompt(db, account_id):
        return "Account prompt.", None

    async def llm(db, account_id):
        return {"provider": "openai", "model_name": "m", "max_tokens": None}

    async def cost(**kwargs):
        return 0.5

    def make_client(row, settings):
        return seen["client"]

    monkeypatch.setattr(chat_mod, "load_active_prompt", prompt)
    monkeypatch.setattr(chat_mod, "load_llm_config", llm)
    monkeypatch.setattr(chat_mod, "estimate_llm_cost_egp", cost)
    monkeypatch.setattr(chat_mod, "_build_llm_client", make_client)
    yield tmp_path, seen
    CACHE._items.clear()


def settings(accounts: str = "24") -> Any:
    return SimpleNamespace(chat_doc_tools_accounts=accounts, llm_default_model="m", llm_default_provider="openai",
                           kb_source_max_count=1)


def test_enabled_accounts_are_parsed_from_the_setting():
    assert chat_mod.enabled_account_ids(settings(" 24, 7;x,")) == {24, 7}
    assert chat_mod.doc_tools_enabled(settings(""), 24) is False
    assert chat_mod.doc_tools_enabled(settings("24"), 3) is False


async def _answer(db, **kw):
    return await chat_mod.answer_with_doc_tools(
        db, None, account_id=24, corpus_id="c", session_id=1, user_message=kw.get("question", "q"),
        verticals=kw.get("verticals", ["Q1", "kbdoc-1"]), kb_base="", settings=settings(), started=0.0)


@pytest.mark.asyncio
async def test_answer_uses_the_chats_published_extraction(wired):
    root, seen = wired
    folder = store_doc(root, "a1", normalized())
    db = FakeDb([{"id": 1, "filename": "sample.pdf", "vertical": "kbdoc-1", "queue_keys": '["Q1"]',
                  "storage_dir": folder, "created_at": None, "published_at": "2031-02-01T00:00:00"}],
                [{"sender_type": "USER", "message_text": "earlier"}, {"sender_type": "AI", "message_text": "ok"},
                 {"sender_type": "USER", "message_text": "q"}])
    seen["client"] = FakeClient([reply(calls=[("get_value", {"table": "kbdoc-1:T1", "date": "2031-03-02",
                                                              "column": "garden single"})]), reply("AED 111")])
    text, result = await _answer(db)
    assert text == "AED 111" and result.full_text == "AED 111" and result.error is None
    assert result.retrieval_status == "SUCCESS" and result.total_cost == 0.5
    assert result.chunks_used[0]["text"].startswith("[document tools] get_value")
    sent = seen["client"].calls[0]["messages"]
    assert sent[0]["role"] == "system" and "Account prompt." in sent[0]["content"]
    assert [m["content"] for m in sent[1:]] == ["earlier", "ok", "q"]           # question not doubled
    assert seen["client"].closed
    assert all("UPDATE" not in s and "INSERT" not in s for s, _ in db.sql)       # read-only


@pytest.mark.asyncio
async def test_no_published_extraction_means_the_normal_chat(wired):
    root, seen = wired
    db = FakeDb([], [])
    assert await _answer(db) is None
    assert await _answer(db, verticals=["Q1"]) is None                           # queue without documents


@pytest.mark.asyncio
async def test_a_storage_dir_outside_the_document_store_is_ignored(wired, tmp_path_factory):
    root, seen = wired
    outside = tmp_path_factory.mktemp("elsewhere")
    (outside / "normalized.json").write_text(json.dumps(normalized()), encoding="utf-8")
    db = FakeDb([{"id": 1, "filename": "x.pdf", "vertical": "kbdoc-1", "queue_keys": "[]",
                  "storage_dir": str(outside), "created_at": None, "published_at": None}], [])
    assert await _answer(db) is None


@pytest.mark.asyncio
async def test_first_call_rejected_falls_back_but_a_later_failure_is_reported(wired):
    root, seen = wired
    folder = store_doc(root, "a1", normalized())
    row = {"id": 1, "filename": "s.pdf", "vertical": "kbdoc-1", "queue_keys": "[]", "storage_dir": folder,
           "created_at": None, "published_at": None}
    seen["client"] = FakeClient([RuntimeError("tools not supported")])
    assert await _answer(FakeDb([row], [])) is None
    seen["client"] = FakeClient([reply(calls=[("list_documents", {})]), RuntimeError('{"error": {"message": "boom"}}')])
    text, result = await _answer(FakeDb([row], []))
    assert result.error == "boom" and text == ""
