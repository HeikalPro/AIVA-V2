"""Document tools for chat: answer from the published documents through deterministic tools.

Off unless the account is listed in CHAT_DOC_TOOLS_ACCOUNTS. For those accounts the model
does not get the top-k chunks; it gets an overview of the chat's published documents and
tools that read them (date-range lookups, sums over nights, a calculator, text search).
Every value and every calculation comes from code, not from the model.

Nothing here is specific to one customer or one file: documents are read from what
Document Import saved (normalized.json) at the time of the question, so a newly
published or replaced file is used on the next message.
"""
