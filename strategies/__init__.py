"""Strategy implementations: competitor id -> strategy class or zero-argument factory."""
from strategies.ai_crypto import AICrypto
from strategies.ai_stocks import AIStocks
from strategies.congress import CongressMirror
from strategies.example_spy import BuyHoldSpy
from strategies.oversold import Oversold
from strategies.trailing_stop import TrailingStop
from strategies.wheel import Wheel

IMPLEMENTATIONS = {
    "example-spy": BuyHoldSpy,
    "ai-claude-crypto": lambda: AICrypto("ai-claude-crypto", "claude"),
    "ai-openai-crypto": lambda: AICrypto("ai-openai-crypto", "openai"),
    "ai-nemotron-crypto": lambda: AICrypto("ai-nemotron-crypto", "nemotron"),
    "ai-claude-stocks": lambda: AIStocks("ai-claude-stocks", "claude"),
    "ai-openai-stocks": lambda: AIStocks("ai-openai-stocks", "openai"),
    "ai-nemotron-stocks": lambda: AIStocks("ai-nemotron-stocks", "nemotron"),
    "trailing-stop": TrailingStop,
    "oversold": Oversold,
    "congress": CongressMirror,
    "wheel": Wheel,
}
