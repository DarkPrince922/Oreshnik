import base64
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_ATTACHMENT_BYTES = 5_000_000
MAX_ATTACHMENTS_BYTES = 10_000_000
MAX_ATTACHMENTS = 20
CATEGORIES = ("misc", "pwn", "web", "crypto", "rev", "forensics", "stego", "osint")


class EnigmaAttachment(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    content_b64: str = Field(min_length=1, max_length=14_000_000)

    @field_validator("name")
    @classmethod
    def _safe_name(cls, value: str) -> str:
        name = value.strip()
        if "/" in name or "\\" in name or name in (".", "..") or "\x00" in name:
            raise ValueError("недопустимое имя файла")
        return name

    @field_validator("content_b64")
    @classmethod
    def _b64(cls, value: str) -> str:
        try:
            raw = base64.b64decode(value, validate=True)
        except Exception:
            raise ValueError("файл не в base64") from None
        if len(raw) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"файл больше {MAX_ATTACHMENT_BYTES // 1_000_000} МБ")
        return value


class EnigmaSessionCreate(BaseModel):
    llm_profile_id: int = Field(gt=0)
    llm_model: str | None = Field(default=None, max_length=200)
    runner_id: int | None = Field(default=None, gt=0)  # null = local panel server
    title: str = Field(default="", max_length=200)
    category: Literal["misc", "pwn", "web", "crypto", "rev", "forensics", "stego", "osint"] = "misc"
    challenge_name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=20_000)
    server_info: str | None = Field(default=None, max_length=2_000)
    flag_format: str = Field(default="flag{...}", max_length=100)
    max_turns: int = Field(default=40, ge=1, le=200)
    attachments: list[EnigmaAttachment] = Field(default_factory=list)

    @model_validator(mode="after")
    def _attachments_bounded(self) -> "EnigmaSessionCreate":
        if len(self.attachments) > MAX_ATTACHMENTS:
            raise ValueError(f"Не больше {MAX_ATTACHMENTS} файлов вложения")
        total = 0
        names: set[str] = set()
        for item in self.attachments:
            if item.name in names:
                raise ValueError(f"Файл с именем «{item.name}» уже приложен")
            names.add(item.name)
            total += len(base64.b64decode(item.content_b64))
        if total > MAX_ATTACHMENTS_BYTES:
            raise ValueError(f"Вложения вместе больше {MAX_ATTACHMENTS_BYTES // 1_000_000} МБ")
        return self


class EnigmaFromScan(BaseModel):
    """Create a CTF session from a finished scan: its report and findings become attachments automatically."""

    llm_profile_id: int = Field(gt=0)
    llm_model: str | None = Field(default=None, max_length=200)
    runner_id: int | None = Field(default=None, gt=0)  # null = local panel server
    category: Literal["misc", "pwn", "web", "crypto", "rev", "forensics", "stego", "osint"] = "misc"
    max_turns: int = Field(default=40, ge=1, le=200)
    flag_format: str = Field(default="flag{...}", max_length=100)


class EnigmaSessionOut(BaseModel):
    id: int
    title: str
    category: str
    challenge_name: str
    description: str
    server_info: str | None
    flag_format: str
    attachments: list[str]           # file names only; contents never come back
    runner_id: int | None
    runner_name: str | None
    llm_profile_id: int | None
    llm_profile_name: str | None
    llm_model: str | None
    max_turns: int
    status: str
    flag: str | None
    error: str | None
    cancel_requested: bool
    turns: int
    event_count: int
    created_at: datetime
    updated_at: datetime


class EnigmaEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    kind: str
    payload: dict
    created_at: datetime


class EnigmaHostOut(BaseModel):
    id: int | None                 # None = local panel server
    name: str
    kind: str                      # local | ssh
    available: bool
    detail: str | None = None
