"""Het herstel van de zes verzonnen nullen (werkronde 29-12-2026) raakt alleen die dagen."""
import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import herstel_potjesreeks as hp  # noqa: E402


def _dag(datum, geld, aave=True):
    return {"date": datum, "sleeves": {"yield_core": geld}, "venues": {"aave": geld} if aave else {}}


GOED = [_dag("2026-12-22", 2513.26), _dag("2026-12-23", 2513.45)]
FOUT = [_dag("2026-12-24", 0.0, False), _dag("2026-12-29", 0.0, False)]


def test_alleen_de_verzonnen_dagen_gaan_weg():
    d = {"history": copy.deepcopy(GOED + FOUT + [_dag("2026-12-30", 2515.1)])}
    assert hp.herstel_reeks(d) == ["2026-12-24", "2026-12-29"]
    assert [h["date"] for h in d["history"]] == ["2026-12-22", "2026-12-23", "2026-12-30"]


def test_weigert_zolang_de_laatste_dag_zelf_fout_is():
    with pytest.raises(SystemExit):
        hp.herstel_reeks({"history": copy.deepcopy(GOED + FOUT)})


def test_een_nul_van_voor_het_venster_blijft_staan():
    d = {"history": [_dag("2026-09-01", 0.0, False)] + copy.deepcopy(GOED)}
    assert hp.herstel_reeks(d) == [] and len(d["history"]) == 3


def test_kpi_wordt_onmeetbaar_en_geen_getal():
    def regel(datum, rendement):
        return {"date": datum, "h1": {"netto_usd": -2605.0, "opbrengst_usd": -2563.0, "doel_gehaald": False,
                                      "per_potje_usd": {"yield_core": -2493.0}},
                "h2": {"rendement_jaar_pct": rendement, "verschil_pp": -103.3, "doel_gehaald": False},
                "h5": {"onmeetbaar": [], "doel_gehaald": True}}
    d = {"history": [regel("2026-12-23", 3.4), regel("2026-12-24", -100.0)], "laatste": regel("2026-12-29", -100.0)}
    assert hp.herstel_kpi(d) == ["2026-12-24", "2026-12-29"]
    assert d["history"][0]["h2"]["rendement_jaar_pct"] == 3.4
    assert d["history"][1]["h1"]["netto_usd"] is None and d["laatste"]["h5"]["onmeetbaar"] == ["yield_core"]


def test_een_nul_na_de_storing_is_een_echt_verlies_en_blijft_staan():
    d = {"history": copy.deepcopy(GOED + FOUT) + [_dag("2027-01-05", 0.0, False), _dag("2027-01-07", 2515.0)]}
    assert hp.herstel_reeks(d) == ["2026-12-24", "2026-12-29"]
    assert "2027-01-05" in [h["date"] for h in d["history"]]


def test_kpi_na_de_storing_houdt_h1():
    r = {"date": "2027-01-02", "h1": {"netto_usd": -92.0}, "h2": {"rendement_jaar_pct": -100.0}, "h5": {}}
    hp.herstel_kpi({"history": [], "laatste": r})
    assert r["h1"]["netto_usd"] == -92.0 and r["h2"]["rendement_jaar_pct"] is None
