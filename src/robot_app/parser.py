"""Task parsing: operator text -> ParsedIntent, using Qwen3 through Ollama.

The model only extracts what the operator said. Whether the table exists, the object is supported and the
request is allowed is decided afterwards in ``validation``, in ordinary code.
"""

from __future__ import annotations

from pydantic import ValidationError

from .commands import PARSED_INTENT_SCHEMA, ParsedIntent
from .ollama_client import OllamaClient, OllamaError

SYSTEM_PROMPT = """You extract a robot task from one operator command. Reply with JSON only.

Fields:
- intent: "navigate" if the operator only wants the robot to go somewhere;
  "pick_up" if the operator wants objects picked up, collected, cleared or removed;
  "unsupported" for anything else (questions, chit-chat, placing, pouring, cleaning, several tasks at once).
- table: the table the operator named, in the operator's words without "the" (for example "table B" or
  "coffee table"), or null if no table was named. Do not guess a table.
- object: the singular name of the object to pick up (for example "cup"), or null.
- quantity: "all" if every such object is meant ("all", "every", "clear the cups"), "one" for a single
  object, "some" for a number or part of them, "unspecified" if not said. null for navigate.
- reason: one short sentence, required when intent is "unsupported".

Examples:
"Pick up all cups at table B" -> {"intent":"pick_up","table":"table B","object":"cup","quantity":"all","reason":""}
"Go to table A" -> {"intent":"navigate","table":"table A","object":null,"quantity":null,"reason":""}
"Clear the mugs off the coffee table" -> {"intent":"pick_up","table":"coffee table","object":"mug","quantity":"all","reason":""}
"What time is it?" -> {"intent":"unsupported","table":null,"object":null,"quantity":null,"reason":"Not a robot task."}
"""


class ParseError(RuntimeError):
    pass


class TaskParser:
    def __init__(self, client: OllamaClient) -> None:
        self.client = client

    def parse(self, text: str) -> ParsedIntent:
        text = text.strip()
        if not text:
            raise ParseError("empty command")
        try:
            raw = self.client.chat_json(SYSTEM_PROMPT, text, PARSED_INTENT_SCHEMA)
        except OllamaError as e:
            raise ParseError(str(e)) from e
        try:
            return ParsedIntent.model_validate(raw)
        except ValidationError as e:
            raise ParseError(f"model output does not match the expected fields: {raw!r} ({e.error_count()} errors)") from e
