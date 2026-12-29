# Claimblad: werkronde 29-12 (gepland). RPC-uitval gerepareerd, M7-verslag, dip-koper herbeoordeeld, thema-radar gestopt

*Datum: 2026-12-29 · Poort: A1 (saldo-lezing en RPC van het kasbeheer) + A3 (M7) + A4 · Mijlpaal: M7*

> Voor de controle-agent (`.claude/agents/auditor.md`). Geplande ronde zonder mens; niets gecommit of gedeployed vóór deze review.

## Wat er verandert
- `utils/treasury_executor.py`: nieuwe `_ARB_RPCS`, `_RPC_HEADERS` met eigen User-Agent. **Ook transacties lopen hierover.**
- `utils/treasury_yield_oracle.py`: zelfde lijst en headers.
- `agents/treasury_agent.py`: `_yield_onleesbaar`, weggeschreven als `yield_onleesbaar` in `treasury_state.json`.
- `utils/sleeve_nav.py`: snapshot wacht als die lijst niet leeg is.
- `utils/nav.py`: strikte lezer; storing = `fout`, geen $0.
- `scripts/wallet_inventaris.py`: Arbitrum-RPC naar publicnode.
- Nieuw: `scripts/herstel_potjesreeks.py/.sh` (start Bart, niet in deze ronde), twee testbestanden.
- `config/experimenten.json` (geen drempel gewijzigd), `config/agenda.json`, `docs/besluiten.md`, `docs/PLAN_2026-08.md`, `docs/kasbeheer.md`, `docs/verslag_M7.md`.
- Daarna een full deploy. **Geen kapitaalbeweging.**

## Beweringen
| # | Bewering | Bewijs |
|---|---|---|
| 1 | Productie: 13 dagen up, 0 herstarts, dashboard 200 | stap 1, 08:01 UTC |
| 2 | Het geld staat er: 2.514,90 aUSDC op 0x4144…, nonce 158 | `balanceOf` via arb1, publicnode, drpc, 1rpc |
| 3 | Uitval sinds 23-12 ~00:28 UTC; snapshots 24 t/m 29-12 hebben `yield_core` 0,0 en geen venue `aave` | logs, `data/sleeve_nav.json` |
| 4 | Oorzaak 1: Tenderly 429 "Public access is temporarily limited"; arb1/drpc/1rpc 403 zonder User-Agent, 10/10 goed mét | meting vanuit de container |
| 5 | Oorzaak 2: `_get_yield_balances` laat onleesbaar weg, `compute_sleeves` begint op 0,0 | code |
| 6 | Reverts worden op de vijf RPC's herkend (`code 3`), gas en nonce ook | live eth_call zonder transactie |
| 7 | De bewaking zag het wel: `yield_totaal_usd_onmeetbaar` gemeld, laatst 29-12 07:00 UTC; H5 meldde ten onrechte 0 onmeetbaar | `verliesbewaking_state.json`, `kpi.json` |
| 8 | De ronde van 22-12 mislukte na 8 seconden, dus niemand zag dit eerder | `logs/werkronde/2026-12-22_0900_gepland.log` |
| 9 | Herstel op een kopie: precies zes dagen weg, rente over 90 dagen +$22,94, H5 toont 6 gaten | `scripts/herstel_potjesreeks.py` op kopie |
| 10 | Q4: rente 2.514,90 − 2.493,40 = 21,50; basis 0,53; dip-koper −70,81; VM 41,67 (t/m 28-12) = −90,45 | `sleeve_nav`, HL, `kosten_per_dag` |
| 11 | Dip-koper 20-09 → 29-12: 283,44 → 229,66 = −19,0%; QQQ 719,44 (slot 18-09) → 678,67 (slot 28-12) = −5,7%. Snapshots zijn van 00:05 UTC en horen dus bij het slot van de dag ervoor | `sleeve_nav`, yfinance (auto_adjust) |
| 12 | Vijf posities, vijf reduceOnly-stops met gelijke grootte | HL dex xyz |
| 13 | Thema-radar = momentum en dat is al gewogen; schaduwpotjes blijven lopen | register, `schaduwpotjes.py stand` |
| 14 | Toetsen vóór de reparatie 7 rood, daarna alles groen (769 + 4) | pytest |

## Risico en terugdraaien
- Een RPC die een verkeerd of oud saldo geeft. Ergste geval: kasbeheer beslist op een verkeerd bedrag; per transactie max $10.000, bestemmingen alleen eigen adressen en protocollen uit de config.
- Snapshot blijft uit zolang een protocol onleesbaar is: dat is de bedoeling (de bewaking meldt na 26 uur).
- Terug: `git revert` + deploy, maar dan is het kasbeheer weer blind.

## Wat ik zelf niet heb gecontroleerd
- `eth_sendRawTransaction` op de nieuwe RPC's (vraagt een echte transactie).
- `get_arb_usdc_balance` en `get_total_yield_balance` geven nog 0,0 bij een fout (kasbeheer-state, RiskManager, Telegram-status); niet aangepast.
- T-bill 3,6% en HYPE-basis 5,3% zijn overgenomen uit eerdere rondes.
- H4 rust op de oefening van 15-09.

---

## Audit
*(in te vullen door de controle-agent)*

**r1 (29-12), ingekort: GO-mits.** 1 [vóór deploy] kasbeheer bestelde blind 69× een opname uit de dip-koper; 2 herstelscript zonder einddatum kan een echt verlies wissen; 3 dip-koper Q4 dubbelzinnig (−$71 gerealiseerd, −$50 waarde); 4 M7 te mild over H4, meetlat (euro's, box 3) ontbreekt; 5 "al verstuurd" telt als mislukt; 6 `_is_revert` matcht code 30; 7 wallet-USDC stil nul; 8 H2 te gunstig over een gat; 9 motivering thema-radar te sterk.

## Reactie bouwer
De 69 pogingen had ik gemist; ze zijn zelf bevestigd in `treasury_proposals.json` (69× FAILED).
1. **Verwerkt:** `_is_blind()` vóór voorstellen, HL-overschot, sleeve-funding en -rebalance, in `run` en `run_fast`; HL-overschot leest strikt.
2. **Verwerkt:** `TOT`; na die datum alleen H2. Twee toetsen.
3. **Verwerkt** in agenda, register, besluiten, verslag.
4. **Verwerkt** in verslag en PLAN; beslisdatum 31-01-2027 voor de plaatsing.
5. **Verwerkt:** hash uit de handtekening, `_tx_bekend`. **Open:** lezen op het blok van de receipt (verouderde node).
6. **Verwerkt.** 7. **Verwerkt:** wallet strikt in `run`. 8. **Verwerkt:** kalenderdagen. 9. **Verwerkt.**

**r2 (29-12): GO.** Restpunten: lege protocolconfig telt nu als blind (toets); toets voor kalenderdagen toegevoegd; lezen op het blok van de receipt staat als voorwaarde in PLAN, vóór geld via Arbitrum beweegt.
- Vraag 2: als de dip-koper stopt, kan `sleeve_rebalance` uit; meenemen in die stap.

## Uitvoering (29-12)
- `predeploy.py` GROEN, 785 toetsen. Commit `d9c2895`, CI groen. **Full deploy** 08:31 UTC, live verificatie 10/10.
- Daarna: dashboard 200, 0 herstarts, NAV $5.226,75, `yield_onleesbaar` leeg, Aave $2.514,90, totaal kasbeheer $2.773,13, vijf reduceOnly-stops, `onmeetbaar` van de verliesbewaking leeg.
- Vlak vóór de herstart (08:28 UTC) kwam er nog één blinde bestelling bij (de 70e); na de deploy geen nieuwe in de eerste volledige ronde.
- Proefdraai van het herstelscript op de VM weigert zoals bedoeld: de laatste snapshot is zelf nog fout. Vanaf 30-12 kan Bart het starten.
- Geen kapitaalbeweging. Overzichtspagina gebouwd, niet gepubliceerd.
- Geen nieuw idee op papier deze ronde: de storing ging voor.
