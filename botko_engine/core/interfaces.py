"""Ports/interfaces. Strategy is intentionally only an interface for now."""
from typing import Protocol, Any

class Strategy(Protocol):
    def generate_signal(self, market_snapshot: dict[str, Any]) -> Any:
        """Return a future strategy signal. No trading strategy is connected in this build."""
        ...

class Broker(Protocol):
    async def get_balance(self) -> dict[str, Any]: ...
    async def get_order(self, instrument: str, order_id: str) -> dict[str, Any]: ...

class OrderExecutionPort(Protocol):
    """Strategy-facing abstraction. Concrete guarded DEMO execution lives in orders.service.OrderService."""
    async def place_order(self, *args: Any, **kwargs: Any) -> Any: ...
