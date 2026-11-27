"""Strategy implementations: competitor id -> strategy class or zero-argument factory."""
from strategies.example_spy import BuyHoldSpy

IMPLEMENTATIONS = {
    "example-spy": BuyHoldSpy,
}
