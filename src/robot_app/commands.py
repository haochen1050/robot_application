"""Typed command interface.

``ParsedIntent`` is what the language model is asked to produce: loose and untrusted.
``Command`` is what the pipeline accepts: one of the typed commands below, produced only by
``validation.validate``. A command can also be given directly as JSON, without the language model.
"""

from __future__ import annotations

from enum import Enum
from typing import Annotated, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class Intent(str, Enum):
    NAVIGATE = "navigate"
    PICK_UP_ALL = "pick_up_all"


class NavigateCommand(BaseModel):
    """Go to a table and stop there. No adjustment, no manipulation, no return."""

    model_config = ConfigDict(extra="forbid")
    intent: Literal["navigate"] = "navigate"
    table_id: str


class PickUpAllCommand(BaseModel):
    """Go to a table, pick up every object of one kind, and come back to where the task started."""

    model_config = ConfigDict(extra="forbid")
    intent: Literal["pick_up_all"] = "pick_up_all"
    table_id: str
    object: str


Command = Annotated[Union[NavigateCommand, PickUpAllCommand], Field(discriminator="intent")]
COMMAND_ADAPTER: TypeAdapter[Command] = TypeAdapter(Command)


class ParsedIntent(BaseModel):
    """The language model's reading of the operator's text. Checked by validation before use."""

    model_config = ConfigDict(extra="ignore")
    intent: Literal["navigate", "pick_up", "unsupported"]
    table: Optional[str] = None
    object: Optional[str] = None
    quantity: Optional[Literal["all", "one", "some", "unspecified"]] = None
    reason: str = ""


# JSON schema handed to Ollama as the required output format.
PARSED_INTENT_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": ["navigate", "pick_up", "unsupported"]},
        "table": {"type": ["string", "null"]},
        "object": {"type": ["string", "null"]},
        "quantity": {"type": ["string", "null"], "enum": ["all", "one", "some", "unspecified", None]},
        "reason": {"type": "string"},
    },
    "required": ["intent", "table", "object", "quantity", "reason"],
}
