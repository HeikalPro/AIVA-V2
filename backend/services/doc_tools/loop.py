"""The tool-calling turn: the model calls the document tools until it can answer.

Works with any OpenAI-compatible model that supports tool calls (through LLMClient.achat).
The final answer is returned whole; the chat stream's keepalive covers the wait.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .tools import DocTools, summarize

MAX_STEPS = 8
MAX_TOOL_RESULT_CHARS = 12000
_THINK = re.compile(r"<think>.*?</think>\s*", re.S)

RULES = """# Answering from the documents (document tools)

This chat answers from the published documents shown below. The text of each document is
shown; tables that contain dates (for example rate grids) are only described: their
values must be read with the tools.

- Read every value of a table with a tool (get_value, find_rows_by_date, sum_over_nights,
  lowest_value, get_table_rows). Never read a table value by eye, from memory, or from a
  neighbouring row, column, date range, occupancy or room type.
- For a stay, call sum_over_nights with check_in and check_out: it charges each night
  from check-in up to the night before check-out, using the row whose dates contain that
  night. The check-out day is never charged.
- Use calculate for every sum, product, difference or percentage that a tool did not
  already give you. Every number in your answer must come from a tool result, from the
  document text below, or from the user's message.
- Conditions, policies and charges (for example extra beds, children, meal plans,
  supplements, value adds, minimum stay, terms) are in the document text below: check it
  before answering anything that may depend on them, and include the charges the user
  asked for.
- If a tool reports that a value is not found, a date is outside the table, a night has
  no value, or a column is ambiguous: do not estimate. Say the information is not
  specified in the provided document, or ask which option the user means.
- If two documents of the same queue cover the same dates, use the newest one and name it.
- Name the file (and page) that each value comes from.
"""


@dataclass
class ToolTurn:
    text: str = ""
    error: Exception | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    provider_cost: float | None = None
    llm_calls: int = 0
    trace: list[dict[str, Any]] = field(default_factory=list)   # {"tool", "args", "summary", "ms"}
    stopped: bool = False                                         # step budget ran out


def build_system_prompt(account_prompt: str, tools: DocTools, *, overview_chars: int = 16000) -> str:
    base = (account_prompt or "").replace("{context}", "(See the documents below.)")
    return f"{base.rstrip()}\n\n{RULES}\n# Documents of this chat\n\n{tools.overview(overview_chars)}\n"


def _add_usage(turn: ToolTurn, response: Any) -> None:
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    turn.prompt_tokens += int(getattr(usage, "prompt_tokens", 0) or 0)
    turn.completion_tokens += int(getattr(usage, "completion_tokens", 0) or 0)
    cost = getattr(usage, "cost_usd", None)
    if cost is not None:
        turn.provider_cost = (turn.provider_cost or 0.0) + float(cost)


def _calls(response: Any) -> list[dict[str, Any]]:
    out = []
    for i, call in enumerate(getattr(response, "tool_calls", None) or []):
        fn = (call or {}).get("function") or {}
        if not fn.get("name"):
            continue
        out.append({"id": str(call.get("id") or f"call_{i}"), "type": "function",
                    "function": {"name": str(fn["name"]), "arguments": fn.get("arguments") or "{}"}})
    return out


def _tool_text(result: dict[str, Any]) -> str:
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) > MAX_TOOL_RESULT_CHARS:
        text = text[:MAX_TOOL_RESULT_CHARS] + " ... [truncated: narrow the query]"
    return text


async def run_tool_turn(
    client: Any,
    tools: DocTools,
    *,
    system_prompt: str,
    history: list[dict[str, str]],
    user_message: str,
    temperature: float = 0.0,
    max_tokens: int | None = None,
    max_steps: int = MAX_STEPS,
) -> ToolTurn:
    """Run one question to an answer. LLM errors end the turn with `error` set (never raised)."""
    turn = ToolTurn()
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}, *history,
                                      {"role": "user", "content": user_message}]
    schemas = tools.schemas()
    try:
        for _ in range(max_steps):
            response = await client.achat(messages, temperature=temperature, max_tokens=max_tokens, tools=schemas)
            turn.llm_calls += 1
            _add_usage(turn, response)
            calls = _calls(response)
            if not calls:
                turn.text = _THINK.sub("", response.content or "").strip()
                return turn
            messages.append({"role": "assistant", "content": response.content or "", "tool_calls": calls})
            for call in calls:
                try:
                    args = json.loads(call["function"]["arguments"] or "{}")
                except (json.JSONDecodeError, TypeError):
                    args = None
                started = time.perf_counter()
                if args is None:
                    result: dict[str, Any] = {"error": "the arguments are not valid JSON"}
                else:
                    result = await tools.run(call["function"]["name"], args)
                turn.trace.append({"tool": call["function"]["name"], "args": args,
                                   "summary": summarize(call["function"]["name"], args or {}, result),
                                   "ms": int((time.perf_counter() - started) * 1000)})
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": _tool_text(result)})
        # Step budget used up: one last call without tools, from what was gathered.
        turn.stopped = True
        messages.append({"role": "system", "content": "Tool budget used up. Answer now from the tool results above; "
                                                      "say clearly what could not be determined."})
        response = await client.achat(messages, temperature=temperature, max_tokens=max_tokens)
        turn.llm_calls += 1
        _add_usage(turn, response)
        turn.text = _THINK.sub("", response.content or "").strip()
    except Exception as exc:  # provider/network failure: reported to the caller, the chat stays usable
        turn.error = exc
    return turn
