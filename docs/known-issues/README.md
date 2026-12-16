# Známe problémy a odložené rozhodnutia

Tento priečinok je centrálny zoznam technických otázok Botko Engine. Každá položka má stav OPEN, IN PROGRESS, BLOCKED alebo RESOLVED. Otvorené položky sa nesmú prezentovať ako vyriešené.

## OPEN – SELL fee reserve je zatiaľ pevne 1 %

- Miesto: botko_engine/orders/service.py, botko_engine/exit_order_coordinator.py.
- Pozorovanie: SELL sizing a kontrola voľného base zostatku používajú pevnú 1 % rezervu. Pri base-currency fee môže byť ochranná; pri quote-currency fee môže zbytočne obmedziť predaj.
- Riziko: reziduálna pozícia alebo dust po ochrannom SELL; odstránenie rezervy bez presnej znalosti poplatku môže viesť k odmietnutiu objednávky alebo nekonzistentnému inventáru.
- Aktuálne opatrenie: 1 % rezerva zostáva zachovaná. Jej výpočet je centralizovaný v `botko_engine/fee_policy.py` a používa ho OrderService aj ExitOrderCoordinator, aby sa sizing a kontrola zostatku nerozišli. Refaktor nemení výšku rezervy ani neoprávňuje sizing podľa odhadovaného fee profilu.
- Nové zistenie z OKX API dokumentácie: `GET /api/v5/account/config` vracia `feeType`; `0` znamená poplatok v mene prijatej z obchodu, `1` v quote mene (pre SPOT). Pri SELL SPOT teda oba režimy štandardne smerujú poplatok do quote meny USDC; pri BUY môže byť pri `feeType=0` poplatok v prijatej base mene. Každý fill však musí byť účtovaný podľa skutočného `feeCcy`, nie podľa predpokladu.
- Implementované read-only metódy `get_account_config()`, `get_spot_trade_fee_rates()` a `get_spot_fee_profile()`; snapshot výslovne nemá oprávnenie meniť sizing (`sizing_authorized=False`). Ešte nie je overené na reálnom OKX DEMO účte.
- Pridaný autentifikovaný GET endpoint `/api/account/fee-profile?instrument=BTC-USDC` na prečítanie profilu z dashboardu. Endpoint nemení nastavenie účtu ani neposiela objednávky. Jeho funkčnosť voči reálnemu EEA DEMO účtu čaká na test v prostredí s platnými DEMO API údajmi.
- Test navyše reprodukuje konkrétny dust scenár: pri inventári 0.020 BTC, lotSz 0.001 a quote-currency SELL fee prvý IOC predá najviac 0.019 BTC a ponechá 0.001 BTC; ďalší krok už po 1 % rezerve nedosiahne minSz. Ide o známy limit súčasnej konzervatívnej politiky, nie o chybu účtovania. Ďalší krok: overiť profil na skutočnom OKX EEA DEMO účte a až potom navrhnúť bezpečný postup na úplné uzatvorenie bez prekročenia inventára.
- Stav: OPEN.

## OPEN – automatický ochranný SELL nie je zapojený do hlavného cyklu

- Miesto: ExitOrderCoordinator, main.py.
- Pozorovanie: koordinátor vie spracovať už uložený exit signál, ale zatiaľ nie je pripojený k automatickému lifecycle.
- Riziko: Stop-Loss/BE/TTP výpočet a skutočné odoslanie objednávky nie sú jeden overený end-to-end tok.
- Ďalší krok: navrhnúť explicitný DEMO-only orchestration krok s persistenciou, candle potvrdením, reconciliation a lockoutom; pred zapojením doplniť integračné testy.
- Stav: OPEN.

## OPEN – Blockpit CSV kompatibilita nie je potvrdená importom

- Miesto: botko_engine/accounting/service.py.
- Pozorovanie: CSV export obsahuje rozšírené OKX auditné polia, ale nebol potvrdený reálnym importom do Blockpit.
- Riziko: správne fill dáta nemusia automaticky znamenať správne mapovanie importu alebo daňovej klasifikácie.
- Ďalší krok: použiť anonymizovaný DEMO export a otestovať import v Blockpit; zachovať raw fill export oddelene od daňového cost-basis výpočtu.
- Stav: OPEN.

## OPEN – Render persistent storage path treba potvrdiť v deploy konfigurácii

- Miesto: BOTKO_TAX_ARCHIVE_DIR, Render disk mount.
- Pozorovanie: archív používa environment variable, inak lokálny default ./data/tax_archives.
- Riziko: bez správneho nastavenia môžu archívy skončiť mimo trvalého disku.
- Ďalší krok: pred akýmkoľvek deploy overiť BOTKO_TAX_ARCHIVE_DIR=/var/data/... a zápis/čítanie po reštarte. Zatiaľ žiadny deploy.
- Stav: OPEN.

## OPEN – Pine Script parity APEX 6.12

- Pozorovanie: plná zhoda so zdrojovým Pine/TradingView nie je dokázaná bez referenčných test vektorov a porovnania signálov.
- Ďalší krok: získať referenčné OHLC/RSI/Fibonacci výsledky a doplniť parity testy.
- Stav: OPEN.

## Bezpečnostné invarianty

- Vývoj na vetve botko/apex-rsi-audit; main nemeníme.
- Vývoj a prvé testovanie výhradne OKX DEMO, EEA SPOT/USDC.
- Automatické aj manuálne objednávky zostávajú vypnuté, kým nebudú výslovne povolené.
- Žiadny Render deploy bez výslovného súhlasu.