bohatyleonard-glitch
top-gainer-scalper
Repository navigation
Code
Issues
Pull requests
Agents
Actions
Projects
Wiki
Security and quality
6
 (6)
Insights
Settings
Files
Go to file
t
T
botko_engine
accounting
__init__.py
service.py
api
__init__.py
core
exchanges
orders
storage
strategy
__init__.py
apex_612.py
__init__.py
config.py
scripts
tests
test_accounting.py
test_apex_strategy.py
test_dashboard.py
test_foundation.py
test_orders.py
.env.example
.gitignore
README.md
main.py
render.yaml
requirements.txt
top-gainer-scalper/tests
/
test_apex_strategy.py
in
main

Edit

Preview
Indent mode

Spaces
Indent size

4
Line wrap mode

No wrap
Editing test_apex_strategy.py file contents
 
1
2
3
4
5
6
7
8
9
10
11
12
13
14
15
16
17
18
19
20
21
22
23
24
25
26
27
28
29
30
31
32
33
34
35
36
37
38
39
40
41
42
43
44
45
46
47
48
49
50
51
52
53
54
55
56
57
58
59
60
61
62
63
64
65
66
67
68
69
70
71
72
73
74
75
76
"""APEX 6.12 RSI 3-zone strategy port for Botko.

Signal generation only: this module never places, cancels, or amends orders.
The RSI/candle/crossover rules below are ported from the supplied APEX 6.12
source. Execution and accounting remain in Botko's independent modules.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Any
import time


@dataclass
class Apex612Settings:
    rsi_enabled: bool = True
    rsi_len: int = 14
    rsi_buy1_enabled: bool = True
    rsi_buy1_level: float = 35.0
    rsi_buy2_enabled: bool = True
    rsi_buy2_level: float = 40.0
    rsi_buy3_enabled: bool = True
    rsi_buy3_level: float = 52.0
    rsi_sell_level: float = 70.0
    rsi_only_confirmed: bool = True
    rsi_sell_exit_enabled: bool = True
    candle_type: str = "normal"
    rsi_smooth_enabled: bool = True
    rsi_smooth_type: str = "SMA"
    rsi_smooth_len: int = 3
    require_fresh_buy_after_exit: bool = True
    reentry_cooldown_sec: float = 120.0
    rsi_15m_filter_enabled: bool = True

    def validate(self) -> None:
        if not 2 <= int(self.rsi_len) <= 100:
            raise ValueError("RSI length musí byť v rozsahu 2 až 100.")
        if not 1 <= int(self.rsi_smooth_len) <= 30:
            raise ValueError("RSI smoothing length musí byť v rozsahu 1 až 30.")
        if str(self.candle_type).lower() not in {"normal", "heikin_ashi"}:
            raise ValueError("Nepodporovaný typ sviečok.")
        if str(self.rsi_smooth_type).upper() not in {"SMA", "EMA", "RMA"}:
            raise ValueError("Nepodporovaný RSI smoothing.")


def _f(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        return out if out == out and abs(out) != float("inf") else default
    except (TypeError, ValueError):
        return default


def compute_heikin_ashi_closes(candles: list) -> list[float]:
    out: list[float] = []
    prev_open = prev_close = None
    for candle in candles:
        o, h, low, close = (_f(candle[i]) for i in (1, 2, 3, 4))
        ha_close = (o + h + low + close) / 4.0
        ha_open = (o + close) / 2.0 if prev_open is None else (prev_open + prev_close) / 2.0
        out.append(ha_close)
        prev_open, prev_close = ha_open, ha_close
    return out


def compute_tradingview_rsi_series(closes: list[float], length: int) -> list[float | None]:
    n = len(closes)
    values: list[float | None] = [None] * n
    if n <= length or length < 2:
        return values
    gains, losses = [0.0] * n, [0.0] * n
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains[i] = diff
        elif diff < 0:
        return result
Use Control + Shift + m to toggle the tab key moving focus. Alternatively, use esc then tab to move to the next interactive element on the page.
