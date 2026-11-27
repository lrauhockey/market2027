from decimal import Decimal
from pathlib import Path

import pytest
from llm_fakes import models

from llm.models import SLOTS, load_models

ROOT = Path(__file__).resolve().parent.parent
GOOD = {"provider": "anthropic", "model": "claude-test",
        "input_usd_per_mtok": "2.00", "output_usd_per_mtok": "10.00"}


def test_shipped_models_toml_has_the_four_slots():
    loaded = load_models(ROOT / "config" / "models.toml")
    picks = {name: (s.primary.provider, s.primary.model) for name, s in loaded.slots.items()}
    assert picks == {
        "claude": ("anthropic", "claude-sonnet-5-5"),
        "openai": ("openai", "gpt-6.2-sol"),
        "nemotron": ("openrouter", "nvidia/nemotron-3-ultra-550b-a55b"),
        "picker": ("anthropic", "claude-sonnet-5-5"),
    }
    assert all(s.backup is None for s in loaded.slots.values())
    assert loaded.timeout_seconds == 120
    assert loaded.max_output_tokens == 4096
    nemotron = loaded.slots["nemotron"].primary
    assert (nemotron.input_usd_per_mtok, nemotron.output_usd_per_mtok) == (Decimal("0.50"), Decimal("2.20"))


def test_shipped_models_toml_header_names_check_date_and_docs():
    header = (ROOT / "config" / "models.toml").read_text().split("timeout_seconds")[0]
    assert "2026-11-27" in header
    for url in (
        "https://docs.claude.com/en/docs/about-claude/models/overview",
        "https://platform.openai.com/docs/models",
        "https://openrouter.ai/api/v1/models",
    ):
        assert url in header


def test_prices_load_as_decimal(tmp_path):
    loaded = models(tmp_path, {"claude": GOOD})
    spec = loaded.slots["claude"].primary
    assert spec.input_usd_per_mtok == Decimal("2.00")
    assert spec.cost(1234, 567) == Decimal("0.008138")
    assert loaded.slots["openai"].primary.cost(1, 1) is None


def test_same_provider_backup_loads(tmp_path):
    backup = {"provider": "openrouter", "model": "nvidia/other"}
    loaded = models(tmp_path, {"nemotron": {"provider": "openrouter", "model": "nvidia/main", "backup": backup}})
    assert loaded.slots["nemotron"].backup.model == "nvidia/other"


@pytest.mark.parametrize("slot", SLOTS)
def test_missing_slot(tmp_path, slot):
    with pytest.raises(ValueError, match="missing"):
        models(tmp_path, {slot: None})


def test_unknown_slot(tmp_path):
    with pytest.raises(ValueError, match="unknown slot"):
        models(tmp_path, {"cluade": GOOD})


def test_unknown_top_level_key(tmp_path):
    path = tmp_path / "models.toml"
    from llm_fakes import toml_text

    path.write_text("timeout = 5\n" + toml_text())
    with pytest.raises(ValueError, match="unknown key"):
        load_models(path)


BAD_TABLES = {
    "unknown key": ({"provider": "anthropic", "model": "m", "modle": "x"}, "unknown key"),
    "misspelt price key": ({"provider": "anthropic", "model": "m", "input_usd_per_mtok": "1",
                            "output_usd_per_tok": "1"}, "unknown key"),
    "unknown provider": ({"provider": "google", "model": "m"}, "unknown provider"),
    "missing provider": ({"model": "m"}, "missing key"),
    "missing model": ({"provider": "anthropic"}, "missing key"),
    "empty model": ({"provider": "anthropic", "model": ""}, "non-empty model"),
    "blank model": ({"provider": "anthropic", "model": "  "}, "non-empty model"),
    "float price": ({**GOOD, "input_usd_per_mtok": 2.0}, "must be a string"),
    "int price": ({**GOOD, "output_usd_per_mtok": 10}, "must be a string"),
    "negative price": ({**GOOD, "input_usd_per_mtok": "-1"}, "non-negative"),
    "NaN price": ({**GOOD, "output_usd_per_mtok": "NaN"}, "finite"),
    "Infinity price": ({**GOOD, "input_usd_per_mtok": "Infinity"}, "finite"),
    "word price": ({**GOOD, "input_usd_per_mtok": "two"}, "not a decimal"),
    "only input price": ({"provider": "anthropic", "model": "m", "input_usd_per_mtok": "1"}, "both"),
    "only output price": ({"provider": "anthropic", "model": "m", "output_usd_per_mtok": "1"}, "both"),
}


@pytest.mark.parametrize("case", BAD_TABLES)
def test_bad_primary_table(tmp_path, case):
    table, message = BAD_TABLES[case]
    with pytest.raises(ValueError, match=message):
        models(tmp_path, {"claude": table})


@pytest.mark.parametrize("case", BAD_TABLES)
def test_bad_backup_table(tmp_path, case):
    table, message = BAD_TABLES[case]
    slot = {"provider": "anthropic", "model": "claude-main", "backup": table}
    with pytest.raises(ValueError, match=message):
        models(tmp_path, {"claude": slot})


def test_backup_cannot_have_its_own_backup(tmp_path):
    slot = {"provider": "anthropic", "model": "a", "backup": {"provider": "anthropic", "model": "b"}}
    path = tmp_path / "models.toml"
    from llm_fakes import toml_text

    path.write_text(toml_text({"claude": slot}) + '[slots.claude.backup.backup]\nprovider = "anthropic"\nmodel = "c"\n')
    with pytest.raises(ValueError, match="unknown key"):
        load_models(path)


def test_backup_with_another_provider_is_refused(tmp_path):
    slot = {"provider": "anthropic", "model": "claude-main", "backup": {"provider": "openai", "model": "gpt"}}
    with pytest.raises(ValueError, match="provider"):
        models(tmp_path, {"claude": slot})


def test_openrouter_backup_with_another_vendor_is_refused(tmp_path):
    slot = {"provider": "openrouter", "model": "nvidia/nemotron-main",
            "backup": {"provider": "openrouter", "model": "openai/gpt-oss"}}
    with pytest.raises(ValueError, match="vendor"):
        models(tmp_path, {"nemotron": slot})


@pytest.mark.parametrize("key", ["timeout_seconds", "max_output_tokens"])
@pytest.mark.parametrize("value", [0, -5, 1.5, "120", True])
def test_limits_must_be_positive_integers(tmp_path, key, value):
    with pytest.raises(ValueError, match="positive integer"):
        models(tmp_path, **{key: value})
