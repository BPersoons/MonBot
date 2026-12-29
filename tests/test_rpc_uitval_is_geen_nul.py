"""RPC-uitval mag nooit als $0 in de cijfers komen (gevonden in de werkronde van 29-12-2026).

Op 23-12 sloot Tenderly zijn gratis toegang. De reserve-RPC's weigerden elke aanroep met
403 omdat urllib zich als 'Python-urllib' meldt. Kasbeheer liet het onleesbare saldo netjes
weg, maar de dagsnapshot telde "ontbreekt" als nul: zes dagen lang $0 voor het veilige potje,
en een H1 van -$2.606 terwijl er $2.515 op Aave stond en H5 "0 onmeetbaar" meldde.
"""
import json
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents import treasury_agent as ta  # noqa: E402
from utils import nav  # noqa: E402
from utils import sleeve_nav as sn  # noqa: E402
from utils import treasury_executor as te  # noqa: E402
from utils import treasury_yield_oracle as yo  # noqa: E402

PROTOCOLLEN = [
    {"id": "aave-v3-arbitrum-usdc", "type": "aave_v3", "receipt_token": "0x" + "a" * 40},
    {"id": "fluid-fusdc-arbitrum", "type": "erc4626", "vault_address": "0x" + "b" * 40},
    {"id": "compound-v3-arbitrum-usdc", "type": "compound_v3", "comet_address": None},
]


class _Antwoord:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b'{"jsonrpc":"2.0","id":1,"result":"0x2a"}'


# ── De reserves moeten echt reserves zijn ────────────────────────────────────

@pytest.mark.parametrize("roep", [lambda: te._rpc("eth_blockNumber", []),
                                  lambda: yo._eth_call("0xdead", "0xbeef")])
def test_rpc_meldt_zich_niet_als_python_urllib(monkeypatch, roep):
    """drpc, 1rpc en arb1 geven 403 op de standaardnaam van urllib (gemeten 29-12, 10/10)."""
    gezien = []

    def nep(req, timeout=None):
        gezien.append(req.get_header("User-agent"))
        return _Antwoord()

    monkeypatch.setattr("urllib.request.urlopen", nep)
    assert roep() == "0x2a"
    assert gezien and gezien[0] and "urllib" not in gezien[0].lower()


def test_minstens_drie_onafhankelijke_rpcs_en_een_gedeelde_lijst():
    hosts = {u.split("/")[2] for u in te._ARB_RPCS}
    assert len(hosts) >= 3
    assert yo._ARB_RPCS == te._ARB_RPCS


# ── Kasbeheer zegt wat het niet kon lezen ────────────────────────────────────

def _agent(monkeypatch, aave):
    agent = object.__new__(ta.TreasuryAgent)
    agent._load_protocol_config = MagicMock(return_value=PROTOCOLLEN)
    monkeypatch.setattr(te, "lees_aave_saldo", aave)
    monkeypatch.setattr(te, "lees_erc4626_saldo", lambda v, w: 0.0)
    return agent


def _kapot(*a):
    raise RuntimeError("Unauthorized")


def test_kasbeheer_onthoudt_welk_saldo_onleesbaar_was(monkeypatch):
    agent = _agent(monkeypatch, _kapot)
    assert "aave-v3-arbitrum-usdc" not in agent._get_yield_balances()
    assert agent._yield_onleesbaar == ["aave-v3-arbitrum-usdc"], \
        "compound zonder adres is bewust uit en hoort hier niet in"


def test_kasbeheer_wist_de_lijst_zodra_alles_weer_leesbaar_is(monkeypatch):
    agent = _agent(monkeypatch, _kapot)
    agent._get_yield_balances()
    monkeypatch.setattr(te, "lees_aave_saldo", lambda w: 2514.9)
    agent._get_yield_balances()
    assert agent._yield_onleesbaar == []


# ── De dagsnapshot: liever een gat dan een verzonnen nul ─────────────────────

def _snapshot(tmp_path, monkeypatch, staat):
    monkeypatch.chdir(tmp_path)
    (tmp_path / sn.TREASURY_STATE_FILE).write_text(json.dumps(staat))
    s = sn.SleeveNAV.__new__(sn.SleeveNAV)
    s.config = {"sleeves": ["yield_core"], "default_yield_sleeve": "yield_core",
                "source_map": {"yield_balances.aave-v3-arbitrum-usdc": "yield_core"}}
    for naam in ("_conviction_value", "_tradfi_value", "_thematic_exposure_value", "_basis_value"):
        monkeypatch.setattr(sn.SleeveNAV, naam, staticmethod(lambda: 0.0))
    return s.compute_sleeves()


def test_snapshot_wacht_als_kasbeheer_een_saldo_niet_kon_lezen(tmp_path, monkeypatch):
    assert _snapshot(tmp_path, monkeypatch, {
        "yield_balances": {"fluid-fusdc-arbitrum": 0.0},
        "yield_onleesbaar": ["aave-v3-arbitrum-usdc"]}) is None


def test_snapshot_gaat_door_als_alles_leesbaar_is(tmp_path, monkeypatch):
    sleeves, _ = _snapshot(tmp_path, monkeypatch, {
        "yield_balances": {"aave-v3-arbitrum-usdc": 2514.9}, "yield_onleesbaar": []})
    assert sleeves["yield_core"] == 2514.9


def test_een_echt_leeggetrokken_potje_blijft_zichtbaar(tmp_path, monkeypatch):
    """Gelezen en nul is een verlies, geen meetgat: dat mag de rem niet verbergen."""
    sleeves, _ = _snapshot(tmp_path, monkeypatch, {
        "yield_balances": {"aave-v3-arbitrum-usdc": 0.0}, "yield_onleesbaar": []})
    assert sleeves["yield_core"] == 0.0


# ── De NAV-opvraag ───────────────────────────────────────────────────────────

def test_nav_noemt_een_rpc_storing_een_fout_en_geen_nul(monkeypatch):
    monkeypatch.setattr(yo, "_eth_call", _kapot)
    potjes = nav._rente_en_kas()
    assert {p["sleutel"] for p in potjes} == {"veilig", "treasury_kas"}
    assert all(p["status"] == "fout" and p["waarde_usd"] is None for p in potjes)


def test_nav_telt_alle_saldi_op_als_de_keten_leesbaar_is(monkeypatch):
    monkeypatch.setattr("utils.verliesbewaking._saldi_onchain",
                        lambda p: ({"aave": 2514.9, "fluid": 10.0}, 3.5))
    potjes = {p["sleutel"]: p for p in nav._rente_en_kas()}
    assert potjes["veilig"]["waarde_usd"] == 2524.9 and potjes["veilig"]["status"] == "ok"
    assert potjes["treasury_kas"]["waarde_usd"] == 3.5


# ── Blind = niets plannen (A1-audit 29-12: 69 bestelde opnames uit de dip-koper) ─

def _draai_run(tmp_path, monkeypatch, aave):
    monkeypatch.chdir(tmp_path)
    agent = _agent(monkeypatch, aave)
    agent.get_hl_snapshot = MagicMock(return_value={"balance": 34.3, "free_margin": 34.3})
    agent.get_yield_opportunities = MagicMock(return_value=[])
    agent._compute_target_allocation = MagicMock(return_value={})
    agent._get_sleeve_allocation = MagicMock(return_value={"total": 224.09, "withdrawable": 31.16})
    agent._get_harvest_state = MagicMock(return_value={})
    agent._load_proposals = MagicMock(return_value=[])
    agent._deploy_geblokkeerd = MagicMock(return_value=False)
    gelijk = MagicMock(side_effect=lambda *a: a[-1] if isinstance(a[-1], list) else a[1])
    agent._check_rebalance_needed = gelijk
    agent._switch_en_diversificatie = MagicMock(side_effect=lambda o, y, p: (p, [], []))
    agent._check_hl_excess = MagicMock(side_effect=lambda hl, p, o: p)
    agent.generate_proposals = MagicMock(return_value=[])
    agent._upsert_proposals = MagicMock(return_value=[])
    agent._check_sleeve_funding = MagicMock(side_effect=lambda s, g, hl, p: (p, []))
    agent._check_sleeve_rebalance = MagicMock(side_effect=lambda s, g, p: (p, []))
    for naam in ("_execute_fund_sleeve", "_execute_sleeve_rebalance", "execute_approved_proposals"):
        setattr(agent, naam, MagicMock(side_effect=lambda p: p))
    for naam in ("_check_funding_harvest", "_monitor_funding_harvest", "_save_proposals", "_send_telegram"):
        setattr(agent, naam, MagicMock())
    agent.run()
    return [m.called for m in (agent._check_sleeve_rebalance, agent._check_sleeve_funding,
                               agent._check_hl_excess, agent.generate_proposals)]


def test_onleesbaar_rentesaldo_plant_geen_enkele_beweging(tmp_path, monkeypatch):
    monkeypatch.setattr(te, "get_arb_usdc_balance", lambda a: 5.0)
    assert _draai_run(tmp_path, monkeypatch, _kapot) == [False] * 4
    assert json.loads((tmp_path / "treasury_state.json").read_text())["yield_onleesbaar"]


def test_leesbaar_saldo_plant_gewoon_door(tmp_path, monkeypatch):
    monkeypatch.setattr(te, "get_arb_usdc_balance", lambda a: 5.0)
    assert _draai_run(tmp_path, monkeypatch, lambda w: 2514.9) == [True] * 4


def test_onleesbare_wallet_telt_ook_als_blind(tmp_path, monkeypatch):
    monkeypatch.setattr(te, "get_arb_usdc_balance", lambda a: 0.0)
    monkeypatch.setattr(te, "lees_arb_usdc_saldo", _kapot)
    assert _draai_run(tmp_path, monkeypatch, lambda w: 2514.9) == [False] * 4


def test_hl_overschot_beweegt_niet_op_een_onleesbaar_saldo(monkeypatch):
    monkeypatch.setattr("utils.verliesbewaking._saldi_onchain", _kapot)
    agent = _agent(monkeypatch, _kapot)
    agent._compute_target_allocation = MagicMock(side_effect=AssertionError("mag niet rekenen"))
    assert agent._check_hl_excess({"balance": 900.0, "free_margin": 900.0}, [], []) == []


# ── Verzonden is verzonden, ook als het antwoord wegvalt ─────────────────────

def _zend(monkeypatch, fout, bekend):
    def rpc(method, params):
        if method == "eth_sendRawTransaction":
            raise RuntimeError(fout)
        if method == "eth_getTransactionByHash":
            return {"hash": params[0]} if bekend else None
        return "0x1"
    monkeypatch.setattr(te, "_rpc", rpc)
    monkeypatch.setattr(te.time, "sleep", lambda s: None)
    return te._send_tx("0x" + "1" * 40, "0x", "0x" + "2" * 64, 21000)


@pytest.mark.parametrize("fout,bekend", [("already known", False), ("nonce too low", True)])
def test_al_verzonden_transactie_geeft_zijn_hash(monkeypatch, fout, bekend):
    h = _zend(monkeypatch, fout, bekend)
    assert h.startswith("0x") and len(h) == 66


def test_niet_verzonden_transactie_blijft_een_fout(monkeypatch):
    with pytest.raises(RuntimeError, match="insufficient funds"):
        _zend(monkeypatch, "insufficient funds", False)


def test_alleen_code_3_is_een_revert():
    assert te._is_revert("{'code': 3, 'message': 'x'}")
    assert not te._is_revert("{'code': 30, 'message': 'timeout'}")


def test_lege_protocolconfig_is_blind_en_niet_leeg(monkeypatch):
    agent = _agent(monkeypatch, lambda w: 2514.9)
    agent._load_protocol_config = MagicMock(return_value=[])
    assert agent._get_yield_balances() == {} and agent._is_blind()
    agent._compute_target_allocation = MagicMock(side_effect=AssertionError("mag niet rekenen"))
    assert agent._check_hl_excess({"balance": 900.0, "free_margin": 900.0}, [], []) == []


def test_h2_rekent_een_gat_in_kalenderdagen():
    """1% in tien dagen is ~44%/jr; als één dag geteld zou het ~3.700% zijn."""
    from utils import kpi
    dag = lambda d, v: {"date": d, "ts": d + "T00:05:00+00:00", "sleeves": {"yield_core": v}}  # noqa: E731
    kosten = {"2026-12-%02d" % i: 0.5 for i in range(1, 12)}
    r = kpi.bereken([dag("2026-12-01", 1000.0), dag("2026-12-11", 1010.0)], [], {}, kosten, {}, {}, {}, "2026-12-11")
    assert r["h2"]["rendement_jaar_pct"] == pytest.approx((1.01 ** 36.5 - 1) * 100, abs=0.1)
