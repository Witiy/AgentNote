"""Input types shared by the HTTP routes."""

from typing import Annotated, Literal

import prefs
from pydantic import UUID4, BaseModel, ConfigDict, Field, StringConstraints

Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Message(Strict):
    id: UUID4
    kind: Literal["notify", "ask"]
    source: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    title: Short
    body: Text
    options: list[Short] = Field(default_factory=list, max_length=6)
    ttl_seconds: int = Field(default=3600, ge=60, le=86400, strict=True)
    category: prefs.Category | None = None


class Reply(Strict):
    answer: Text


class Endpoint(Strict):
    endpoint: str = Field(min_length=12, max_length=2048)


class Sub(Endpoint):
    keys: dict[str, str]
    expirationTime: int | None = None
