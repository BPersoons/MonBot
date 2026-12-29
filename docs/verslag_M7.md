# Verslag M7 — wat leverde het plan van 15 september op?

*29-12-2026. Bronnen: `data/sleeve_nav.json`, HL-fills en funding, `cost_log.json`, `config/experimenten.json`.*

**Conclusie.** Het project is niet winstgevend en geen enkele bron rechtvaardigt nu opschalen. De dip-koper verloor
dit kwartaal $50, en de bewaking was eind december zes dagen blind voor het grootste potje. Dat geld was veilig, maar een verlies hadden we niet gezien.

## De vijf doelen

| Doel | Uitkomst | Gehaald |
|---|---|---|
| H1 netto positief per kwartaal | Q4 (1-10 t/m 29-12): rente +$21,50, HYPE-basis +$0,53, dip-koper −$70,81, VM −$41,67 = **−$90,45** | nee, eerste gemiste kwartaal |
| H2 beheerde potjes ≥ Aave + 2pp | +0,14pp op 23-12, de laatste geldige meting. Het potje zit in Aave, dus dit kon niet hoger | nee |
| H3 experimentverlies < $250 | $0 (HYPE-basis staat op +$0,53). De dip-koper valt bewust buiten dit budget | ja |
| H4 verlies gezien binnen 10 min | oefening van september gehaald (2,77 min); in de praktijk van 23 t/m 29-12 blind voor 48% van het vermogen | alleen in de oefening |
| H5 meting zonder gaten | 24 t/m 29-12 geen geldige meting van het veilige potje | **nee** |

De −$70,81 van de dip-koper is gerealiseerd; de waarde van het potje daalde $49,58.

Zonder de dip-koper was Q4 −$19,64: de rente dekt ongeveer de helft van de server.

## Per bron: loont opschalen?

In dollars en vóór belasting. De meetlat vraagt euro's na box 3; dat verlaagt elke dollarbron, dus geen oordeel wordt er gunstiger van.

| Bron | Gemeten | Lat | Oordeel |
|---|---|---|---|
| Aave Arbitrum | 2,82% over 365 dagen | T-bill 3,6% | veilig, maar onder de dollarrente zonder risico |
| HYPE-basis | live 0,0%, op papier ~5,3% | 5,6% | niet gehaald, afbouwen |
| HLP | 7,6% nu, sterk wisselend | 6,2% | eerst een maand boven de lat, en jouw akkoord op de nieuwe poort |
| Rampobligaties | +4,7pp historisch, nu ~+0,4pp | +2pp | wachten op een hogere premie |
| Dip-koper | −19,0% sinds 20-09 | Nasdaq-100 −5,7% | stoppen |
| Trage basis (BTC/ETH/HYPE) | 5,4% op kapitaal | 7,8% | wachten |

## Advies

1. **Dip-koper stoppen en HYPE-basis afbouwen.** Samen ~$340 terug naar het veilige potje; dat haalt de grootste verliespost weg.
2. **Geen nieuw geld naar een bron.** Er is er geen die de lat houdbaar haalt.
3. **Beslis bij een grotere inleg eerst waar het veilige deel staat.** Aave Arbitrum ligt 0,78pp onder de T-bill-rente: ~€780 per jaar op €100.000.
   Een spaarrekening geeft 2,60%, zonder valutarisico en gunstiger in box 3 (na belasting 2,14%). Voorstel: beslis dit uiterlijk 31-01-2027. Geen fiscaal advies.
4. **31-03-2027 is het volgende beslismoment.** Mist H1 weer, dan volgt het besluit over de VM. Ook zonder de dip-koper mist hij op dit tempo (~−$20 per kwartaal).
