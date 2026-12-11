from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

from app.models.llm_profile import Provider
from app.services.llm import clean_model_list, strix_model_id


def _clean_base_url(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if not value.startswith(("http://", "https://")) or len(value) > 500:
        raise ValueError("base_url must be an http(s) URL")
    return value.rstrip("/")


class LLMProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    provider: Provider
    model: str = Field(min_length=1, max_length=200)
    base_url: str | None = None
    api_key: str = Field(min_length=1, max_length=500)
    # The list loaded with «Загрузить модели»: saved with the profile so a scan can pick any of them.
    models: list[str] = Field(default_factory=list, max_length=5000)

    _url = field_validator("base_url")(_clean_base_url)

    @field_validator("models")
    @classmethod
    def _models(cls, v: list[str]) -> list[str]:
        return clean_model_list(v)

    @field_validator("name", "model", "api_key")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v


class LLMProfileUpdate(BaseModel):
    """Partial update. `api_key` is only replaced when provided and non-empty;
    `base_url` is cleared when explicitly sent as null/empty."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    provider: Provider | None = None
    model: str | None = Field(default=None, min_length=1, max_length=200)
    base_url: str | None = None
    api_key: str | None = Field(default=None, max_length=500)
    models: list[str] | None = Field(default=None, max_length=5000)  # replaces the saved list when sent

    _url = field_validator("base_url")(_clean_base_url)

    @field_validator("models")
    @classmethod
    def _models(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else clean_model_list(v)

    @field_validator("name", "model")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v


class LLMProfileOut(BaseModel):
    """The API key is never returned — only a short hint such as '…a1b2'."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    provider: Provider
    model: str
    base_url: str | None
    models: list[str] = []
    codex_only: bool = False
    api_key_hint: str
    created_at: datetime
    updated_at: datetime

    @computed_field  # type: ignore[prop-decorator]
    @property
    def strix_model(self) -> str:
        return strix_model_id(self.provider, self.model)


class ProviderPreset(BaseModel):
    provider: Provider
    label: str
    hint: str
    model_placeholder: str
    suggestions: list[str]
    base_url_required: bool


class ModelListRequest(BaseModel):
    """What to fetch the provider's model list with.

    Either `api_key` (typed into the form, not yet saved) or `profile_id` (an existing
    profile owned by the caller, whose stored key is reused) must resolve to a key; the
    router enforces that. `base_url` overrides a profile's stored one so a changed-but-not-
    yet-saved endpoint can be probed before it is submitted.
    """

    provider: Provider
    base_url: str | None = None
    api_key: str | None = Field(default=None, max_length=500)
    profile_id: int | None = None

    _url = field_validator("base_url")(_clean_base_url)

    @field_validator("api_key")
    @classmethod
    def _strip_key(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        return v or None


class ModelListResponse(BaseModel):
    models: list[str]
    # True when the list was also stored on the profile (a saved profile whose stored endpoint and key were used).
    saved: bool = False
