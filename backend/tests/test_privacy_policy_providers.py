"""Every LLM provider that can receive email content is named on /privacy.

The policy is the web app's static page; the providers come from the
configuration Selko actually resolves, not from a list kept beside it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from dotenv import dotenv_values

from selko import config as config_module
from selko.services.llm_provider import PROVIDER_API_KEY_MAP, PROVIDER_COMPANY

REPO = Path(__file__).resolve().parents[2]
POLICY = (REPO / "frontend" / "src" / "routes" / "privacy" / "+page.svelte").read_text(encoding="utf-8")
LLM_KEYS = ("LLM_PROVIDER", "LLM_MODEL", "LLM_THINKING", "LLM_FALLBACK_PROVIDER", "LLM_FALLBACK_MODEL")


def _named_service_providers() -> set[str]:
    """The `<strong>Name:</strong>` entries of the policy's service-provider list."""
    return set(re.findall(r"<strong>([^<:]+):</strong>", POLICY))


def _resolve(monkeypatch, tmp_path, env: dict[str, str]):
    """The route load_config() builds from ``env`` alone (no env file, no vault)."""
    monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("SELKO_DATA_DIR", str(tmp_path))
    for key in LLM_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    config = config_module.load_config()
    return {config.llm_provider, config.llm_fallback_provider} - {None}


# Validates: SEL-740
def test_every_provider_has_a_company_for_the_policy():
    assert set(PROVIDER_COMPANY) == set(PROVIDER_API_KEY_MAP)


# Validates: SEL-740, SEL-742
@pytest.mark.parametrize("source", ["code defaults", ".env.example"])
def test_the_resolved_providers_are_named_on_the_privacy_policy(monkeypatch, tmp_path, source):
    env = {} if source == "code defaults" else {
        k: v for k, v in dotenv_values(REPO / ".env.example").items() if k in LLM_KEYS and v
    }
    providers = _resolve(monkeypatch, tmp_path, env)

    unnamed = {PROVIDER_COMPANY[p] for p in providers} - _named_service_providers()
    assert not unnamed, f"{source}: email content would reach {unnamed}, which /privacy does not name"


# Validates: SEL-742
def test_with_no_llm_settings_selko_runs_production_s_single_model(monkeypatch, tmp_path):
    monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("SELKO_DATA_DIR", str(tmp_path))
    for key in LLM_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "present-but-unwanted")

    config = config_module.load_config()

    assert (config.llm_provider, config.llm_model) == ("anthropic", "claude-haiku-5-5")
    assert (config.llm_fallback_provider, config.llm_fallback_model) == (None, None)
