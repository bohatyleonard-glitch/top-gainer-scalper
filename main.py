#!/usr/bin/env python3
"""Botko Engine local web dashboard. DEMO-only, read-only."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import secrets

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

ROOT = Path(__file__).resolve().parent


def load_env_file(path: Path) -> None:
    """Load KEY=VALUE from .env without printing values."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_env_file(ROOT / ".env")

from botko_engine.config import ConfigurationError, Settings
from botko_engine.exchanges.okx_client import OKXClient

app = FastAPI(title="Botko Engine", docs_url=None, redoc_url=None)
_security = HTTPBasic()


def require_dashboard_auth(credentials: HTTPBasicCredentials = Depends(_security)) -> str:
    """Protect the dashboard and all data endpoints, including GET requests."""
    expected_user = os.getenv("BOTKO_DASHBOARD_USER", "").strip()
    expected_password = os.getenv("BOTKO_DASHBOARD_PASSWORD", "")
    if not expected_user or len(expected_password) < 16:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Dashboard authentication is not configured. Set BOTKO_DASHBOARD_USER and a password of at least 16 characters.",
        )
    user_ok = secrets.compare_digest(credentials.username, expected_user)
    password_ok = secrets.compare_digest(credentials.password, expected_password)
    if not (user_ok and password_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid dashboard credentials.",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


_client: OKXClient | None = None
_client_error: str | None = None

try:
    _settings = Settings.from_env()
    if _settings.mode != "DEMO":
        raise ConfigurationError("Povolený je iba DEMO režim.")
    _client = OKXClient(_settings)
except Exception as exc:
    _client_error = str(exc)


def snapshot() -> dict[str, Any]:
    result: dict[str, Any] = {
        "engine": "BOTKO ENGINE",
        "mode": "DEMO",
        "region": "EEA",
        "trading_enabled": False,
        "strategy": "NEPRIPOJENÁ",
        "account_connected": False,
        "api_reachable": False,
        "latency_ms": None,
        "usdc": None,
        "available_usdc": None,
        "pairs_count": None,
        "pairs": [],
        "message": "OKX DEMO API údaje zatiaľ nie sú nakonfigurované.",
    }
    if _client is None:
        result["message"] = _client_error or result["message"]
        return result

    health = _client.health_check()
    result["api_reachable"] = bool(health.get("ok"))
    result["latency_ms"] = health.get("latency_ms")
    result["message"] = (
        "OKX EEA API je dostupné." if health.get("ok")
        else "OKX EEA API momentálne nie je dostupné. Skontroluj pripojenie."
    )
    if not health.get("ok"):
        return result

    try:
        _client.settings.require_credentials()
        pairs = _client.get_account_allowed_usdc_spot_pairs()
        result["pairs"] = sorted(pairs)[:100]
        result["pairs_count"] = len(pairs)
        balance_payload = _client.get_balance("USDC")
        rows = balance_payload.get("data") or []
        details = rows[0].get("details", []) if rows and isinstance(rows[0], dict) else []
        usdc = next((r for r in details if str(r.get("ccy", "")).upper() == "USDC"), None)
        if usdc is not None:
            result["usdc"] = usdc.get("cashBal")
            result["available_usdc"] = usdc.get("availBal")
        result["account_connected"] = True
        result["message"] = "OKX DEMO účet úspešne načítaný – iba režim čítania."
    except Exception as exc:
        # Do not expose credentials, headers, request signatures or raw response payloads.
        result["message"] = f"Účet sa nepodarilo načítať ({type(exc).__name__}). Skontroluj DEMO API údaje a oprávnenia Read."
    return result


@app.get("/", response_class=HTMLResponse)
def dashboard(_: str = Depends(require_dashboard_auth)) -> str:
    return PAGE


@app.get("/api/status")
def api_status(_: str = Depends(require_dashboard_auth)):
    return JSONResponse(
        snapshot(),
        headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
    )


@app.get("/health")
def health():
    return {"ok": True, "service": "botko-engine", "mode": "DEMO"}


PAGE = r"""<!doctype html>
<html lang="sk">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>BOTKO ENGINE</title>
<style>
:root{color-scheme:dark;--bg:#090d16;--panel:#111827;--panel2:#151f31;--line:#253249;--muted:#91a0b8;--text:#edf3ff;--cyan:#54d6e8;--green:#4bd6a0;--amber:#f3bd62}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 70% -15%,#1b3450 0,transparent 42%),var(--bg);color:var(--text);font:15px/1.5 Inter,Segoe UI,Arial,sans-serif}
.wrap{max-width:1180px;margin:auto;padding:28px 22px 50px}.top{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap;margin-bottom:26px}
.brand{display:flex;align-items:center;gap:13px}.logo{width:45px;height:45px;border:1px solid #2e6071;border-radius:13px;display:grid;place-items:center;color:var(--cyan);font-weight:900;font-size:20px;background:#102633}
h1{font-size:20px;letter-spacing:.13em;margin:0}.sub{color:var(--muted);font-size:12px;letter-spacing:.12em}
.pill{border:1px solid #286a5b;color:#75e4bd;background:#102a27;padding:7px 12px;border-radius:30px;font-size:12px;font-weight:700;letter-spacing:.08em}
.hero{padding:25px;border:1px solid var(--line);border-radius:18px;background:linear-gradient(120deg,#142438,#101827 65%);display:flex;justify-content:space-between;align-items:center;gap:20px;flex-wrap:wrap;margin-bottom:18px}
.eyebrow{color:var(--cyan);font-size:11px;font-weight:800;letter-spacing:.18em}.hero h2{font-size:clamp(23px,4vw,34px);margin:7px 0 4px}.hero p{margin:0;color:var(--muted)}
.hero-status{min-width:170px;text-align:right}.status-dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--amber);margin-right:8px;box-shadow:0 0 12px currentColor}
.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin:14px 0}.card{background:linear-gradient(160deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:15px;padding:18px;min-height:130px}
.k{font-size:11px;letter-spacing:.12em;color:var(--muted);font-weight:700}.v{font-size:25px;font-weight:750;margin:12px 0 4px;overflow-wrap:anywhere}.hint{font-size:12px;color:var(--muted)}
.section{margin-top:20px;background:var(--panel);border:1px solid var(--line);border-radius:15px;padding:20px}.section-head{display:flex;justify-content:space-between;gap:12px;align-items:center;margin-bottom:14px}.section h3{margin:0;font-size:14px;letter-spacing:.1em}
.tag{font-size:11px;color:var(--amber);border:1px solid #68512e;border-radius:20px;padding:4px 9px}
.pairs{display:flex;flex-wrap:wrap;gap:8px}.pair{padding:7px 10px;background:#0d1725;border:1px solid #26364d;border-radius:8px;font-size:12px;color:#c5d5e9}
.notice{color:var(--muted);font-size:13px;margin:0}.notice strong{color:var(--amber)}.bottom{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;color:var(--muted);font-size:11px;margin-top:18px}
button{border:1px solid #2e6575;background:#12313d;color:#b9f4fa;border-radius:9px;padding:9px 13px;font-weight:700;cursor:pointer}button:hover{background:#194455}
@media(max-width:850px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:480px){.wrap{padding:18px 13px}.grid{grid-template-columns:1fr 1fr;gap:9px}.card{padding:13px;min-height:112px}.v{font-size:20px}.hero{padding:18px}.hero-status{text-align:left}}
</style></head>
<body><main class="wrap">
<header class="top"><div class="brand"><div class="logo">B</div><div><h1>BOTKO ENGINE</h1><div class="sub">MODULAR SPOT TRADING SYSTEM</div></div></div><div class="pill">● DEMO ONLY</div></header>
<section class="hero"><div><div class="eyebrow">ENGINE CONTROL CENTER</div><h2>Botko Engine <span style="color:var(--cyan)">v0.9</span></h2><p>Samostatný engine · OKX EEA · SPOT / USDC</p></div><div class="hero-status"><div id="connection"><span class="status-dot"></span>ČAKÁM NA KONTROLU</div><div class="hint" id="latency">OKX API</div></div></section>
<section class="grid">
<div class="card"><div class="k">REŽIM ÚČTU</div><div class="v" style="color:var(--green)">DEMO</div><div class="hint">LIVE je zablokovaný</div></div>
<div class="card"><div class="k">USDC ZOSTATOK</div><div class="v" id="balance">—</div><div class="hint" id="available">Dostupné: —</div></div>
<div class="card"><div class="k">OKX EEA SPOJENIE</div><div class="v" id="api">—</div><div class="hint">Read-only kontrola</div></div>
<div class="card"><div class="k">POVOLENÉ PÁRY</div><div class="v" id="paircount">—</div><div class="hint">SPOT / USDC pre účet</div></div>
</section>
<section class="section"><div class="section-head"><h3>OBCHODNÝ UNIVERZUM</h3><span class="tag">IBA SPOT · USDC</span></div><div class="pairs" id="pairs"><span class="hint">Páry sa načítajú po pripojení účtu.</span></div></section>
<section class="grid">
<div class="card"><div class="k">STRATÉGIA</div><div class="v">OFF</div><div class="hint">Zatiaľ nepripojená – samostatný modul</div></div>
<div class="card"><div class="k">OBJEDNÁVKY</div><div class="v">0</div><div class="hint">Order placement zatiaľ nie je implementovaný</div></div>
<div class="card"><div class="k">ÚČTOVNÍCTVO</div><div class="v">SQLite</div><div class="hint">Fill-y, poplatky, rebate, audit</div></div>
<div class="card"><div class="k">OBCHODOVANIE</div><div class="v" style="color:var(--amber)">ZABLOKOVANÉ</div><div class="hint">Žiadne BUY / SELL príkazy</div></div>
</section>
<section class="section"><div class="section-head"><h3>STAV SYSTÉMU</h3><button onclick="refreshStatus()">OBNOVIŤ ÚDAJE ↻</button></div><p class="notice" id="message">Dashboard je spustený lokálne. Po nastavení DEMO API údajov načíta stav účtu.</p><p class="notice" style="margin-top:12px"><strong>Bezpečnostný režim:</strong> dashboard neposiela obchodné príkazy. API kľúče sa nezobrazujú. Dashboard a API sú chránené prihlasovaním. Na Renderi používaj iba HTTPS.</p></section>
<div class="bottom"><span>BOTKO ENGINE · DEMO READ-ONLY BUILD v0.9</span><span id="updated">Zatiaľ nenačítané</span></div>
</main>
<script>
async function refreshStatus(){
 const msg=document.getElementById('message'); msg.textContent='Načítavam stav OKX DEMO…';
 try{
  const r=await fetch('/api/status',{cache:'no-store'}); const d=await r.json();
  document.getElementById('api').textContent=d.api_reachable?'ONLINE':'OFFLINE';
  document.getElementById('api').style.color=d.api_reachable?'var(--green)':'var(--amber)';
  document.getElementById('balance').textContent=d.usdc===null?'—':Number(d.usdc).toLocaleString('sk-SK',{maximumFractionDigits:4})+' USDC';
  document.getElementById('available').textContent='Dostupné: '+(d.available_usdc===null?'—':Number(d.available_usdc).toLocaleString('sk-SK',{maximumFractionDigits:4})+' USDC');
  document.getElementById('paircount').textContent=d.pairs_count===null?'—':d.pairs_count;
  document.getElementById('connection').innerHTML='<span class="status-dot" style="background:'+(d.account_connected?'var(--green)':d.api_reachable?'var(--amber)':'#e17b7b')+'"></span>'+(d.account_connected?'DEMO ÚČET PRIPOJENÝ':d.api_reachable?'API DOSTUPNÉ':'BEZ SPOJENIA');
  document.getElementById('latency').textContent=d.latency_ms===null?'':('Odozva '+d.latency_ms+' ms');
  const box=document.getElementById('pairs'); box.innerHTML='';
  if(d.pairs&&d.pairs.length){d.pairs.forEach(p=>{const e=document.createElement('span');e.className='pair';e.textContent=p;box.appendChild(e)});}
  else {box.innerHTML='<span class="hint">Zatiaľ žiadne páry – vyžaduje sa platné DEMO pripojenie.</span>'}
  msg.textContent=d.message;
  document.getElementById('updated').textContent='Aktualizované: '+new Date().toLocaleTimeString('sk-SK');
 }catch(e){msg.textContent='Nepodarilo sa načítať stav dashboardu.';}
}
refreshStatus();
</script></body></html>"""
