"""Model slots from config/models.toml."""
import tomllib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

PROVIDERS = ("anthropic", "openai", "openrouter")
SLOTS = ("claude", "openai", "nemotron", "picker")
TOP_KEYS = {"timeout_seconds", "max_output_tokens", "slots"}
MODEL_KEYS = {"provider", "model", "input_usd_per_mtok", "output_usd_per_mtok"}
MTOK = Decimal(1000000)


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    model: str
    input_usd_per_mtok: Decimal | None
    output_usd_per_mtok: Decimal | None

    def cost(self, input_tokens, output_tokens):
        """Exact USD cost, or None when the model has no prices."""
        if self.input_usd_per_mtok is None:
            return None
        return (input_tokens * self.input_usd_per_mtok + output_tokens * self.output_usd_per_mtok) / MTOK


@dataclass(frozen=True)
class Slot:
    name: str
    primary: ModelSpec
    backup: ModelSpec | None


@dataclass(frozen=True)
class Models:
    timeout_seconds: int
    max_output_tokens: int
    slots: dict  # slot name -> Slot


def load_models(path):
    with open(path, "rb") as f:
        data = tomllib.load(f)
    _check_keys("config/models.toml", data, TOP_KEYS, TOP_KEYS)
    slots_data = data["slots"]
    if not isinstance(slots_data, dict):
        raise ValueError("slots must be a table")  # noqa: TRY004
    unknown = set(slots_data) - set(SLOTS)
    if unknown:
        raise ValueError(f"unknown slot(s): {', '.join(sorted(unknown))}")
    slots = {}
    for name in SLOTS:
        if name not in slots_data:
            raise ValueError(f"slot {name!r} is missing")
        table = slots_data[name]
        where = f"slot {name!r}"
        primary = _model_spec(where, table, MODEL_KEYS | {"backup"})
        backup = None
        if "backup" in table:
            backup = _model_spec(f"{where} backup", table["backup"], MODEL_KEYS)
            _check_same_company(where, primary, backup)
        slots[name] = Slot(name, primary, backup)
    return Models(
        timeout_seconds=_positive_int("timeout_seconds", data["timeout_seconds"]),
        max_output_tokens=_positive_int("max_output_tokens", data["max_output_tokens"]),
        slots=slots,
    )


def _check_keys(where, table, allowed, required):
    if not isinstance(table, dict):
        raise ValueError(f"{where} must be a table")  # noqa: TRY004
    unknown = set(table) - allowed
    if unknown:
        raise ValueError(f"{where} has unknown key(s): {', '.join(sorted(unknown))}")
    missing = required - set(table)
    if missing:
        raise ValueError(f"{where} is missing key(s): {', '.join(sorted(missing))}")


def _model_spec(where, table, allowed):
    _check_keys(where, table, allowed, {"provider", "model"})
    provider = table["provider"]
    if provider not in PROVIDERS:
        raise ValueError(f"{where} has unknown provider {provider!r}")
    model = table["model"]
    if not isinstance(model, str) or not model.strip():
        raise ValueError(f"{where} needs a non-empty model id")
    has_in = "input_usd_per_mtok" in table
    has_out = "output_usd_per_mtok" in table
    if has_in != has_out:
        raise ValueError(f"{where} must give both input_usd_per_mtok and output_usd_per_mtok, or neither")
    prices = [None, None]
    if has_in:
        prices = [_price(where, key, table[key]) for key in ("input_usd_per_mtok", "output_usd_per_mtok")]
    return ModelSpec(provider, model, prices[0], prices[1])


def _price(where, key, value):
    if not isinstance(value, str):
        raise ValueError(f"{where} {key} must be a string, for example \"2.00\"")  # noqa: TRY004
    try:
        price = Decimal(value)
    except InvalidOperation:
        raise ValueError(f"{where} {key} is not a decimal: {value!r}") from None
    if not price.is_finite() or price < 0:
        raise ValueError(f"{where} {key} must be a finite, non-negative decimal: {value!r}")
    return price


def _positive_int(key, value):
    if type(value) is not int or value <= 0:
        raise ValueError(f"{key} must be a positive integer")
    return value


def _check_same_company(where, primary, backup):
    # A backup never crosses to another company's model (PLAN rules 3 and 6).
    if backup.provider != primary.provider:
        raise ValueError(f"{where} backup provider {backup.provider!r} differs from {primary.provider!r}")
    if primary.provider == "openrouter" and _vendor(backup.model) != _vendor(primary.model):
        raise ValueError(f"{where} backup vendor {_vendor(backup.model)!r} differs from {_vendor(primary.model)!r}")


def _vendor(model_id):
    return model_id.split("/", 1)[0]
