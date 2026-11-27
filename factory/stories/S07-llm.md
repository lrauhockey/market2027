# S07 Model configuration and LLM calls

Depends on: S01. Read first: `docs/PLAN.md`, and `/Volumes/Crucial X9/myfolder/lrau/dev_god/src` `llm/provider.py`, `llm/usage.py`.

## Story
As the owner I want to change models in configuration so that a retired model never needs a code change.

## Requirements
1. `config/models.toml` maps slots (claude, openai, nemotron, picker) to provider, model id, optional prices per token and optional same-provider backup. Providers: Anthropic, OpenAI, OpenRouter. Keys use the names already in the owner's `.env`: `CLAUDE_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`.
2. Use current model ids; check each provider's documentation when writing the config.
3. One `llm/` interface returning validated structured JSON, with timeout, one retry and typed errors.
4. A contest slot never falls back to another company's model. If it fails, that run is skipped and recorded.
5. Log slot, model, input and output tokens, latency, cost and outcome for every call. Store the raw prompt and reply with the run.
6. A command pings each configured slot with a real key.

## Acceptance criteria
1. Tests show changing only the TOML changes the provider and model used.
2. Tests cover invalid JSON, timeout, missing key and that no cross-company fallback happens.
3. Usage totals per competitor are queryable.
4. `venv/bin/python -m pytest` passes with no network access or API keys.

## Out of scope
- Strategy prompts.
