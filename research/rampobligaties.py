"""Rampobligaties (cat bonds) op papier: idee en papierstap uit werkronde 15-12-2026.

Vraag: levert de premie voor het dragen van natuurramprisico, zoals fondsen hem na kosten
oogsten, genoeg boven de dollarrente zonder risico, en los van de aandelenmarkt?

Criteria VOORAF vastgelegd (15-12, voor de eerste run), per fonds met >= 8 jaar historie:
  A. Exces boven kas (BIL) >= 2,0 pp/jaar in BEIDE helften (meetlat 16-11: T-bill + 2pp).
  B. Beta tegen de wereldindex (ACWI, maandrendementen) <= 0,3.
  C. Grootste daling op maandslot <= 15%.
Door naar schaduw alleen als A, B en C alle drie gehaald zijn; anders stoppen.
Een bron die in schokken betaalt: venster >= 12 maanden, dus ook de slechtste rollende 12 maanden.

DATAFOUT GEVONDEN NA DE EERSTE RUN (criteria niet gewijzigd): Yahoo mist bij SHRIX alle
uitkeringen van voor 2019 (0 dividendregels, wel dagdalingen van 5-7% op uitkeringsdagen). De
eerste uitslag (helften -1,30 / +6,67, daling -16,3%, STOPPEN) is daarom ongeldig. Herstel:
jaarrendementen op NAV van AAII (2016-2018; 2019-2025 stemmen overeen met Yahoo binnen 0,1pp);
het verschil per jaar gelijk over de twaalf maanden verdeeld. 2013-2015 valt af: geen bron
gevonden, en ruwe Yahoo-data is daar fout. Dat is een aanname over de MAANDverdeling, dus de
daling (C) is een benadering; de jaarcijfers (A) niet.

SHRIX = Stone Ridge High Yield Reinsurance Risk Premium Fund (cat bonds, sinds 2013) is de
toets. CBYYX = Pioneer CAT Bond (2023) is te kort en alleen ter vergelijking; SRRIX (Stone Ridge
Reinsurance Interval) is risicovoller herverzekeringsrisico en geen cat-bondfonds: gemeld, telt
niet mee. Deze fondsen zijn in de EU niet koopbaar (PRIIPs). Koopbaar is C47B.DE / CATB.L
(KRC Cat Bond UCITS ETF, kosten 1,28%, sinds 12-2025): te kort voor een oordeel.

    python research/rampobligaties.py
"""
import json
import sys
import time
import urllib.request

import numpy as np
import pandas as pd

LAT_PP = 2.0
MAX_BETA = 0.3
MAX_DALING = -0.15
MIN_MAANDEN = 96
# SHRIX, NAV-rendement per jaar in %, AAII (aaii.com/fund/ticker/SHRIX), gelezen 15-12-2026
AAII_SHRIX = {2016: 6.7, 2017: -3.2, 2018: 2.8, 2019: 4.6, 2020: 6.9, 2021: 1.9, 2022: -3.4,
              2023: 21.0, 2024: 16.7, 2025: 13.1}
HERSTEL_JAREN = (2016, 2017, 2018)


def koers(tk, start):
    """Dagreeks uit de Yahoo-chart-API, uitkeringen herbelegd (adjclose)."""
    p1 = int(pd.Timestamp(start, tz="UTC").timestamp())
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{tk}?period1={p1}&period2={int(time.time())}"
           "&interval=1d&events=div,split")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    res = json.load(urllib.request.urlopen(req, timeout=30))["chart"]["result"][0]
    adj = res["indicators"]["adjclose"][0]["adjclose"]
    return pd.Series(adj, index=pd.to_datetime(res["timestamp"], unit="s"), dtype=float).dropna()


def maand(tk, start):
    """Maandrendementen; de lopende maand telt niet mee."""
    m = koers(tk, start).resample("ME").last()
    m = m[m.index < pd.Timestamp.now().normalize().replace(day=1)]
    return m.pct_change(fill_method=None).dropna()


def herstel(r):
    """Schaal de maanden van 2016-2018 zodat het jaar op het AAII-rendement uitkomt; 2013-2015 weg."""
    r = r[r.index.year >= min(HERSTEL_JAREN)].copy()
    for j in HERSTEL_JAREN:
        mask = r.index.year == j
        if mask.sum() != 12:
            raise ValueError(f"{j}: {mask.sum()} maanden, herstel kan niet")
        factor = ((1 + AAII_SHRIX[j] / 100) / (1 + r[mask]).prod()) ** (1 / 12)
        r[mask] = (1 + r[mask]) * factor - 1
    return r


def ann(r):
    return (1 + r).prod() ** (12 / len(r)) - 1


def daling(r):
    c = pd.concat([pd.Series([1.0]), (1 + r).cumprod()])
    return (c / c.cummax() - 1).min()


def meting(p, m, f):
    """p, m, f: maandrendementen fonds, markt, kas. Geeft de maten; None bij te weinig data."""
    df = pd.concat([p, m, f], axis=1, join="inner").dropna()
    df.columns = ["p", "m", "f"]
    if len(df) < 12:
        return None
    ep, em = df.p - df.f, df.m - df.f
    h = len(df) // 2
    exces = lambda d: (ann(d.p) - ann(d.f)) * 100
    r12 = (1 + df.p).rolling(12).apply(np.prod, raw=True) - 1
    return {"df": df, "n": len(df), "rend": ann(df.p) * 100, "kas": ann(df.f) * 100,
            "x": exces(df), "x1": exces(df.iloc[:h]), "x2": exces(df.iloc[h:]),
            "beta": np.cov(ep, em)[0, 1] / em.var(), "daling": daling(df.p),
            "slechtste_12m": r12.min(), "slechtste_maand": df.p.min()}


def oordeel(u):
    return {"A": u["x1"] >= LAT_PP and u["x2"] >= LAT_PP, "B": u["beta"] <= MAX_BETA,
            "C": u["daling"] >= MAX_DALING, "lang_genoeg": u["n"] >= MIN_MAANDEN}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    m, f = maand("ACWI", "2012-12-01"), maand("BIL", "2012-12-01")
    for tk, telt in (("SHRIX", True), ("CBYYX", False), ("SRRIX", False)):
        try:
            r = maand(tk, "2012-12-01")
            if tk == "SHRIX":
                for j, v in AAII_SHRIX.items():
                    if j not in HERSTEL_JAREN:
                        y = ((1 + r[r.index.year == j]).prod() - 1) * 100
                        if abs(y - v) > 0.3:
                            print(f"  LET OP: SHRIX {j} Yahoo {y:.1f}% tegen AAII {v:.1f}%")
                r = herstel(r)
            u = meting(r, m, f)
        except Exception as e:
            print(f"{tk}: ONMEETBAAR ({type(e).__name__}: {e})")
            continue
        if u is None:
            print(f"{tk}: ONMEETBAAR (minder dan 12 maanden)")
            continue
        d = u["df"]
        print(f"{tk}: {d.index[0]:%Y-%m}..{d.index[-1]:%Y-%m} n={u['n']}{'' if telt else '  (telt niet mee)'}")
        print(f"  rendement {u['rend']:.2f}%/jr, kas {u['kas']:.2f}, exces {u['x']:+.2f} pp | helften "
              f"{u['x1']:+.2f} / {u['x2']:+.2f} pp | beta {u['beta']:.2f}")
        print(f"  daling {u['daling']:.1%}, slechtste 12 maanden {u['slechtste_12m']:.1%}, "
              f"slechtste maand {u['slechtste_maand']:.1%}")
        jaar = d.groupby(d.index.year).apply(lambda g: pd.Series(
            {"fonds": ((1 + g.p).prod() - 1) * 100, "kas": ((1 + g.f).prod() - 1) * 100}))
        print("  per jaar (fonds/kas): " + ", ".join(f"{j} {r.fonds:.1f}/{r.kas:.1f}" for j, r in jaar.iterrows()))
        if telt:
            o = oordeel(u)
            print(f"  A {o['A']}  B {o['B']}  C {o['C']}  lang genoeg {o['lang_genoeg']} -> "
                  + ("door naar schaduw" if all(o.values()) else "STOPPEN"))
    for tk in ("CATB.L", "C47B.DE"):
        try:
            k = koers(tk, "2025-12-01")
            print(f"{tk}: {k.index[0]:%Y-%m-%d} {k.iloc[0]:.3f} -> {k.index[-1]:%Y-%m-%d} {k.iloc[-1]:.3f} "
                  f"({k.iloc[-1] / k.iloc[0] - 1:+.1%}), n={len(k)}, daling {(k / k.cummax() - 1).min():.1%}")
        except Exception as e:
            print(f"{tk}: ONMEETBAAR ({type(e).__name__}: {e})")


if __name__ == "__main__":
    main()
