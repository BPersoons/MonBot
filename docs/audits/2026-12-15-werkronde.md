# Claimblad: werkronde 15-12 (gepland). Renteladder en gestaakte HYPE-basis gestopt, rampobligaties op papier, melding verlopen sleutel

*Datum: 2026-12-15 · Poort: A4 wekelijks + A2 (twee stops zonder geld) + lichte A1 (monitorcode, raakt geen geld) · Mijlpaal: M7*

> Voor de controle-agent (`.claude/agents/auditor.md`). Geplande ronde zonder mens; niets gecommit of gedeployed vóór deze review.

## Wat er verandert
- `agents/swarm_monitor.py` Check 19: eenmaal verlopen 1x per 7 dagen i.p.v. elke 12 uur; tekst zegt wat geraakt is; stempel pas na geslaagde verzending. Toets: `tests/test_api_key_expiry.py`.
- `research/rampobligaties.py` (nieuw, alleen papier).
- `config/experimenten.json`: `rente_ladder` en `basis_hype_gestaakt` → gestopt, `rampobligaties` nieuw (trede 1, wacht_op_regime), stand bij `dip_koper`, `basis_hype`, `gains_gusdc_house`. Geen bestaande drempel gewijzigd.
- `config/agenda.json`: sleutel vernieuwen erbij, 'Aave op Ethereum' eruit, cijfers dip-koper bijgewerkt.
- `docs/besluiten.md` (4 regels), `docs/PLAN_2026-08.md` (stand + bevinding M7).
- Daarna een full deploy (agenda en register zitten in de image). **Geen kapitaalbeweging.**

## Beweringen
| # | Bewering | Bewijs |
|---|---|---|
| 1 | Productie gezond: 2 weken up, 0 herstarts, dashboard 200, 272 MiB, host 1.287 MB beschikbaar | stap-1-commando 08:01 UTC |
| 2 | KPI 15-12 00:02: H1 −$71,35 over 90 dagen (yield_core +21,59, basis +0,11, dip-koper −51,04, kosten 42,01) · H2 +0,09pp (3,46 tegen 3,369) · H3 $0 · H4 2,77 min · H5 0 gaten, 0 onmeetbaar | `data/kpi.json` |
| 3 | Verliesbewaking draait (`laatste_ronde` 07:58 UTC), `onmeetbaar` leeg, niets nieuws gemeld sinds 23-10 | `data/verliesbewaking_state.json` |
| 4 | Q4 tot nu −$76: rente 2.511,76 − 2.493,40 = 18,36 (geen stromen in dit potje aangenomen), basis 0,11, dip-koper −60,04, VM 34,6 (18×0,503 + 14×0,282 + 43×0,503) | `data/sleeve_nav.json` 01-10 en 15-12, HL-fills/funding 0xBd6c, `kosten_per_dag` |
| 5 | Dip-koper: $206,62, 29% onder $292; 6 posities, 6 reduceOnly-beursstops met gelijke grootte; geen stop in de week | HL `clearinghouseState`/`frontendOpenOrders` dex xyz |
| 6 | HYPE-basis nog niet afgebouwd: `basis_hype_afbouwen` staat niet in `auto_params.json`; $115,09, 1,049 spot tegen 1,03 short, 1,16x | `data/basis_hype_state.json` |
| 7 | De agent-wallet 0xe18f… is verlopen: HL `userRole` = `missing`, `extraAgents` van 0x92D4 leeg. Monitor: 180 dagen op 11-12 | HL info-API; logs |
| 8 | Geraakt zijn alleen ConvictionCore (BTC/ETH spot op 0x92D4; nu "0 trades gepland", vrije USDC $0) en de uitgeschakelde handelspijplijn. Dip-koper en HYPE-basis hebben eigen sleutels (`main.py`), kasbeheer tekent met `HL_VAULT_PRIVATE_KEY` (`agents/treasury_agent.py:233`, `utils/treasury_executor.py`) | code, logs 14/15-12 |
| 9 | Renteladder: geen bestemming ≥ 5,60% over 365 dagen; mix 50/25/15/10 = 4,15% | DeFiLlama `chart/<pool>`: AaveArb d9fa8e14, AaveEth aa70268e, FluidArb 4c45cc9e, FluidEth 4438dabc, Maple 43641cf5, sUSDe 66985a81, sUSDS d8c4eff5, USDY ac61ee82 |
| 10 | Spaarrekening: 2,60% (peildatum 07-12) − 0,46 = 2,14% netto; drempel dollarbron 4,30% (forfait) of 2,14/0,64 = 3,34% (werkelijk rendement) | webzoek actuelerentestanden.nl; box 3-cijfers uit PLAN 16-11 |
| 11 | Gestaakte HYPE-basis: tabel per halfjaar in het register; staking 1,9% op kHYPE (DeFiLlama 9f25a954); variant 'halve spread' = `spot_fee` 0,0024; buffer = staking 1,33% | `scripts/basis_sim.py` `simuleer(lev=1.5, lev_min=1.0, lev_max=2.0)`; HL `l2Book` @336 ~08:15 UTC |
| 12 | Rampobligaties: A +2,55/+6,98, B 0,10, C −11,9% na herstel; de ruwe run gaf −1,30/+6,67 en −16,3% (STOPPEN). Herstel is geen versoepeling: Yahoo heeft voor SHRIX 0 uitkeringen vóór 2019; AAII en Yahoo stemmen overeen over 2019-2025 | `python research/rampobligaties.py`; aaii.com/fund/ticker/SHRIX |
| 13 | Nu ~+0,4pp: 4,25 (27-11) − 2,55 (30-10) − 1,28 | Artemis/Plenum (via webzoek), hanetf.com |
| 14 | Motor: 2 ideeën gestopt, 1 nieuw dat trede 0 en 1 in één ronde doorliep; geen signalen | `python -m utils.motor` |

## Risico en terugdraaien
- Monitor: het ergste is een week stilte over een verlopen sleutel die al gemeld is. Terug: `git revert` + deploy. *(Onjuist, zie V1: na een herstart was het blijvende stilte. Gerepareerd.)*
- Deploy: herstart van de container met ongewijzigde geldcode; vorige full deploy 17-11, hot-patch 01-12 (zit in git).

## Wat ik zelf niet heb gecontroleerd
- AAII en Plenum las ik via zoekresultaten, niet op de pagina zelf.
- De maandverdeling van de ontbrekende uitkeringen 2016-2018 is een aanname (raakt criterium C en beta, niet A op jaarbasis; de helftgrens ligt midden in 2021).
- Of C47B bij DeGiro verhandelbaar is.
- Wanneer HL de agent precies verwijderde.

---

## Audit
**r1 (2026-12-15), ingekort: GO-mits.** Beide stops en de papierstatus van rampobligaties mogen door; niet deployen vóór V1.

1. **[blokkerend voor de deploy]** Check 19 crasht na elke herstart: `_load_alert_state` maakt stempels tijdzone-bewust, de check trekt er een naïeve tijd vanaf (`TypeError`). Blijvende stilte over de sleutel plus elke 5 minuten een traceback. Bestond al, verborgen doordat de container sinds 01-12 niet herstartte.
2. **[belangrijk]** Claim 8 te stellig: de funding-oogst van het kasbeheer tekent ook met de agent-sleutel (`agents/treasury_agent.py:1912, 1991`). Er staat nu geen oogst open.
3. **[belangrijk]** Box 3: 3,34% vergelijkt een spaarrekening onder forfait met een dollarbron onder werkelijk rendement. Onder werkelijk rendement telt bruto tegen bruto.
4. **[belangrijk]** Rampobligaties: het herstel is eerlijk (ook met 2014-2015 teruggeteld gehaald), maar criterium A hangt aan het startjaar (2017 +1,69, 2019 +1,38); 2016-2022 +1,35pp. Dat de criteria vóór de run vastlagen is niet te bewijzen.
5. **[klein]** kHYPE-diepte schommelt ($7,0k/$7,3k, spread 0,75%); HyperEVM-beurzen niet bekeken. Zelfde conclusie.
6. **[klein]** Heropenvoorwaarden van de renteladder hebben geen meter.

Q4 −$76, de APY's, de simulaties en de 757 toetsen nagerekend. Agendavraag 'Aave op Ethereum' mag weg. Gemiste kans: Aave Arbitrum ligt 0,78pp onder T-bill, een plaatsingsvraag voor M7. Buiten scope: `.env.adk` zit in de image (bekend sinds 17-11).

## Reactie bouwer
1. **Verwerkt:** `last_sent` genormaliseerd; toets die opslaat, laadt en opnieuw controleert (eerst rood met dezelfde fout).
2. **Verwerkt** in Telegramtekst, agenda en besluitregel.
3. **Verwerkt** in register en PLAN; 3,34% geschrapt.
4. **Verwerkt:** gevoeligheid nagerekend en vastgelegd; hertoets van A met startjaren 2016-2019 verplicht vóór schaduw.
5. **Verwerkt** in het register.
6. **Verwerkt:** handmatig nalopen, eerstvolgend 2027-01-12.
- Plaatsingsvraag staat in PLAN voor M7.

**r2 (2026-12-15): GO** voor commit en full deploy. V1-V4 gesloten; geen andere check met dezelfde tijdzonefout. Twee kleine punten verwerkt: slaagregel voor de hertoets (startjaren 2016 t/m 2019, alle vier), kHYPE-diepte gelijkgetrokken.

## Uitvoering (15-12)
- `python scripts/predeploy.py`: GROEN, 759 toetsen. Commit `dbd8087`, CI groen.
- **Full deploy** 08:47 UTC via `deploy.ps1`, live verificatie 10/10. Daarna: dashboard 200, 0 herstarts, NAV $5.094,00 (vóór: $5.091,43), zes dip-posities met zes gelijke reduceOnly-stops, agenda en register bijgewerkt in de container.
- Check 19 draaide in de eerste monitorronde (08:48 UTC) met de oude stempels zonder fout.
- Geen kapitaalbeweging. HYPE-basis afbouwen blijft bij Bart (schakelaar).
- Overzichtspagina gebouwd, niet gepubliceerd (geen artifact-tool in de geplande ronde).
- Open: `.env.adk` in de image (eigen A1); twintig scorekaarten zijn 126 dagen oud (`research/track.py due`), verversen vóór de poort van 10-02-2027.
