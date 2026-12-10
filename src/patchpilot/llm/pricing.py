"""Cost estimation from a user-maintained price table.

Prices are never hard-coded. They come from `configs/pricing.toml`, where each
entry records its source and date. If a model is missing, or the response used
a token category the table has no price for, the cost is `None` ("unavailable")
rather than a guess.
"""

from __future__ import annotations

import tomllib
from datetime import date
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from patchpilot.config import ConfigError
from patchpilot.llm.types import Usage

_PER_TOKEN = 1_000_000


class ModelPrice(BaseModel):
    """USD per million tokens. Optional fields are prices the source did not state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_per_mtok: float = Field(ge=0)
    output_per_mtok: float = Field(ge=0)
    cache_write_per_mtok: float | None = Field(default=None, ge=0)
    cache_read_per_mtok: float | None = Field(default=None, ge=0)
    source: str = Field(min_length=1)
    retrieved: date


class PriceTable(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    models: dict[str, ModelPrice] = Field(default_factory=dict)


def load_price_table(path: Path) -> PriceTable:
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
        return PriceTable.model_validate(raw)
    except FileNotFoundError as exc:
        raise ConfigError(f"Price table not found: {path}") from exc
    except (tomllib.TOMLDecodeError, ValidationError) as exc:
        raise ConfigError(f"Invalid price table {path}: {exc}") from exc


def estimate_cost_usd(usage: Usage, model: str, table: PriceTable) -> float | None:
    """Estimated cost of one call, or None if it cannot be computed honestly."""
    price = table.models.get(model)
    if price is None or usage.input_tokens is None or usage.output_tokens is None:
        return None
    cost = usage.input_tokens * price.input_per_mtok + usage.output_tokens * price.output_per_mtok
    for tokens, rate in (
        (usage.cache_creation_input_tokens, price.cache_write_per_mtok),
        (usage.cache_read_input_tokens, price.cache_read_per_mtok),
    ):
        if tokens:
            if rate is None:
                return None
            cost += tokens * rate
    return cost / _PER_TOKEN
