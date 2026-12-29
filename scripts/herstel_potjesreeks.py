"""Haalt de verzonnen nullen van 24-12-2026 en later uit de potjesreeks en de KPI's.

Draait IN de container via `bash scripts/herstel_potjesreeks.sh [--schrijf]`; zonder --schrijf
verandert er niets. Achtergrond: docs/audits/2026-12-29-werkronde.md. Tijdens de RPC-uitval
boekte de dagsnapshot $0 voor het veilige potje. H1 herstelt vanzelf zodra het saldo terug is,
H2 niet: één dag van -100% maakt het samengestelde rendement 90 dagen lang nul.

Een foute dag wordt een GAT, geen geschat getal: H5 telt hem dan eerlijk mee.
"""
import json
import os
import shutil
import sys

SLEEVE = "data/sleeve_nav.json"
KPI = "data/kpi.json"
VANAF, TOT = "2026-12-24", "2026-12-29"      # on-chain vastgesteld: het geld stond er


def is_verzonnen(h):
    """Nul én geen Aave-regel: het saldo ontbrak. Een gelezen nul zou er net zo uitzien,
    daarom alleen binnen het venster waarvan on-chain vaststaat dat het geld er stond."""
    return (VANAF <= h.get("date", "") <= TOT and not (h.get("sleeves") or {}).get("yield_core")
            and "aave" not in (h.get("venues") or {}))


def herstel_reeks(d):
    weg = [h["date"] for h in d["history"] if is_verzonnen(h)]
    if weg and is_verzonnen(d["history"][-1]):
        raise SystemExit("De laatste snapshot is zelf nog fout: eerst de reparatie live en een "
                         "nieuwe dagsnapshot (rond 00:05 UTC), dan pas herstellen.")
    d["history"] = [h for h in d["history"] if h["date"] not in weg]
    return weg


def _maak_onmeetbaar(r):
    # H2 blijft ook NA de storing op -100% (samengesteld), H1 klopt dan alweer.
    r["h2"].update(rendement_jaar_pct=None, verschil_pp=None, doel_gehaald=False)
    if r["date"] > TOT:
        return
    r["h1"].update(opbrengst_usd=None, netto_usd=None, doel_gehaald=False)
    r["h1"]["per_potje_usd"]["yield_core"] = None
    r["h5"]["onmeetbaar"] = sorted(set(r["h5"].get("onmeetbaar") or []) | {"yield_core"})
    r["h5"]["doel_gehaald"] = False


def herstel_kpi(d):
    fout = []
    for r in d["history"] + [d["laatste"]]:
        rendement = (r.get("h2") or {}).get("rendement_jaar_pct")
        if r["date"] >= VANAF and rendement is not None and rendement <= -99:
            _maak_onmeetbaar(r)
            fout.append(r["date"])
    return sorted(set(fout))


def main(schrijf):
    klaar = []
    for pad, herstel in ((SLEEVE, herstel_reeks), (KPI, herstel_kpi)):
        with open(pad, encoding="utf-8") as fh:
            d = json.load(fh)
        dagen = herstel(d)
        print("%s: %s" % (pad, ", ".join(dagen) or "niets te herstellen"))
        klaar.append((pad, d, dagen))
    if not schrijf:
        print("Proefdraai: niets geschreven. Met --schrijf voert hij het uit.")
        return
    for pad, d, dagen in klaar:
        if not dagen:
            continue
        kopie = pad + ".voor_herstel"
        if not os.path.exists(kopie):       # een tweede run mag de echte kopie niet overschrijven
            shutil.copyfile(pad, kopie)
        with open(pad, "w", encoding="utf-8") as fh:    # in-place: bind mount
            json.dump(d, fh, indent=1 if pad == SLEEVE else 2, ensure_ascii=False)
    from utils.kpi import update_kpi        # vandaag opnieuw, op de herstelde reeks
    r = update_kpi()
    print("Nieuwe stand:", json.dumps({k: r[k] for k in ("date", "h1", "h2", "h5")}, ensure_ascii=False))


if __name__ == "__main__":
    main("--schrijf" in sys.argv)
