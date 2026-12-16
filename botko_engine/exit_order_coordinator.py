"""Single-step coordinator for already-triggered protective exits.

This module deliberately does not run in a background loop. A caller must
explicitly invoke one step with a fresh DEMO execution price. Each invocation
can submit at most one IOC SELL; the durable order-intent lock and fill ledger
remain the source of truth for retries and partial-fill recovery.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN


def _positive_decimal(value, name: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(f"Invalid {name}")
    return number


def _floor_step(value: Decimal, step: Decimal) -> Decimal:
    if not step.is_finite() or step <= 0:
        raise ValueError("Invalid OKX lotSz")
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


@dataclass(frozen=True)
class ExitOrderResult:
    instrument: str
    status: str
    reason: str
    requested_size: Decimal = Decimal("0")
    remaining_position: Decimal = Decimal("0")
    order_result: dict | None = None


class ExitOrderCoordinator:
    """Submit one fee-reserved IOC SELL for a persisted protective exit."""

    def __init__(self, *, protection_service, order_service):
        self.protection = protection_service
        self.orders = order_service

    def execute_pending_exit(self, *, instrument: str, price) -> ExitOrderResult:
        pair = str(instrument or "").strip().upper()
        if pair.count("-") != 1 or not pair.endswith("-USDC"):
            raise ValueError("Exit coordinator accepts only USDC-quoted SPOT instruments")
        execution_price = _positive_decimal(price, "execution price")

        protection = self.protection.reconcile(pair)
        position = protection.position
        if position is None:
            return ExitOrderResult(pair, "BLOCKED", "Position reconciliation returned no inventory snapshot")
        if not position.is_open or position.quantity <= 0:
            return ExitOrderResult(pair, "FLAT", "No confirmed Botko inventory remains")

        if protection.status != "EXIT_SIGNAL_PENDING":
            return ExitOrderResult(
                pair, "NOT_READY",
                "A persisted protective exit signal is required before submitting a SELL",
                remaining_position=position.quantity,
            )

        unresolved = self.orders.store.list_unresolved_order_intents()
        if unresolved:
            return ExitOrderResult(
                pair, "WAIT_RECONCILIATION",
                "An earlier order intent is unresolved; reconcile it before any further SELL",
                remaining_position=position.quantity,
            )

        rules = self.orders.okx.get_instrument_rules(pair)
        lot = _positive_decimal(rules.get("lotSz"), "lotSz")
        minimum = _positive_decimal(rules.get("minSz"), "minSz")
        try:
            min_notional = Decimal(str(rules.get("minNotional") or "0"))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError("Invalid minNotional") from exc
        if not min_notional.is_finite() or min_notional < 0:
            raise ValueError("Invalid minNotional")

        # Keep the same conservative 1% base-fee reserve enforced by OrderService.
        fee_reserved_size = _floor_step(position.quantity / Decimal("1.01"), lot)
        # One invocation submits at most one IOC and respects the per-order cap.
        cap_size = _floor_step(self.orders.max_quote_per_order / execution_price, lot)
        requested_size = min(fee_reserved_size, cap_size)
        if requested_size < minimum:
            return ExitOrderResult(
                pair, "DUST_REMAINS",
                "Remaining inventory is below OKX minSz after reserving base-currency fees",
                remaining_position=position.quantity,
            )
        quote_value = requested_size * execution_price
        if min_notional > 0 and quote_value < min_notional:
            return ExitOrderResult(
                pair, "DUST_REMAINS",
                "Remaining inventory is below OKX minNotional at the supplied execution price",
                remaining_position=position.quantity,
            )

        # OrderService independently revalidates the fill-ledger inventory,
        # exchange free balance, lot size, quote cap, and durable intent.
        submitted = self.orders.submit_limit_ioc(
            instrument=pair, side="sell",
            size=format(requested_size, "f"), price=format(execution_price, "f"),
        )
        refreshed = self.protection.positions.get_position(pair)
        remaining = refreshed.quantity if refreshed.is_open else Decimal("0")
        intent_status = str(submitted.get("intent_status") or "")
        if intent_status != "RECONCILED":
            return ExitOrderResult(
                pair, "WAIT_RECONCILIATION",
                "SELL was acknowledged but its terminal state/accounting is not fully reconciled",
                requested_size, remaining, submitted,
            )
        if remaining <= 0:
            # Reconcile retires the stale protective state only after the fill ledger is flat.
            self.protection.reconcile(pair)
            return ExitOrderResult(
                pair, "EXIT_COMPLETE", "Confirmed fills flattened the Botko position",
                requested_size, Decimal("0"), submitted,
            )
        if remaining < position.quantity:
            status = "EXIT_PARTIAL"
            reason = "One IOC SELL was reconciled; remaining inventory stays protected and requires a later step"
        else:
            status = "EXIT_REMAINS"
            reason = "IOC SELL did not reduce confirmed inventory; no automatic retry was attempted"
        return ExitOrderResult(pair, status, reason, requested_size, remaining, submitted)
