# Claimblad: werkronde 01-12 (gepland). KPI-stand, fix HYPE-basis (spotpoot), renteladder sUSDS

*Datum: 2026-12-01 · Poort: A4 wekelijks + A1 (code die geld raakt: `utils/basis_hype.py`) · Mijlpaal: M7*

> Voor de controle-agent (`.claude/agents/auditor.md`). Geplande ronde zonder mens; niets gecommit
> of gedeployed vóór deze review.

## Wat er verandert
- **`utils/basis_hype.py` (geldcode, A1):** de bijsturing boven 2x geeft beide poten één hoeveelheid
  op de orderstap van 0,01 HYPE, minstens het minimum (`_min_qty`). De spotverkoop rondt af met een
  epsilon (`_lot_omlaag`) en faalt luid onder het HL-minimum van $10, in plaats van zichzelf stil over
  te slaan. Is de hedge scheef, ontbreekt marge en helpt de spot-USDC niet, dan verkoopt hij minstens
  het minimum aan spot, ook als het overschot daaronder ligt.
- `tests/test_basis_hype.py`: 1 toets aangepast (verwachting op de orderstap), toetsen erbij
  (replay van de productiestand van 05:37 en van 03:03, een koersraster, geen heen-en-weer over
  vier cycli, luid falen, geen lot kwijt door afronding).
- `config/experimenten.json`: `basis_hype` › `volgende_stap` en `rente_ladder` › `volgende_stap`/`herzien`.
- `docs/besluiten.md`: twee regels. `config/agenda.json`: ongewijzigd (de open vragen staan er al).

## Beweringen
| # | Bewering | Bewijs |
|---|---|---|
| 1 | Productie gezond: 13 dagen up, RestartCount 0, dashboard 200, 280 MiB, host 1.319 MB beschikbaar | stap-1-commando ~07:55 UTC |
| 2 | KPI 01-12 00:08: H1 −$59,34 over 90 dagen (opbrengst −$18,21, kosten $41,13, dip-koper netto −$38,49) · H2 −0,02pp (3,25% tegen 3,266%) · H3 $0 · H4 2,77 min, alles gevonden · H5 0 gaten, 0 onmeetbaar | `data/kpi.json` › `history[-1]` |
| 3 | Verliesbewaking draait (`laatste_ronde` ~1 min oud), `onmeetbaar` leeg, experimentverlies $0, geen nieuwe `gemeld` (nog steeds die van 12-10 en 23-10) | `data/verliesbewaking_state.json` |
| 4 | **De werkronde van 24-11 is niet afgerond.** Start 09:13, de ssh van stap 1 faalde (exit 4) na ~8 min, het log stopt om 09:31 zonder eindbericht, zonder commit en zonder audit | `logs/werkronde/2026-11-24_0913_gepland.*` |
| 5 | **Fout in de HYPE-basis:** in 10 dagen 6 fills, alle zes op de perp, geen enkele spot-fill. Op 23-11 14:20 en op 01-12 05:37 en 05:58 kromp de short met 0,16 terwijl de spot (1,139 HYPE) bleef staan. Oorzaak: `short_kleiner` rondde 0,158 af op 0,16 ($11,13), `spot_verkoop` rondde naar beneden af op 0,15 ($10,43 < $11) en sloeg zichzelf zonder melding over. Gevolg: hedge scheef → short weer omhoog → 2,01x → opnieuw: vier wissels tussen 05:37 en 06:09 | HL `userFillsByTime` basis-wallet sinds 21-11; `data/basis_hype_state.json` › `historie`; logregels `BasisHype:` sinds 00:00 |
| 6 | De short_volgt_spot-orders vulden 0,08 minder dan gevraagd (03:04: gevraagd 0,16, gevuld 0,08; 06:09: 0,24 tegen 0,16). Verklaring: de marge ($37,26) draagt bij 2x maar ~1,07 HYPE short. Dat is het gevolg van punt 5: de spot is te groot voor de marge omdat hij nooit verkocht werd | idem; `perp_av` in de state |
| 7 | Schade tot nu toe: fees $0,03; nu netto long 0,079 HYPE (~$5,45) ongedekt, hefboom 1,96x. Waarde $115,88 op $115 inleg | state 08:02 UTC, fills |
| 8 | De fix bijt: 150 toetsen groen. Vier gerichte mutaties worden rood: oude afronding bij de bijsturing (55), scheef-tak zonder minimum (1), stil overslaan (1), executor zonder epsilon (4) | `pytest tests/test_basis_hype.py`; mutaties met sed op een kopie, bestand daarna hersteld |
| 9 | Replay met de fix: stand van 05:37 → één cyclus verkoopt 0,16 spot en koopt 0,16 short terug, daarna drie cycli niets, hedge binnen het minimum | `test_geen_heen_en_weer_na_bijsturen` |
| 10 | Dip-koper: geen nieuwe stop sinds 17-11. HL accountValue $219,09, 5 posities, 5 beursstops (Stop Market, reduceOnly, sz = szi). Sinds 18-11: CRWV gesloten (+$2,20), CRCL opnieuw geopend | HL `clearinghouseState`/`frontendOpenOrders`/fills, dex xyz |
| 11 | NAV $5.198,07 (17-11: $5.241,85); het verschil zit vooral bij de broker (live koers) en de crypto | `python -m utils.nav` 08:07 UTC |
| 12 | Poorten: geen poortbesluit vandaag. `rente_ladder` herzien 24-11 is gemist (punt 4) en nu gedaan, zie 13. HYPE-basis evaluatie 08-12, dip-koper 22-12, M7 31-12. Open bij Bart sinds 18-11: dip-koper stoppen, HLP-poort | `config/experimenten.json`, `config/agenda.json` |
| 13 | Renteladder, risicotoets sUSDS (papier): op Arbitrum loopt de uitstap via Spark PSM3 (1:1, zonder fee, maar alleen zolang er USDC in de PSM ligt; een Euler-voorstel noemde ~$10 mln op Arbitrum, gedateerd), de contracten zijn upgradebaar en een bevriesfunctie is aangekondigd. **Op 19-11-2026 liep er volgens Crypto Briefing ~$1,5 mrd uit de PSM-reserves van Sky** (USDS-aanbod −35%, na een rapport over illegale PSM-stromen). Niet onafhankelijk bevestigd. Oordeel: sUSDS is geen "gemiste risicovrije rente" maar een protocol- en run-risico; bij de eerste +1pp gaat Aave Ethereum voor | webzoek 01-12 (bronnen in `rente_ladder`) |

## Raakt deze KPI's / poorten
- H3/H1 via het potje `basis` (alleen fees; geen nieuwe inleg). Geen kapitaalbeweging, geen poortbesluit.
- Deploy: alleen `utils/basis_hype.py` (hot-patch van één bestand of full deploy).

## Risico en terugdraaien
- Max op het spel: het potje van $115,88. De fix laat de spotpoot nu echt handelen: eerstvolgende
  bijsturing boven 2x verkoopt ~0,16 HYPE spot (~$11). Een verkoop onder $10 faalt nu luid (teller
  `fouten`, Telegram na 3) in plaats van stil.
- Terugdraaien: `git revert` + hot-patch van het oude bestand.

## Wat ik zelf niet heb gecontroleerd
- Of HL de spotorder van 0,16 HYPE echt vult (de FakeEx vult altijd). De `create_spot_order`-route
  is wel eerder in productie gebruikt bij het openen (08-10, 09-11, 20-11).
- Het nieuws van 19-11 over Sky komt uit één bron.

---

## Audit
**r1 (2026-12-01), ingekort: GO-mits. Fix mag erin; deploy na de voorwaarden bij 1 en 2.**

1. **[belangrijk, A4]** De ronde van 24-11 viel stil weg: het log eindigt op de startregel van claude (09:18:45), zonder `exit=`, `MISLUKT` of `TELEGRAM`. Het script zelf viel weg (pc uit of slaap), dus de meldingen voor "mislukt" en "te lang" kwamen nooit aan de beurt. **V:** vastleggen en laten melden.
2. **[klein]** `HL_MIN_USD = 10` niet getoetst (mutatie 10 → 11 bleef groen). Of HL het minimum op de limietprijs met slippage toetst, is open; een weigering is alleen luid in de log, geen schade.
3. **[klein]** Afbouw kan pas boven ~$190 per HYPE vastlopen op de raise (restant ~$10 spot, short al dicht). Nu geen actie.
4. **[klein, A4]** De oude zin "OORDEEL 16-11: … gemiste risicovrije rente" stond nog in `rente_ladder`, tegen het nieuwe oordeel in.

Nagerekend zonder bevinding: de diagnose bij px 69,554 en 69,623 (0,16 tegen 0,15, $10,43 < $11); één hoeveelheid voor beide poten, altijd ≥ $11; reduceOnly op elke verkleining; geen spotlus (03:03-stand → 1,41x, daarna niets); hefboomkader ongewijzigd; mutaties 54 / 1 / 1 / 7 / 100 rood. sUSDS: DeFiLlama USDS-aanbod $5,24 mrd (19-11) → $3,21 mrd (20-11), −39%; op Arbitrum ~$0,4 mln USDS.

## Reactie bouwer
1. **Verwerkt:** `scripts/werkronde_gepland.ps1` controleert bij de start of de vorige geplande ronde een eindregel heeft (` exit=`, `START MISLUKT`, `TIJD OP`) en stuurt anders Telegram. Getoetst op de echte logs: 24-11 → zou melden, 17-11 → niet. Parser 0 fouten, alleen ASCII.
2. **Verwerkt:** grenstoets `test_spot_verkoop_grens_ligt_op_het_hl_minimum_van_10` (mutatie 10 → 11 nu rood). De vraag naar de limietprijs blijft open; eerste echte spot-fill na de deploy controleren in `userFillsByTime`.
3. Erkend, geen actie (HYPE ~$69).
4. **Verwerkt:** oude zin gemarkeerd als vervangen; DeFiLlama-cijfers en ~$0,4 mln USDS op Arbitrum toegevoegd aan `rente_ladder`.

## Deploy (01-12)
**Hot-patch** van `utils/basis_hype.py` na commit e97ded4 (LF, md5 `20f6eb3f…` op host en in de container), herstart 08:31 UTC. Dashboard 200, RestartCount 0, 0 ERROR/Traceback in de logs sinds de herstart. Eerste basiscyclus met de nieuwe code 08:39 UTC: fouten 0, hefboom 1,94x binnen de band, dus geen order. NAV $5.236,67. De eerste echte spotverkoop volgt bij de volgende bijsturing boven 2x; controleer die in `userFillsByTime` (evaluatie 08-12). SSH naar de VM viel na de herstart drie keer weg (plink exit 1, VM RUNNING); Cloud Logging werkte wel.
- Overzichtspagina gebouwd (VM-stand 08:17 UTC), **niet gepubliceerd**: geen artifact-tool in de geplande sessie. `config/agenda.json` ongewijzigd: de twee vragen van 18-11 staan open.
