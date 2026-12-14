#!/usr/bin/env python3
"""Read-only diagnostic for a locally configured OKX EEA DEMO account.

Never places, amends, or cancels orders and never prints credentials.
"""
from __future__ import annotations

import argparse
import os
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def load_env_file(path: Path) -> None:
    """Load simple KEY=VALUE entries without echoing or logging their values."""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def safe_decimal(value: object) -> str:
    try:
        number = Decimal(str(value))
        return format(number, "f") if number.is_finite() else "neznáme"
    except (InvalidOperation, ValueError, TypeError):
        return "neznáme"


def run(args: argparse.Namespace) -> int:
    load_env_file(PROJECT_ROOT / ".env")
    from botko_engine.config import ConfigurationError, Settings
    from botko_engine.exchanges.okx_client import OKXClient, OKXError

    try:
        settings = Settings.from_env()
        settings.require_credentials()
    except ConfigurationError as exc:
        print(f"CHYBA KONFIGURÁCIE: {exc}")
        print("Skontroluj lokálny .env. API údaje nevkladaj do chatu.")
        return 2

    if settings.mode != "DEMO" or settings.okx_base_url.lower().rstrip("/") != "https://eea.okx.com":
        print("BLOKOVANÉ: diagnostika povoľuje iba OKX EEA DEMO.")
        return 2

    client = OKXClient(settings)
    failures = 0
    print("BOTKO ENGINE – OKX DEMO READ-ONLY DIAGNOSTIKA")
    print("Režim: DEMO | Región: EEA | Typ: SPOT | Quote: USDC")
    print("Obchodné príkazy: uzamknuté v predvolenom nastavení; diagnostika nič neodosiela\n")

    health = client.health_check()
    if health.get("ok"):
        print(f"[OK] Verejné spojenie OKX EEA: {health.get('latency_ms')} ms")
    else:
        failures += 1
        print(f"[CHYBA] Verejné spojenie: {health.get('message', 'neznáma chyba')}")

    try:
        public_pairs = client.get_allowed_usdc_spot_pairs(force_refresh=True)
        print(f"[OK] Verejný zoznam aktívnych EEA SPOT/USDC párov: {len(public_pairs)}")
    except Exception as exc:
        failures += 1
        print(f"[CHYBA] Verejný zoznam párov: {type(exc).__name__}: {exc}")

    try:
        account_pairs = client.get_account_allowed_usdc_spot_pairs(force_refresh=True)
        print(f"[OK] Páry povolené konkrétnym DEMO účtom: {len(account_pairs)}")
        if not account_pairs:
            print("[UPOZORNENIE] Účet nevrátil žiadny jednoznačne povolený SPOT/USDC pár.")
    except Exception as exc:
        failures += 1
        print(f"[CHYBA] Súkromný zoznam oprávnení: {type(exc).__name__}: {exc}")

    try:
        payload = client.get_balance("USDC")
        rows = payload.get("data") or []
        details = rows[0].get("details", []) if rows and isinstance(rows[0], dict) else []
        usdc = next((row for row in details if str(row.get("ccy", "")).upper() == "USDC"), None)
        if usdc is None:
            print("[OK] Endpoint zostatku odpovedal; USDC detail nebol v odpovedi.")
        else:
            print("[OK] USDC zostatok načítaný:")
            print(f"     cashBal={safe_decimal(usdc.get('cashBal'))} | availBal={safe_decimal(usdc.get('availBal'))} | frozenBal={safe_decimal(usdc.get('frozenBal'))}")
    except Exception as exc:
        failures += 1
        print(f"[CHYBA] Načítanie USDC zostatku: {type(exc).__name__}: {exc}")

    if args.instrument or args.ord_id:
        if not (args.instrument and args.ord_id):
            failures += 1
            print("[CHYBA] Na kontrolu objednávky treba zadať oba argumenty --instrument a --ord-id.")
        else:
            instrument = args.instrument.upper()
            try:
                client.require_account_allowed_usdc_spot_pair(instrument)
                order_payload = client.get_order(instrument, args.ord_id)
                order_rows = order_payload.get("data") or []
                if not order_rows:
                    raise OKXError("OKX nevrátil detail objednávky.")
                order = order_rows[0]
                fills = client.get_fills_for_order(instrument, args.ord_id)
                print("[OK] Detail existujúcej objednávky načítaný (iba čítanie).")
                print(f"     Stav={order.get('state', 'neznáme')} | Strana={order.get('side', 'neznáme')} | Vyplnené={safe_decimal(order.get('accFillSz'))}")
                print(f"     Počet fill záznamov={len(fills)}")
            except Exception as exc:
                failures += 1
                print(f"[CHYBA] Kontrola objednávky/fillov: {type(exc).__name__}: {exc}")

    print()
    if failures:
        print(f"VÝSLEDOK: NEÚSPEŠNÉ – {failures} kontrol zlyhalo. Zatiaľ nič neobchoduj.")
        return 1
    print("VÝSLEDOK: ZÁKLADNÉ READ-ONLY KONTROLY PREŠLI.")
    print("Poznámka: nepotvrdzuje to správnosť účtovania ani pripravenosť na LIVE.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Bezpečná read-only kontrola OKX EEA DEMO účtu.")
    parser.add_argument("--instrument", help="Existujúci povolený pár, napr. BTC-USDC.")
    parser.add_argument("--ord-id", help="Existujúce OKX ordId; nevytvorí novú objednávku.")
    return run(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
