"""Deterministic tools over a chat's published documents.

The model chooses a tool and its arguments; every date match, lookup, sum, minimum and
calculation happens here in plain Python. A value that is not in a document is reported
as not found, never estimated. Nothing here is specific to one customer or file layout:
tables are used through the column names and date columns found in them.
"""
from __future__ import annotations

import ast
import datetime as dt
import json
import math
import operator
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from decimal import ROUND_HALF_UP, Decimal, DivisionByZero, InvalidOperation, localcontext
from typing import Any

from .store import Document, Row, Table, clean, parse_date, parse_number

_WORD = re.compile(r"[^\W_]+", re.U)
_AR_MARKS = re.compile(r"[ً-ْٰـ]")
_AR_LETTERS = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي"})
STOP = {"the", "a", "an", "of", "for", "and", "or", "to", "in", "on", "is", "are", "what", "which", "with", "by",
        "at", "be", "this", "that", "from", "per", "as", "all", "any", "room", "rate", "rates", "price"}
# A table bigger than this, or any table with date columns, is described instead of printed in full.
INLINE_TABLE_ROWS = 40
MAX_NIGHTS = 366

KnowledgeSearch = Callable[[str], Awaitable[list[dict[str, Any]]]]


def toks(text: str) -> set[str]:
    text = _AR_MARKS.sub("", (text or "").lower()).translate(_AR_LETTERS)
    return set(_WORD.findall(text))


def num(value: Decimal | None) -> int | float | None:
    if value is None:
        return None
    return int(value) if value == value.to_integral_value() else float(value)


def _day(value: Any) -> dt.date:
    day = parse_date(value)
    if day is None:
        raise ValueError(f"date {value!r} not understood; pass YYYY-MM-DD")
    return day


class DocTools:
    def __init__(self, documents: list[Document], knowledge_search: KnowledgeSearch | None = None) -> None:
        self.documents = sorted(documents, key=lambda d: d.uploaded, reverse=True)   # newest first
        self._docs = {d.id.lower(): d for d in self.documents}
        self._tables = {t.id.lower(): t for d in self.documents for t in d.tables}
        self._knowledge_search = knowledge_search
        self.used: list[str] = []          # documents whose values or text a tool returned

    # ---- dispatch -----------------------------------------------------------------------------

    def schemas(self) -> list[dict[str, Any]]:
        return [s for s in SCHEMAS if self._knowledge_search or s["function"]["name"] != "knowledge_search"]

    async def run(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name not in {s["function"]["name"] for s in self.schemas()}:
            return {"error": f"unknown tool {name!r}"}
        if not isinstance(args, dict):
            return {"error": "arguments must be a JSON object"}
        try:
            if name == "knowledge_search":
                return await self.knowledge_search(**args)
            return getattr(self, name)(**args)
        except (KeyError, ValueError, TypeError, ArithmeticError, SyntaxError, RecursionError) as exc:
            message = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
            return {"error": f"{type(exc).__name__}: {message}"}

    # ---- helpers ------------------------------------------------------------------------------

    def _note_used(self, doc_id: str) -> None:
        if doc_id not in self.used:
            self.used.append(doc_id)

    def _scope(self, document: str | None) -> list[Document]:
        if not document or clean(document).lower() in ("all", "*"):
            return list(self.documents)
        key = clean(document).lower()
        if key in self._docs:
            return [self._docs[key]]
        named = [d for d in self.documents if d.filename.lower() == key] or \
                [d for d in self.documents if key in d.filename.lower()]
        if len(named) == 1:
            return named
        raise KeyError(f"unknown or ambiguous document {document!r}; known: "
                       + ", ".join(f"{d.id} ({d.filename})" for d in self.documents))

    def _table(self, table_id: str) -> Table:
        table = self._tables.get(clean(table_id).lower())
        if table is None:
            raise KeyError(f"no table {table_id!r}; known: {', '.join(t.id for t in self._all_tables())}")
        return table

    def _all_tables(self, docs: list[Document] | None = None) -> list[Table]:
        return [t for d in (docs if docs is not None else self.documents) for t in d.tables]

    def _file(self, doc_id: str) -> str:
        doc = self._docs.get(doc_id.lower())
        return doc.filename if doc else doc_id

    def newest_in_queue(self, doc: Document) -> bool:
        """False when a newer published document shares one of its queues."""
        return not any(o.uploaded > doc.uploaded and set(o.queues) & set(doc.queues)
                       for o in self.documents if o is not doc)

    def resolve_column(self, table: Table, query: str) -> tuple[str | None, list[str]]:
        """The column named by `query`, or (None, candidates) when it is ambiguous or unknown.

        A column is chosen only when the match is unique: the exact name; else the only column
        whose words match the query's words both ways ("deluxe double" = "Deluxe Room / Double",
        not "Deluxe Room with Balcony / Double"); else the only column containing all the
        query's words. "double" alone in a grid of several rooms is ambiguous."""
        q = clean(query).lower()
        for col in table.columns:
            if col.lower() == q:
                return col, []
        wanted = toks(q) - STOP or toks(q)
        if not wanted:
            return None, table.columns[:10]
        containing = [c for c in table.columns if wanted <= toks(c)]
        both_ways = [c for c in containing if toks(c) - STOP <= wanted]
        if len(both_ways) == 1:
            return both_ways[0], []
        if len(containing) == 1:
            return containing[0], []
        if containing:
            return None, sorted(containing, key=lambda c: len(toks(c)))[:10]
        near = sorted(table.columns, key=lambda c: -len(wanted & toks(c)))
        return None, near[:10]

    def _column(self, table: Table, query: str) -> str:
        col, cands = self.resolve_column(table, query)
        if col is None:
            raise ValueError(f"column {query!r} is ambiguous or unknown in {table.id}; candidates: {cands}")
        return col

    def _covering(self, table: Table, day: dt.date) -> list[Row]:
        out = []
        for row in table.rows:
            rng = table.date_range(row)
            if rng and rng[0] <= day <= rng[1]:
                out.append(row)
        return out

    def _labels(self, table: Table, row: Row) -> dict[str, str]:
        """The row's descriptive cells (season, discount, ...): not dates, not plain numbers."""
        out = {}
        for col in table.columns:
            text = row.cells.get(col, "")
            if col in table.date_columns or not text or parse_number(text) is not None:
                continue
            out[col] = text
            if len(out) >= 4:
                break
        return out

    def _row_out(self, table: Table, row: Row) -> dict[str, Any]:
        out: dict[str, Any] = {"row": row.index, "cells": {c: v for c, v in row.cells.items() if v}}
        rng = table.date_range(row)
        if rng:
            out["date_range"] = [rng[0].isoformat(), rng[1].isoformat()]
        return out

    def _where(self, table: Table) -> dict[str, Any]:
        return {"table": table.id, "document": table.document, "file": self._file(table.document), "page": table.page}

    def _coverage(self, table: Table) -> list[str] | None:
        cov = table.coverage()
        return [cov[0].isoformat(), cov[1].isoformat()] if cov else None

    # ---- overview (goes into the system prompt) -----------------------------------------------

    def render(self, doc: Document, page: int | None = None) -> str:
        """The document as text in reading order; tables with dates are described, not printed."""
        lines: list[str] = []
        tables = {t.id: t for t in doc.tables}
        for block in doc.blocks:
            if page is not None and block.page != page:
                continue
            where = f"[p.{block.page}] " if block.page else ""
            if block.table:
                t = tables[block.table]
                if t.date_columns or len(t.rows) > INLINE_TABLE_ROWS:
                    cov = self._coverage(t)
                    lines.append(
                        f"{where}[TABLE {t.id}: {len(t.rows)} rows"
                        + (f", dates {cov[0]} to {cov[1]} (date columns: {', '.join(t.date_columns)})" if cov else "")
                        + f". Columns: {' | '.join(t.columns)}. Read its values only with the table tools.]")
                else:
                    lines.append(f"{where}[TABLE {t.id}]\n{t.markdown}")
            else:
                lines.append(f"{where}{block.text}")
        return "\n".join(lines)

    def overview(self, max_chars: int = 16000) -> str:
        parts: list[str] = []
        budget = max_chars
        for doc in self.documents:
            head = (f"## Document {doc.id}: file \"{doc.filename}\""
                    + (f", published {doc.uploaded[:10]}" if doc.uploaded else "")
                    + (f", queues {', '.join(doc.queues)}" if doc.queues else "")
                    + ("" if self.newest_in_queue(doc) else
                       " (OLDER: a newer document in the same queue exists; prefer the newer one for the same dates)"))
            body = self.render(doc)
            if len(head) + len(body) + 2 > budget:
                keep = max(0, budget - len(head) - 200)
                body = body[:keep] + f"\n[... more: read_document(document=\"{doc.id}\", offset={keep})]"
            parts.append(f"{head}\n{body}")
            budget -= len(parts[-1]) + 2
            if budget <= 300:
                rest = self.documents[len(parts):]
                if rest:
                    parts.append("More documents (use read_document): "
                                 + ", ".join(f"{d.id} ({d.filename})" for d in rest))
                break
        return "\n\n".join(parts)

    # ---- tools --------------------------------------------------------------------------------

    def list_documents(self) -> dict[str, Any]:
        return {"documents": [{"document": d.id, "file": d.filename, "published": d.uploaded, "queues": d.queues,
                               "pages": d.pages, "tables": [t.id for t in d.tables],
                               "newest_in_queue": self.newest_in_queue(d)} for d in self.documents],
                "note": "Newest first. When two documents of the same queue cover the same dates, use the newest."}

    def read_document(self, document: str, page: int | None = None, offset: int = 0, max_chars: int = 8000) -> dict:
        doc = self._scope(document)
        if len(doc) != 1:
            raise ValueError("name one document")
        d = doc[0]
        text = self.render(d, int(page) if page is not None else None)
        offset = max(0, int(offset))
        size = min(max(500, int(max_chars)), 12000)
        piece = text[offset:offset + size]
        self._note_used(d.id)
        return {"document": d.id, "file": d.filename, "page": page, "text": piece,
                "next_offset": offset + size if offset + size < len(text) else None}

    def search_documents(self, query: str, document: str | None = None, limit: int = 8) -> dict[str, Any]:
        wanted = toks(query) - STOP or toks(query)
        if not wanted:
            return {"results": [], "error": "empty query"}
        items: list[tuple[dict[str, Any], set[str]]] = []
        for d in self._scope(document):
            for block in d.blocks:
                if block.text:
                    items.append(({"document": d.id, "file": d.filename, "page": block.page, "kind": block.kind,
                                   "text": block.text[:700]}, toks(block.text)))
            for t in d.tables:
                for row in t.rows:
                    text = "; ".join(f"{c}: {v}" for c, v in row.cells.items() if v)
                    items.append(({**self._where(t), "row": row.index, "text": text[:700]}, toks(text)))
        df = Counter(w for _, words in items for w in words)
        n = max(len(items), 1)
        phrase = clean(query).lower()
        scored = []
        for item, words in items:
            hit = wanted & words
            if hit:
                score = sum(math.log(1 + n / df[w]) for w in hit) + (2.0 if phrase and phrase in item["text"].lower() else 0)
                scored.append((score, item))
        scored.sort(key=lambda x: -x[0])
        results = [item for _, item in scored[:max(1, min(int(limit), 20))]]
        for r in results:
            self._note_used(r["document"])
        return {"results": results, "found": bool(results)}

    def list_tables(self, document: str | None = None) -> dict[str, Any]:
        return {"tables": [{**self._where(t), "context": t.context, "columns": t.columns,
                            "date_columns": t.date_columns, "date_coverage": self._coverage(t), "rows": len(t.rows)}
                           for t in self._all_tables(self._scope(document))]}

    def get_table_rows(self, table: str, filters: dict[str, str] | None = None, limit: int = 40,
                       offset: int = 0) -> dict[str, Any]:
        t = self._table(table)
        conds = [(self._column(t, col), clean(needle).lower()) for col, needle in (filters or {}).items()]
        rows = [r for r in t.rows if all(n in r.cells.get(c, "").lower() for c, n in conds)]
        offset = max(0, int(offset))
        page = rows[offset:offset + max(1, min(int(limit), 100))]
        self._note_used(t.document)
        return {**self._where(t), "columns": t.columns, "matched": len(rows), "returned": len(page),
                "rows": [self._row_out(t, r) for r in page]}

    def find_rows_by_date(self, date: str, table: str | None = None, document: str | None = None) -> dict[str, Any]:
        day = _day(date)
        tables = [self._table(table)] if table else [t for t in self._all_tables(self._scope(document)) if t.date_columns]
        out = []
        for t in tables:
            if not t.date_columns:
                out.append({**self._where(t), "error": "this table has no date columns"})
                continue
            hits = self._covering(t, day)
            if hits:
                self._note_used(t.document)
            out.append({**self._where(t), "date": day.isoformat(), "found": bool(hits),
                        "coverage": self._coverage(t), "rows": [self._row_out(t, r) for r in hits]})
        return {"results": out}

    def get_value(self, table: str, date: str, column: str) -> dict[str, Any]:
        t = self._table(table)
        day = _day(date)
        col = self._column(t, column)
        hits = self._covering(t, day)
        if not hits:
            return {**self._where(t), "date": day.isoformat(), "column": col, "found": False,
                    "coverage": self._coverage(t), "note": "no row of this table covers the date"}
        row = hits[0]
        text = row.cells.get(col, "")
        self._note_used(t.document)
        out = {**self._where(t), "date": day.isoformat(), "column": col, "found": bool(text), "text": text,
               "number": num(parse_number(text)), "row": row.index,
               "date_range": [x.isoformat() for x in t.date_range(row)],  # type: ignore[union-attr]
               "row_labels": self._labels(t, row)}
        if len(hits) > 1:
            out["warning"] = f"{len(hits)} rows cover this date (rows {[r.index for r in hits]}); the first is used"
        return out

    def sum_over_nights(self, table: str, column: str, check_in: str, check_out: str | None = None,
                        nights: int | None = None, multiplier: float | int | str = 1) -> dict[str, Any]:
        t = self._table(table)
        col = self._column(t, column)
        start = _day(check_in)
        if check_out:
            count = (_day(check_out) - start).days
            if nights is not None and int(nights) != count:
                raise ValueError(f"check_in {start} to check_out {check_out} is {count} nights, not {nights}")
        elif nights is not None:
            count = int(nights)
        else:
            raise ValueError("give check_out (the departure date) or nights")
        if not 1 <= count <= MAX_NIGHTS:
            raise ValueError(f"the stay must be 1 to {MAX_NIGHTS} nights (got {count})")
        mult = Decimal(str(multiplier))
        per_night, missing, warnings = [], [], []
        total = Decimal(0)
        for i in range(count):
            day = start + dt.timedelta(days=i)
            hits = self._covering(t, day)
            value = parse_number(hits[0].cells.get(col, "")) if hits else None
            if value is None:
                missing.append(day.isoformat())
                continue
            if len(hits) > 1:
                warnings.append(f"{day.isoformat()}: {len(hits)} rows cover this night; row {hits[0].index} used")
            total += value
            per_night.append({"night": day.isoformat(), "value": num(value), "row": hits[0].index,
                              "date_range": [x.isoformat() for x in t.date_range(hits[0])],  # type: ignore[union-attr]
                              "row_labels": self._labels(t, hits[0])})
        grand = (total * mult).quantize(Decimal("0.01"), ROUND_HALF_UP)
        self._note_used(t.document)
        out = {**self._where(t), "column": col, "check_in": start.isoformat(),
               "check_out": (start + dt.timedelta(days=count)).isoformat(), "nights": count,
               "note": "nights are check_in up to the night before check_out; the check-out day is not charged",
               "per_night": per_night, "sum_of_nights": num(total), "multiplier": num(mult), "total": num(grand),
               "complete": not missing, "nights_without_value": missing}
        if warnings:
            out["warnings"] = warnings
        if missing:
            out["note_missing"] = ("some nights have no value in this table (outside its dates, or not a number): "
                                   "do not estimate them")
        return out

    def lowest_value(self, start_date: str, end_date: str, table: str | None = None, document: str | None = None,
                     columns: list[str] | None = None, top: int = 5) -> dict[str, Any]:
        a, b = _day(start_date), _day(end_date)
        if b < a:
            a, b = b, a
        tables = [self._table(table)] if table else [t for t in self._all_tables(self._scope(document)) if t.date_columns]
        found = []
        for t in tables:
            cols = [self._column(t, c) for c in columns] if columns else list(t.columns)
            cols = [c for c in cols if c not in t.date_columns]
            for row in t.rows:
                rng = t.date_range(row)
                if not rng or rng[1] < a or rng[0] > b:
                    continue
                for col in cols:
                    value = parse_number(row.cells.get(col, ""))
                    if value is not None:
                        found.append((value, t, row, col, rng))
        found.sort(key=lambda x: x[0])
        best = [{**self._where(t), "value": num(v), "column": col, "row": row.index,
                 "date_range": [rng[0].isoformat(), rng[1].isoformat()],
                 "overlap": [max(a, rng[0]).isoformat(), min(b, rng[1]).isoformat()],
                 "row_labels": self._labels(t, row)}
                for v, t, row, col, rng in found[:max(1, min(int(top), 20))]]
        for item in best:
            self._note_used(item["document"])
        return {"period": [a.isoformat(), b.isoformat()], "values_considered": len(found), "lowest": best}

    def calculate(self, expression: str) -> dict[str, Any]:
        return {"expression": expression, "result": num(calculate(expression))}

    async def knowledge_search(self, query: str) -> dict[str, Any]:
        if self._knowledge_search is None:
            return {"error": "knowledge search is not available"}
        chunks = await self._knowledge_search(clean(query))
        return {"results": [{"source": str(c.get("vertical") or c.get("parent_id") or ""),
                             "text": str(c.get("text") or c.get("content") or "")[:1500]} for c in chunks[:6]],
                "found": bool(chunks)}


# ---- calculator ---------------------------------------------------------------------------------

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
MAX_EXPRESSION = 400


def calculate(expression: str) -> Decimal:
    """Exact decimal arithmetic: numbers, + - * /, parentheses and percentages (10% = 0.10)."""
    text = str(expression or "")
    if len(text) > MAX_EXPRESSION:
        raise ValueError(f"expression longer than {MAX_EXPRESSION} characters")
    text = text.replace(",", "").replace("×", "*").replace("x", "*").replace("X", "*").replace("÷", "/")
    text = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"(\1/100)", text)
    text = re.sub(r"\b(?:AED|USD|EUR|SAR|EGP)\b", "", text, flags=re.I)

    def ev(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return Decimal(str(node.value))
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            value = ev(node.operand)
            return -value if isinstance(node.op, ast.USub) else value
        raise ValueError("only numbers, + - * /, % and parentheses are allowed")

    with localcontext() as ctx:
        ctx.prec = 34
        ctx.traps[DivisionByZero] = True
        ctx.traps[InvalidOperation] = True
        try:
            return ev(ast.parse(text, mode="eval")).quantize(Decimal("0.01"), ROUND_HALF_UP)
        except (DivisionByZero, InvalidOperation) as exc:
            raise ArithmeticError("division by zero or invalid number") from exc


def summarize(name: str, args: dict[str, Any], result: dict[str, Any]) -> str:
    """One line for the retrieval log: the tool, its arguments and the key of its answer."""
    if "error" in result:
        key = f"error: {result['error']}"
    elif name == "sum_over_nights":
        key = f"total {result.get('total')} over {result.get('nights')} nights, complete={result.get('complete')}"
    elif name == "get_value":
        key = f"{result.get('text')!r}" if result.get("found") else "not found"
    elif name == "calculate":
        key = f"= {result.get('result')}"
    elif "results" in result:
        key = f"{len(result['results'])} result(s)"
    elif "lowest" in result:
        key = f"lowest {[x['value'] for x in result['lowest'][:3]]}"
    else:
        key = "ok"
    return f"{name} {json.dumps(args, ensure_ascii=False, default=str)[:180]} -> {key}"[:300]


# ---- JSON schemas for the model ------------------------------------------------------------------


def _fn(name: str, desc: str, props: dict[str, Any], req: list[str]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object", "properties": props, "required": req}}}


_S, _I = {"type": "string"}, {"type": "integer"}
_DATE = {"type": "string", "description": "YYYY-MM-DD"}
_DOC = {"type": "string", "description": "document id (e.g. kbdoc-12) or file name; omit for all documents"}
_TABLE = {"type": "string", "description": "table id from the overview or list_tables, e.g. kbdoc-12:T2"}
_COLUMN = {"type": "string", "description": "column name from the overview, or its distinctive words "
                                            "(e.g. 'Deluxe Room / Double')"}
SCHEMAS = [
    _fn("list_documents", "The published documents of this chat, newest first, with their tables.", {}, []),
    _fn("read_document", "The text of one document in reading order (tables with dates are described, not printed). "
        "Use it for conditions, policies, supplements and notes.",
        {"document": _DOC, "page": _I, "offset": _I}, ["document"]),
    _fn("search_documents", "Keyword search over the text and the table rows of the documents.",
        {"query": _S, "document": _DOC, "limit": _I}, ["query"]),
    _fn("list_tables", "The tables: id, page, the text above them, columns, date columns, date coverage, rows.",
        {"document": _DOC}, []),
    _fn("get_table_rows", "Rows of a table, optionally filtered: filters maps a column name (or its words) to text "
        "that the cell must contain.", {"table": _TABLE, "filters": {"type": "object", "additionalProperties": _S},
                                        "limit": _I, "offset": _I}, ["table"]),
    _fn("find_rows_by_date", "The rows whose date range (inclusive) contains the date: in one table, or in every "
        "table with date columns.", {"date": _DATE, "table": _TABLE, "document": _DOC}, ["date"]),
    _fn("get_value", "One cell: the value of a column in the row whose date range contains the date.",
        {"table": _TABLE, "date": _DATE, "column": _COLUMN}, ["table", "date", "column"]),
    _fn("sum_over_nights", "Sum a column over the nights of a stay: each night from check_in up to the night before "
        "check_out uses the row whose dates contain it (stays across several date ranges are handled). The total is "
        "multiplied by `multiplier` (e.g. number of rooms or persons). Reports nights without a value.",
        {"table": _TABLE, "column": _COLUMN, "check_in": _DATE,
         "check_out": {"type": "string", "description": "YYYY-MM-DD, the departure day (not charged)"},
         "nights": {"type": "integer", "description": "only when no check_out date is known"},
         "multiplier": {"type": "number"}}, ["table", "column", "check_in"]),
    _fn("lowest_value", "The lowest numeric values in rows whose dates overlap a period, over all columns or the "
        "given ones.", {"start_date": _DATE, "end_date": _DATE, "table": _TABLE, "document": _DOC,
                        "columns": {"type": "array", "items": _S}, "top": _I}, ["start_date", "end_date"]),
    _fn("calculate", "Exact arithmetic with + - * /, parentheses and percentages (e.g. '1234 + 3 * 45', "
        "'4321 * (1 - 10%)'). Use it for every calculation.", {"expression": _S}, ["expression"]),
    _fn("knowledge_search", "Semantic search in this chat's knowledge base (also content that is not a document "
        "above). Use it when the documents do not contain the answer.", {"query": _S}, ["query"]),
]
