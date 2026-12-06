# Chat document tools

Answers questions from published documents through deterministic tools instead of the
top-k chunks. It was built for rate sheets (prices by date range, stays across seasons,
supplements and extra charges), where the normal chat can miss a chunk or misread a
table row. It is off by default and switched on per account.

## What changes for an enabled account

| | Normal chat (every other account) | Document tools (listed accounts) |
|---|---|---|
| What the model sees | the 10 chunks closest to the question | every published document of the chat's queues: all its text, small tables in full, and a description of each table that has dates |
| Table values | read by the model from chunk text | looked up by code: the row whose date range contains the night, the named column |
| Stays | added up by the model | `sum_over_nights`: each night from check-in to the night before check-out, across date ranges |
| Arithmetic | the model | `calculate`: exact decimal arithmetic |
| Missing values | may be guessed | reported as not found; the model is told not to estimate |
| Newer file for the same queue | both retrieved | the overview marks the older one, and the model is told to use the newest |

The documents are read from what Document Import saved for each document
(`<storage>/kb/<folder>/normalized.json`) when the question is asked. A newly published or
replaced file is therefore used from the next message on; nothing is specific to one
customer, file or layout.

## Switching it on

In the backend `.env`, list the account ids (comma-separated), then restart the backend:

```
CHAT_DOC_TOOLS_ACCOUNTS=24
```

Empty or missing means off for every account. The model is the account's own LLM config;
it must support tool calls (OpenAI-compatible `tools`).

## When it falls back to the normal chat

For an enabled account, the normal chat answers instead when:
- the chat's queues have no PUBLISHED document with a saved extraction, or
- the model rejects the first call (for example, it does not support tools), or
- anything unexpected fails before an answer starts.

## What it reads and writes

- Reads: `AIVA_kb_documents` (published documents of the account in the chat's queues),
  the latest messages of the session in `AIVA_chat_messages`, and `normalized.json` files.
  A file is used only if it is inside the Document Import storage folder.
- Writes: nothing new. The answer, the usage and the retrieval trace are saved by the chat
  router as before; the retrieval trace lists the tool calls (`[document tools] ...`).
- No database change and no new dependency.

## Code

- `backend/services/doc_tools/store.py`: reads `normalized.json`, parses Markdown tables,
  finds date columns from the cells.
- `backend/services/doc_tools/tools.py`: the tools and their schemas.
- `backend/services/doc_tools/loop.py`: the tool-calling turn and the extra rules for the model.
- `backend/services/doc_tools/chat.py`: loading the chat's documents, fall-back rules.
- `backend/services/rag.py`: one guarded block at the start of `stream_rag_response`.
- Tests: `backend/tests/test_doc_tools.py` (made-up documents only).
