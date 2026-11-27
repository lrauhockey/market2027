"""Strategy implementations: competitor id -> strategy class or zero-argument factory."""
from strategies.ai_crypto import AICrypto
from strategies.example_spy import BuyHoldSpy

IMPLEMENTATIONS = {
    "example-spy": BuyHoldSpy,
    "ai-claude-crypto": lambda: AICrypto("ai-claude-crypto", "claude"),
    "ai-openai-crypto": lambda: AICrypto("ai-openai-crypto", "openai"),
    "ai-nemotron-crypto": lambda: AICrypto("ai-nemotron-crypto", "nemotron"),
}
