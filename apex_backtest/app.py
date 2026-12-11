from __future__ import annotations

import csv
import io
import json
import os
import hmac
import threading
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from backtest import execute_backtest, DEFAULT_SYMBOLS

app = FastAPI(title="APEX-BACKTEST", version="1.0.0")
_lock = threading.Lock()
_last_result: dict | None = None

def _require_token(token: str | None):
    expected = os.getenv("APEX_BACKTEST_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="V Renderi najskôr nastav APEX_BACKTEST_TOKEN.")
    if not token or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Nesprávny prístupový token.")

PAGE = r"""<!doctype html>
<html lang="sk">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>APEX BACKTEST</title>
<style>
:root{color-scheme:dark;--bg:#101010;--panel:#1a1a1a;--line:#333;--orange:#ff8a00;--white:#f5f5f5;--muted:#aaa;--green:#32c875;--red:#ff5d5d}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--white);font:15px Arial,sans-serif}
main{max-width:1180px;margin:0 auto;padding:28px 18px 60px}.top{border-bottom:2px solid var(--orange);padding-bottom:18px;margin-bottom:22px}
h1{font-size:30px;margin:0 0 7px;letter-spacing:1px}h1 span{color:var(--orange)}h2{font-size:18px;margin:0 0 14px;color:var(--orange)}p{color:var(--muted);line-height:1.5}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px;margin:16px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:13px}
label{display:block;color:var(--muted);font-size:12px;margin-bottom:7px}
input,textarea{width:100%;background:#101010;color:white;border:1px solid #444;border-radius:7px;padding:11px;font-size:14px}
textarea{min-height:75px;resize:vertical}.btn{background:var(--orange);color:#111;font-weight:bold;border:0;border-radius:8px;padding:13px 20px;cursor:pointer;margin-top:14px}
.btn:disabled{opacity:.5;cursor:wait}.muted{color:var(--muted);font-size:12px}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px}
.kpi{background:#111;border:1px solid var(--line);padding:13px;border-radius:9px}.kpi b{display:block;font-size:22px;margin-top:7px}.kpi small{color:var(--muted)}
table{width:100%;border-collapse:collapse;font-size:13px;min-width:780px}th,td{text-align:left;padding:9px;border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--orange)}
.scroll{overflow:auto}.green{color:var(--green)}.red{color:var(--red)}.status{margin-top:12px;color:var(--muted);white-space:pre-wrap}
a{color:var(--orange)}.warning{border-left:3px solid var(--orange);padding:9px 12px;background:#21190f;color:#ddd;font-size:13px}
</style></head>
<body><main>
<div class="top"><h1>APEX <span>BACKTEST</span></h1><p>Historický simulátor stratégie RSI + HMA. Samostatná služba, iba verejné trhové dáta OKX. Žiadne obchodné príkazy.</p></div>
<div class="panel">
<h2>Nastavenie testu</h2>
<div class="grid">
<div><label>OBDOBIE (dni, 7–365)</label><input id="days" type="number" min="7" max="365" value="90"></div>
<div><label>POČIATOČNÝ KAPITÁL (USDC)</label><input id="capital" type="number" min="50" max="1000000" value="1000"></div>
<div><label>POPLATOK na jednu stranu (%)</label><input id="fee" type="number" min="0" max="1" step="0.01" value="0.10"></div>
<div><label>SKLZ na jednu stranu (%)</label><input id="slip" type="number" min="0" max="1" step="0.01" value="0.05"></div>
</div>
<div style="margin-top:14px"><label>SYMBOLY (oddelené čiarkou; predvolené symboly APEX)</label><textarea id="symbols"></textarea></div>
<button class="btn" id="run" onclick="runTest()">SPUSTIŤ BACKTEST</button>
<div class="status" id="status">Pripravené. Test môže chvíľu trvať podľa počtu tokenov a obdobia.</div>
</div>
<div id="results" style="display:none">
<div class="panel"><h2>POROVNANIE STRATÉGIÍ</h2><div class="grid" id="summary"></div></div>
<div class="panel"><h2>DETAIL OBCHODOV — BE VYPNUTÉ</h2><div class="scroll"><table id="baseTrades"></table></div></div>
<div class="panel"><h2>DETAIL OBCHODOV — BE +0,60 % / STOP +0,45 %</h2><div class="scroll"><table id="beTrades"></table></div></div>
<div class="panel"><button class="btn" onclick="downloadCsv()">STIAHNUŤ CSV OBCHODOV</button></div>
</div>
<div class="panel"><h2>ČO TEST SIMULUJE</h2>
<p>RSI(14), BUY 30/40/50, SELL 60, HMA(65) filter, SL 1,20 %, TTP aktivácia +1,00 % a trailing 0,35 %, max. 4 pozície, cooldown 15 minút, poplatky a sklz.</p>
<div class="warning">Upozornenie: prvý test používa aktuálny/počiatočný zoznam tokenov APEX, nie historicky rekonštruované Top 20. Výsledok preto môže obsahovať skreslenie výberom tokenov. OHLC sviečky neodhaľujú presné poradie pohybu ceny vnútri sviečky.</div>
</div>
</main>
<script>
const defaults = ["SOL-USDC","SUI-USDC","DOGE-USDC","ADA-USDC","AVAX-USDC","LINK-USDC","TON-USDC","NEAR-USDC","APT-USDC","TRX-USDC","LTC-USDC","AAVE-USDC","UNI-USDC","POL-USDC","TIA-USDC","PUMP-USDC"];
document.getElementById("symbols").value=defaults.join(", ");
function fmt(v){return v===null||v===undefined?"—":Number(v).toFixed(2)}
function renderTrades(id, trades){
 const el=document.getElementById(id);
 const cols=[["symbol","Token"],["entry_time","Vstup"],["exit_time","Výstup"],["buy_zone","BUY"],["entry_price","Cena nákupu"],["exit_price","Cena predaja"],["exit_reason","Dôvod"],["net_pnl","Čistý P/L"],["net_pct","P/L %"]];
 el.innerHTML="<thead><tr>"+cols.map(c=>"<th>"+c[1]+"</th>").join("")+"</tr></thead><tbody>"+trades.map(t=>"<tr>"+cols.map(c=>{let v=t[c[0]];if(c[0]==="net_pnl"||c[0]==="net_pct")return '<td class="'+(Number(v)>=0?"green":"red")+'">'+fmt(v)+(c[0]==="net_pct"?" %":"")+"</td>";return "<td>"+String(v??"—")+"</td>"}).join("")+"</tr>").join("")+"</tbody>";
}
async function downloadCsv(){
 const token=sessionStorage.getItem("apex_backtest_token")||"";
 try{
  const r=await fetch("/api/export/trades.csv",{headers:{"X-APEX-BACKTEST-TOKEN":token}});
  if(!r.ok){const d=await r.json();throw new Error(d.detail||"Export zlyhal");}
  const blob=await r.blob(),url=URL.createObjectURL(blob),a=document.createElement("a");
  a.href=url;a.download="apex_backtest_trades.csv";a.click();URL.revokeObjectURL(url);
 }catch(e){document.getElementById("status").textContent="CHYBA EXPORTU: "+e.message;}
}
function summaryCard(label,v){return '<div class="kpi"><small>'+label+'</small><b>'+v+'</b></div>'}
async function runTest(){
 let token=sessionStorage.getItem("apex_backtest_token")||"";
 if(!token){token=prompt("Zadaj prístupový token APEX-BACKTEST z Render:")||"";if(!token)return;sessionStorage.setItem("apex_backtest_token",token);}
 const btn=document.getElementById("run"), status=document.getElementById("status");
 btn.disabled=true;status.textContent="Načítavam historické sviečky z OKX a počítam oba varianty…";
 document.getElementById("results").style.display="none";
 const payload={days:Number(document.getElementById("days").value),initial_capital:Number(document.getElementById("capital").value),fee_pct:Number(document.getElementById("fee").value),slippage_pct:Number(document.getElementById("slip").value),symbols:document.getElementById("symbols").value.split(",").map(x=>x.trim()).filter(Boolean)};
 try{
  const res=await fetch("/api/backtest",{method:"POST",headers:{"Content-Type":"application/json","X-APEX-BACKTEST-TOKEN":token},body:JSON.stringify(payload)});
  const d=await res.json();if(!res.ok)throw new Error(d.detail||"Backtest zlyhal");
  const a=d.baseline,b=d.break_even;
  document.getElementById("summary").innerHTML=
   summaryCard("OBDOBIE",d.days_requested+" dní")+
   summaryCard("NAČÍTANÉ TOKENY",d.symbols_loaded.length+"/"+d.symbols_requested.length)+
   summaryCard("BE OFF · ČISTÝ P/L",fmt(a.net_pnl)+" USDC")+
   summaryCard("BE OFF · ÚSPEŠNOSŤ",fmt(a.win_rate_pct)+" %")+
   summaryCard("BE OFF · OBCHODY / DEŇ",fmt(a.average_trades_per_day))+
   summaryCard("BE +0,60/0,45 · ČISTÝ P/L",fmt(b.net_pnl)+" USDC")+
   summaryCard("BE VARIANT · ÚSPEŠNOSŤ",fmt(b.win_rate_pct)+" %")+
   summaryCard("BE VARIANT · OBCHODY / DEŇ",fmt(b.average_trades_per_day))+
   summaryCard("POPLATKY · BE OFF",fmt(a.fees)+" USDC")+
   summaryCard("NEJEDNOZNAČNÉ SVIEČKY",a.ambiguous_bars+" / "+b.ambiguous_bars);
  renderTrades("baseTrades",a.trades_detail);renderTrades("beTrades",b.trades_detail);
  document.getElementById("results").style.display="block";
  status.textContent="Hotovo. Dáta: "+d.data_start+" až "+d.data_end+".\n"+(d.symbol_errors.length?"Tokeny s chybou:\n"+d.symbol_errors.join("\n"):"Všetky požadované tokeny sa načítali.")+"\nPozri aj upozornenia a predpoklady v detaile výsledku.";
 }catch(e){status.textContent="CHYBA: "+e.message;}
 finally{btn.disabled=false;}
}
</script></body></html>"""

class BacktestRequest(BaseModel):
    days: int = Field(default=90, ge=7, le=365)
    initial_capital: float = Field(default=1000.0, ge=50, le=1_000_000)
    fee_pct: float = Field(default=0.10, ge=0, le=1)
    slippage_pct: float = Field(default=0.05, ge=0, le=1)
    symbols: list[str] = Field(default_factory=lambda: DEFAULT_SYMBOLS.copy(), max_length=30)

@app.get("/", response_class=HTMLResponse)
def dashboard():
    return HTMLResponse(PAGE)

@app.get("/health")
def health():
    return {"status": "ok", "service": "APEX-BACKTEST", "mode": "public-market-data-only"}

@app.post("/api/backtest")
def start_backtest(request: BacktestRequest, x_apex_backtest_token: str | None = Header(default=None)):
    _require_token(x_apex_backtest_token)
    global _last_result
    if not _lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Backtest už prebieha. Počkaj na dokončenie.")
    try:
        _last_result = execute_backtest(
            days=request.days,
            symbols=request.symbols,
            initial_capital=request.initial_capital,
            fee_pct=request.fee_pct,
            slippage_pct=request.slippage_pct,
        )
        return JSONResponse(_last_result)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    finally:
        _lock.release()

@app.get("/api/export/trades.csv")
def export_trades(x_apex_backtest_token: str | None = Header(default=None)):
    _require_token(x_apex_backtest_token)
    if not _last_result:
        raise HTTPException(status_code=404, detail="Najskôr spusti backtest.")
    output = io.StringIO()
    fields = ["variant", "symbol", "entry_time", "exit_time", "entry_price", "exit_price",
              "buy_zone", "exit_reason", "gross_pnl", "fees", "net_pnl", "net_pct",
              "be_activated", "ttp_activated", "ambiguous_bar"]
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    for variant_key, variant_name in [("baseline", "BE OFF"), ("break_even", "BE +0.60 / +0.45")]:
        for trade in _last_result[variant_key]["trades_detail"]:
            row = {"variant": variant_name, **trade}
            writer.writerow({k: row.get(k, "") for k in fields})
    output.seek(0)
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=apex_backtest_trades.csv"})
