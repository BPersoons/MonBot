"""Check 19: een verlopen handelssleutel meldt wat er geraakt is, en zeurt niet twee keer per dag.

Werkronde 15-12: sinds 11-12 ging er elke 12 uur "URGENT" uit, zonder te zeggen dat alleen het
crypto-been, de funding-oogst en de gepauzeerde handelsbot met deze sleutel tekenen.
"""
from datetime import datetime, timedelta

import pytest

import agents.swarm_monitor as sm


@pytest.fixture
def monitor(monkeypatch):
    m = object.__new__(sm.SwarmMonitor)
    m._sent_alerts = {}
    m.berichten = []
    m._send_telegram = lambda t: (m.berichten.append(t), True)[1]
    monkeypatch.setattr(sm, "_telegram_token", lambda: "x")
    monkeypatch.setattr(sm, "_telegram_chat_id", lambda: "x")
    m.nu = datetime(2026, 12, 15, 12, 0)
    return m


def _oud(m, dagen):
    m._get_api_key_created_at = lambda: m.nu - timedelta(days=dagen)


def test_verlopen_meldt_hooguit_een_keer_per_week(monitor):
    _oud(monitor, 184)
    for uur in range(0, 7 * 24, 1):
        monitor._check_api_key_expiry(monitor.nu + timedelta(hours=uur))
    assert len(monitor.berichten) == 1
    monitor._check_api_key_expiry(monitor.nu + timedelta(days=7))
    assert len(monitor.berichten) == 2


def test_vlak_voor_het_verlopen_blijft_het_dagelijks(monitor):
    _oud(monitor, 176)
    for uur in (0, 12, 24):
        monitor._check_api_key_expiry(monitor.nu + timedelta(hours=uur))
    assert len(monitor.berichten) == 2


def test_de_dag_van_verlopen_meldt_meteen_ook_na_een_voorwaarschuwing(monitor):
    _oud(monitor, 179)
    monitor._check_api_key_expiry(monitor.nu)
    monitor._check_api_key_expiry(monitor.nu + timedelta(days=1))
    assert len(monitor.berichten) == 2
    assert "VERLOPEN" in monitor.berichten[1]


def test_bericht_zegt_wat_geraakt_is_en_is_geldige_markdown(monitor):
    _oud(monitor, 184)
    monitor._check_api_key_expiry(monitor.nu)
    t = monitor.berichten[0]
    assert "BTC/ETH" in t and "funding-oogst" in t and "dip-koper" in t
    buiten_code = "".join(t.split("`")[::2])
    assert "_" not in buiten_code and buiten_code.count("*") % 2 == 0


def test_mislukte_melding_zwijgt_geen_week(monitor):
    _oud(monitor, 184)
    monitor._send_telegram = lambda t: False
    monitor._check_api_key_expiry(monitor.nu)
    monitor._send_telegram = lambda t: (monitor.berichten.append(t), True)[1]
    monitor._check_api_key_expiry(monitor.nu + timedelta(hours=13))
    assert len(monitor.berichten) == 1


@pytest.mark.parametrize("met_tijdzone", [False, True])
def test_werkt_na_een_herstart(monitor, tmp_path, met_tijdzone):
    """Audit 15-12 (V1): laden maakt de stempel tijdzone-bewust; de check trok er een naieve tijd
    vanaf en crashte bij elke ronde, dus blijvende stilte na een deploy."""
    from datetime import timezone
    monitor.nu = datetime.now(timezone.utc) if met_tijdzone else datetime.now(timezone.utc).replace(tzinfo=None)
    naief = monitor.nu.replace(tzinfo=None)
    monitor._get_api_key_created_at = lambda: naief - timedelta(days=184)
    monitor.ALERT_STATE_FILE = str(tmp_path / "staat.json")
    monitor._check_api_key_expiry(monitor.nu)
    monitor._save_alert_state()

    monitor._sent_alerts = {}
    monitor._load_alert_state()
    assert "api_key_expiry_urgent" in monitor._sent_alerts, "toets is leeg als laden niets oplevert"
    monitor._check_api_key_expiry(monitor.nu + timedelta(days=1))
    assert len(monitor.berichten) == 1
    monitor._check_api_key_expiry(monitor.nu + timedelta(days=8))
    assert len(monitor.berichten) == 2
