# Claimblad: werkronde 08-12 (gepland). Evaluatie HYPE-basis, stop basis-scan, twee ideeën gestopt, renteladder stap 2

*Datum: 2026-12-08 · Poort: A4 wekelijks + A2 (poortbesluit `basis_hype`, kill/stop van drie ideeën) · Mijlpaal: M6/M7*

> Voor de controle-agent (`.claude/agents/auditor.md`). Geplande ronde zonder mens; niets gecommit
> of gedeployed vóór deze review. Geen codewijziging.

## Wat er verandert
- `config/experimenten.json`: `basis_hype` (evaluatie + voorstel afbouwen), `basis_scan_hl` → gestopt,
  `mm_aandelentoken_spot` → gestopt, `basis_aandelen_token` → gestopt, `rente_ladder` (stap 2 gedaan).
- `docs/besluiten.md`: vier regels. `config/agenda.json`: één vraag erbij (Aave op Ethereum, nieuwe keten).
- **Geen kapitaalbeweging door mij.** Afbouwen van de HYPE-basis is een schrijfactie op de VM
  (`basis_hype_afbouwen=true` in de gemounte `config/auto_params.json`); in een geplande ronde
  mag ik dat niet zelf, dus het commando gaat naar Bart.

## Beweringen
| # | Bewering | Bewijs |
|---|---|---|
| 1 | Productie gezond: 6 dagen up, RestartCount 0, dashboard 200, 267 MiB, host 1.306 MB beschikbaar | stap-1-commando ~08:00 UTC |
| 2 | KPI 08-12 00:06: H1 −$72,67 over 90 dagen (opbrengst −$31,10, kosten $41,57; yield_core +$21,37, basis −$0,06, dip-koper netto −$52,41) · H2 +0,03pp (3,41% tegen 3,372%) · H3 $0,06 · H4 2,77 min, alles gevonden · H5 0 gaten, 0 onmeetbaar | `data/kpi.json` › `history[-1]` |
| 3 | Verliesbewaking draait (`laatste_ronde` 08:00:27 UTC, ~1 min oud), `onmeetbaar` leeg, experimentverlies $0,01, geen nieuwe `gemeld` (nog die van 12-10 en 23-10) | `data/verliesbewaking_state.json` |
| 4 | **HYPE-basis, de spotfix werkt:** eerste echte spotverkoop 01-12 09:41 (0,16 HYPE @107 tegen 69,82), spotkoop 05-12 13:11 (0,27). Sinds 01-12 geen scheve hedge meer: spot 1,049 tegen short 1,03 | HL `userFillsByTime` 0xa059 sinds 30-11 (11 fills) |
| 5 | **Nieuwe fout (klein):** op 05-12 een heen-en-weer: 13:11 bij 1,00x spot +0,27 en short +0,33, om 13:20 al 2,04x → short −0,20 en spot −0,20. Fees ~$0,03. De bijsturing aan de onderkant schiet door naar boven 2x (kas van perp naar spot verlaagt `perp_av` terwijl de short groeit). Ook 03-12 11:36 `spot-koop te klein ($10.66)`, fout 1 op rij | logs `BasisHype` 7 dagen; state › `historie` |
| 6 | **Evaluatie HYPE-basis (08-10 → 08-12, 61 dagen):** waarde $114,99 op inleg $115,00 → netto **0,0%/jr** op kapitaal. Funding ontvangen $1,159 (= $10,1 per $1.000, gelijk aan de simulatie), fees $0,133 (20 fills). De rest (~$1,0) ging naar uitvoering: de ongedekte ~0,08 HYPE tijdens de spotfout (23-11 → 01-12) en het verschil tussen spot- en perpkoers bij elke bijsturing. Funding laatste 30 dagen $0,458 = 4,9%/jr bruto op kapitaal | state 07:59 UTC, flows ($2 + $113), HL `userFunding`/fills |
| 7 | Vooruitmeting met de live-parameters (lev 1,5, band 1,0-2,0) vanaf 08-10: **5,4%/jr** (funding $10, kosten $1 op $1.000, 1× bijgestuurd); met de vooraf vastgelegde parameters (lev 2, band 1,4-3) vanaf 07-10: 5,9% | `python scripts/basis_sim.py HYPE --vanaf 2026-10-08 --lev 1.5 --lev-min 1.0 --lev-max 2.0` en `--vanaf 2026-10-07` |
| 8 | Lat: register zegt Aave + 2pp = 3,37 + 2 = **5,37%**; meetlat 16-11 zegt T-bill + 2pp = 3,59 + 2 = **5,59%**. Live 0,0% haalt geen van beide; het papier ligt er precies op (5,4%), niet boven. Kill (50% verlies) niet geraakt | #6, #7, `kpi.json` aave_apy_pct, `rente_ladder` (USDY 3,59%) |
| 9 | **Poortbesluit `basis_hype`: niet gehaald → niet opschalen, geen tweede tranche, afbouwen.** HYPE valt terug onder de heractivatie-trigger van `basis_traag` (funding op kapitaal 30 dagen ≥ Fluid + 3pp), die HYPE al meet. Reden om niet tot 08-01 door te lopen: wat het potje nog kan leren gaat over uitvoering op $115, waar het HL-minimum van $10 elke order ~10% van de positie maakt; dat zegt niets over doelschaal, en de bron zelf ligt op de lat | #5–#8; `docs/MOTOR.md` |
| 10 | **`basis_scan_hl` stopt (herzien 08-12):** de afspraak was "zonder reservebewijs stoppen"; geen reservebewijs van Wagyu gevonden. Bevestiging uit HL zelf: XMR1 (@260) sloot 19-11 op $507,0 en 20-11 op $0,702, sinds 24-11 rond $0,001-0,03 (−99,9%). De 36,5%/jr was de prijs van bewaarrisico; zonder geld erin kostte het niets. NEAR viel al af (2,5% < 5,2%) | HL `candleSnapshot` @260 1d; webzoek (forklog, 20-11) |
| 11 | **`mm_aandelentoken_spot` stopt (punt 1 en 2 gemeten):** er zijn nemers (30 dagen mediaan SPYX $23k/dag 124 trades, QQQX $30k/139, MUX $13k/221, SKHYX $6k/159), maar er quote al een partij met ~$2.500 per niveau aan beide kanten, spread SPYX 0,027%, QQQX 0,037%, SKHYX 0,069%, NVDAX 0,060% (MUX 0,199%). Een halve spread van 0,01-0,035% ligt onder de maker-fee op HL-spot (basisniveau ~0,04%, niet opnieuw nagezocht): geen ruimte voor een tweede maker | HL `candleSnapshot` 1d 30 dagen, `l2Book`, `recentTrades` 08:20 UTC |
| 12 | **`basis_aandelen_token` stopt:** op kapitaal zonder onderpandwerking ~2/3 van de funding: vloer 3,65%, gemeten gemiddelden 3,1-6,3% (17-11), rond de lat van 5,59%, niet erboven. Daarbovenop een nieuwe tegenpartij (Backed Assets JE, houder is schuldeiser), één liquide naam (NVDAX), een uitschieter van −7,58% tussen token en perp. Toelating NL: een door de FMA Liechtenstein goedgekeurd basisprospectus (mei 2026) met EER-paspoort bestaat, of NL erin staat is niet bevestigd. Ook als het mag, haalt de premie de lat niet aantoonbaar | register `basis_aandelen_token` 17-11; webzoek 08-12 |
| 13 | **Renteladder stap 2 (gas en brug, Aave Ethereum):** Ethereum-gas 0,18 gwei (basefee laatste ~3,4 u mediaan 0,18, max 0,29), ETH $1.441. Heen en terug ~850k gas = ~$0,22; bij 10× gas ~$2,2. Op $2.500 is dat verwaarloosbaar tegen een voordeel van ~$15/jr. **Maar het voordeel krimpt:** Aave Ethereum min Aave Arbitrum 365d +0,62pp (328/365 dagen erboven), 180d +0,58, 90d +0,31, **30d −1,11pp** (10/30). Ethereum-pool $564 mln (plafond geen probleem). Oordeel: gas is geen blokkade; de winst is ~0,3-0,6pp structureel, onder de 1,5pp van de YIELD_SWITCH. Een nieuwe keten voor kasbeheer is een nieuwe venue → vraag aan Bart, met de aanbeveling "niet nu" | publicnode `eth_gasPrice`/`eth_feeHistory`; DeFiLlama `yields.llama.fi/chart` aa70268e (Eth) en d9fa8e14 (Arb) |
| 14 | Dip-koper: **zevende stop in Q4**: CRCL gesloten 05-12 12:56 met −$9,98, opnieuw geopend 07-12; IBM +$3,94 gesloten 04-12, INTC geopend. Account $212,08 (top $292 → 27% onder de top), 5 posities, 5 beursstops (Stop Market, reduceOnly, sz = szi). Stopvoorstel ligt sinds 18-11 bij Bart; herbeoordeling 22-12 | HL `clearinghouseState`/`frontendOpenOrders`/fills, dex xyz, wallet 0xBd6c |
| 15 | Motor: na deze ronde trede 0 = 1 (gains_gusdc_house), trede 1 = 4 (hlp_vault, basis_traag, rente_ladder, + niets nieuws), trede 2 = 3 schaduwpotjes + thema-radar, trede 3 = dip-koper (+ basis_hype tot de afbouw). Drie ideeën schoven (alle drie naar gestopt), één trede verder (rente_ladder punt 2) | `python -m utils.motor` |

## Raakt deze KPI's / poorten
- A2: poortbesluit `basis_hype` (afbouwen ~$115 terug naar de hoofdwallet/kasbeheer, uitgevoerd door Bart).
- H3: experimentverlies `basis_hype` ~$0,01–$0,2 na afbouwen (fees en spread bij sluiten).
- Geen nieuw geld, geen nieuwe venue, geen drempel verruimd.

## Risico en terugdraaien
- Afbouwen: short sluiten reduceOnly, spot verkopen, blijvend (`afgebouwd` in de state). Fees ~0,045% + 0,07% op ~$62 + ~$61 ≈ $0,07. Terugdraaien: vlag uit de state halen en schakelaar uit (met de hand).
- Na afbouwen staat ~$115 USDC op de basiswallet (perp + spot). Terug naar de hoofdwallet is een tweede, aparte beweging (Bart, `!`).
- De drie gestopte ideeën hadden geen geld.

## Wat ik zelf niet heb gecontroleerd
- De maker-fee op HL-spot op ons niveau (uit het hoofd ~0,04%); de conclusie van #11 hangt eraan.
- Of NL in de paspoortnotificatie van het prospectus van mei 2026 staat.
- De oorzaak van de XMR1-val (alleen forklog; de koers zelf komt uit HL).
- De precieze verdeling van de ~$1,0 uitvoeringsverlies (#6) over ongedekte koers en spot-perpverschil.

---

## Audit
**r1 (2026-12-08), ingekort: GO-mits.** Het besluit "niet gehaald, dus afbouwen" klopt: ook zonder uitvoeringsfouten ligt de bron onder de lat. Geen oprekken: het venster 08-12 → 08-01 is het oordeelvenster, en de lat is niet meer haalbaar (~$1,56 in 31 dagen = ~16%/jr nodig).

1. **[belangrijk]** #4/#6 fout: ook ná de spotfix stond de hedge scheef (0,979 spot tegen 0,90 short, 0,079 HYPE ongedekt van 01-12 09:41 tot 05-12 13:11; `basis_hype.py:149` laat scheefstand < $10 staan). Koers 69,8 → 55,0 ≈ −$1,17 = vrijwel het hele uitvoeringsverlies. Fees ~$0,20, niet $0,133 (spotkopen betalen fee in HYPE).
2. **[belangrijk]** De trigger van `basis_traag` meet HYPE niet (gemiddelde BTC/ETH/HYPE tegen Fluid + 3pp, `scripts/overzicht.py:367-369`). Eigen heropentrigger nodig.
3. **[belangrijk]** Volgorde: `status` moet `live` blijven tot short dicht, spot verkocht, geld terug en stroom geboekt (`utils/experimenten.py:34`, `verliesbewaking.py:443`, `kpi.py:167-174`). ~0,009 HYPE blijft achter.
4. **[klein]** Lat over het venster: Aave gemiddeld 3,70% → 5,70%; het papier ligt er 0,3pp onder, niet "precies op".
5. **[klein]** Venster van 12 maanden: HYPE-funding 9,58% op de positie, ~5,2-5,3% netto op kapitaal, geen schokbron (top 5% van de uren = 19%). Live funding min fees 5,0%/jr. Ook zonder bug geen lat.
6. **[klein]** #11: MUX had om 08:20 een halve spread (~0,10%) boven de maker-fee; noemen. Maker-fee geverifieerd: `userFees` spotAdd 0,0004 (0,0384% met referral).

Gemiste kans: basis met staking (kHYPE stopte 03-11 op "$1,60/jaar", volgens de meetlat geen geldige stopreden; ~5,2 + 1,4 ≈ 6,6% > 5,59%) → idee op trede 0. Melden aan Bart: poortbesluit + commando's; tot hij schakelt handelt de code door met de fout uit #5 (centen); dip-koper telt niet mee voor het verliesbudget.

## Reactie bouwer
1. **Verwerkt** in register (`basis_hype.volgende_stap`) en `docs/besluiten.md`: verlies toegeschreven aan de scheefstand na de fix, fees ~$0,20.
2. **Verwerkt:** eigen veld `basis_hype.heropenen` (HYPE alleen, 180 dagen, basis_sim met live-parameters, ≥ T-bill + 2pp + 1pp; eerst de twee uitvoeringsfouten repareren, A1/A2, akkoord Bart). "Die HYPE al meet" geschrapt.
3. **Verwerkt:** status blijft `live` met de vier stappen (a-d) in `volgende_stap`. Afbouwen = schakelaar via `scripts/basis_hype_afbouwen.sh` (in-place schrijven), te starten door Bart; agenda-item met de vervolgstappen.
4. **Verwerkt:** beide latten (5,59% en 5,70%) in register en besluit.
5. **Verwerkt:** 12-maandsmeting en live 5,0% in register en besluit.
6. **Verwerkt:** MUX en de geverifieerde maker-fee in `mm_aandelentoken_spot`.
- Staking-idee: `basis_hype_gestaakt` op trede 0, zonder potje.
- Open fout #5 (doorschieten naar 2x): vervalt met het afbouwen; staat als voorwaarde in `heropenen`.

## Uitvoering (08-12)
- `python scripts/predeploy.py --snel` (venv): GROEN, 752 toetsen.
- **Geen deploy:** alleen `config/experimenten.json` en `config/agenda.json` (in de image) veranderden; `basis_hype` blijft `live`, dus het gedrag op de VM verandert niet. De agenda-herinnering op de VM kent de twee nieuwe vragen pas na de volgende full deploy; Bart krijgt ze nu via Telegram. Schrijven op de VM (schakelaar, deploy) mag in de geplande ronde niet zonder mens.
