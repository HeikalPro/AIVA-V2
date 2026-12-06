"""Read the published documents of a chat from the files Document Import saved.

Document Import keeps, for every document, ``<storage>/kb/<random>/normalized.json``:
text blocks in reading order, and tables as Markdown (header rows folded into one line,
e.g. "Deluxe Room / Double"). This module turns that into text blocks and tables with
named columns; columns whose cells are dates are found from the cells themselves.

Nothing here knows about hotels or any one customer. Parsed documents are cached by
file path, size and modification time, so a re-imported file is read again.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬", "0123456789.,")
_ORDINAL = re.compile(r"\b(\d{1,2})(st|nd|rd|th)\b", re.I)

DATE_FORMATS = (
    "%d-%b-%y", "%d-%b-%Y", "%d-%B-%y", "%d-%B-%Y",
    "%d %b %y", "%d %b %Y", "%d %B %Y", "%d %B %y",
    "%d/%m/%Y", "%d/%m/%y", "%d.%m.%Y", "%Y-%m-%d",
    "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y",
)

# A table needs at least this share of rows with a date in a column to treat it as a date column.
DATE_COLUMN_SHARE = 0.6
TEXT_KINDS = {"heading", "paragraph", "list_item", "caption", "footnote", "key_value", "code", "formula", "other"}


def clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def parse_date(value: Any) -> dt.date | None:
    """A date written in a cell or a question, or None. Day-first for numeric dates."""
    text = clean(value).translate(_ARABIC_DIGITS)
    if not text or len(text) > 24:
        return None
    text = _ORDINAL.sub(r"\1", text).replace("Sept", "Sep")
    for fmt in DATE_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


_CURRENCY = re.compile(r"^(?:AED|USD|EUR|GBP|SAR|EGP|QAR|KWD|OMR|BHD|\$|€|£)\s*|\s*(?:AED|USD|EUR|GBP|SAR|EGP|QAR|KWD|OMR|BHD)$", re.I)


def parse_number(value: Any) -> Decimal | None:
    """The number in a cell ("1,234", "AED 45", "12.75"), or None for text and percentages."""
    text = clean(value).translate(_ARABIC_DIGITS)
    text = _CURRENCY.sub("", text).replace(",", "").strip()
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


@dataclass
class Row:
    index: int                      # 1-based, in the order of the table
    cells: dict[str, str]           # column name -> cell text as printed


@dataclass
class Table:
    id: str                         # "<document>:T<n>"
    document: str
    page: int | None
    context: str                    # the text just above the table (often its title)
    columns: list[str]
    rows: list[Row]
    date_columns: list[str] = field(default_factory=list)
    markdown: str = ""              # the table as Document Import saved it

    def date_range(self, row: Row) -> tuple[dt.date, dt.date] | None:
        if not self.date_columns:
            return None
        start = parse_date(row.cells.get(self.date_columns[0]))
        end = parse_date(row.cells.get(self.date_columns[1])) if len(self.date_columns) > 1 else start
        if start and end:
            return (start, end) if start <= end else (end, start)
        return None

    def coverage(self) -> tuple[dt.date, dt.date] | None:
        ranges = [r for r in (self.date_range(row) for row in self.rows) if r]
        if not ranges:
            return None
        return min(a for a, _ in ranges), max(b for _, b in ranges)


@dataclass
class Block:
    kind: str
    text: str
    page: int | None
    heading_path: list[str]
    table: str | None = None        # table id, for a table block


@dataclass
class Document:
    id: str                         # the document's vertical, e.g. "kbdoc-207"
    filename: str
    uploaded: str                   # ISO date-time of publishing (or upload), "" when unknown
    queues: list[str]
    pages: int
    blocks: list[Block]
    tables: list[Table]


# ---- Markdown tables ------------------------------------------------------------------------

_SEPARATOR_CELL = re.compile(r"^:?-{3,}:?$")


def _split_row(line: str) -> list[str]:
    inner = line.strip()
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|") and not inner.endswith("\\|"):
        inner = inner[:-1]
    return [clean(c.replace("\\|", "|")) for c in re.split(r"(?<!\\)\|", inner)]


def parse_markdown_table(text: str) -> tuple[list[str], list[list[str]]] | None:
    """(header cells, body rows) of a Markdown table, or None when the text is not one."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines or not all(ln.lstrip().startswith("|") for ln in lines):
        return None
    rows = [_split_row(ln) for ln in lines]
    sep = next((i for i, r in enumerate(rows) if r and all(_SEPARATOR_CELL.match(c) for c in r if c) and any(r)), None)
    if sep is None:
        header, body = rows[0], rows[1:]
    else:
        head_rows = rows[:sep] or [[]]
        width = max(len(r) for r in head_rows)
        header = [" / ".join(dict.fromkeys(c for c in (r[i] if i < len(r) else "" for r in head_rows) if c))
                  for i in range(width)]
        body = rows[sep + 1:]
    return header, body


def _column_names(header: list[str], width: int) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for i in range(width):
        base = clean(header[i]) if i < len(header) and clean(header[i]) else f"Column {i + 1}"
        name, k = base, 2
        while name.lower() in seen:
            name, k = f"{base} ({k})", k + 1
        seen.add(name.lower())
        names.append(name)
    return names


def build_table(table_id: str, document: str, page: int | None, context: str, text: str) -> Table | None:
    parsed = parse_markdown_table(text)
    if parsed is None:
        return None
    header, body = parsed
    width = max([len(header), *(len(r) for r in body)]) if (header or body) else 0
    if width == 0:
        return None
    columns = _column_names(header, width)
    rows = [Row(i, {columns[c]: (r[c] if c < len(r) else "") for c in range(width)})
            for i, r in enumerate(body, start=1) if any(r)]
    table = Table(table_id, document, page, context, columns, rows, markdown=text.strip())
    if rows:
        hits = [c for c in columns
                if sum(parse_date(r.cells.get(c)) is not None for r in rows) >= max(1, DATE_COLUMN_SHARE * len(rows))]
        table.date_columns = hits[:2]
    return table


# ---- documents ------------------------------------------------------------------------------


def parse_normalized(data: dict[str, Any], *, doc_id: str, filename: str, uploaded: str = "",
                     queues: list[str] | None = None) -> Document:
    """A Document from the JSON that Document Import saved (``normalized.json``)."""
    blocks: list[Block] = []
    tables: list[Table] = []
    last_text = ""
    for raw in data.get("blocks") or []:
        kind = str(raw.get("kind") or "paragraph")
        text = str(raw.get("text") or "")
        pages = raw.get("pages") or []
        page = int(pages[0]) if pages else None
        path = [clean(h) for h in raw.get("heading_path") or []]
        if kind == "table":
            table = build_table(f"{doc_id}:T{len(tables) + 1}", doc_id, page, last_text, text)
            if table is not None:
                tables.append(table)
                blocks.append(Block("table", "", page, path, table.id))
                continue
            kind = "paragraph"           # not a Markdown table: keep it as text
        if clean(text):
            blocks.append(Block(kind if kind in TEXT_KINDS else "other", text.strip(), page, path))
            last_text = clean(text)[:160]
    pages = int(data.get("page_count") or 0)
    return Document(doc_id, filename or str(data.get("filename") or doc_id), uploaded, list(queues or []), pages,
                    blocks, tables)


class DocumentCache:
    """Parsed documents by path; an entry is reused only while the file's size and mtime match."""

    def __init__(self, max_entries: int = 64) -> None:
        self._max = max_entries
        self._lock = threading.Lock()
        self._items: OrderedDict[str, tuple[tuple[int, int], dict[str, Any]]] = OrderedDict()

    def load_json(self, path: Path) -> dict[str, Any]:
        stat = path.stat()
        key, stamp = str(path), (stat.st_size, stat.st_mtime_ns)
        with self._lock:
            hit = self._items.get(key)
            if hit and hit[0] == stamp:
                self._items.move_to_end(key)
                return hit[1]
        data = json.loads(path.read_text(encoding="utf-8"))
        with self._lock:
            self._items[key] = (stamp, data)
            self._items.move_to_end(key)
            while len(self._items) > self._max:
                self._items.popitem(last=False)
        return data


CACHE = DocumentCache()


def load_document(path: Path, *, doc_id: str, filename: str, uploaded: str = "",
                  queues: list[str] | None = None) -> Document:
    return parse_normalized(CACHE.load_json(path), doc_id=doc_id, filename=filename, uploaded=uploaded, queues=queues)
