"""
TreasuryAgent — capital efficiency monitor.

Runs every 60 cycles (~1 hour). Responsibilities:
- Track idle USDC on Hyperliquid (free margin not used by open trades)
- Fetch live APY from Aave v3, Morpho, Compound on Arbitrum via DeFiLlama
- Generate human-reviewable proposals: "bridge $X to Aave @ Y% APY"
- Send Telegram alert for new proposals
- Save state to treasury_state.json for dashboard

NO automatic execution — all proposals require human approval.
Bridge path: HL → Arbitrum (native HL bridge) → Aave v3 Arbitrum.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

logger = logging.getLogger("TreasuryAgent")


def _telegram_token() -> str:
    v = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if not v:
        try:
            from utils.gcp_secrets import get_secret
            v = get_secret("TELEGRAM_BOT_TOKEN") or ""
        except Exception:
            pass
    return v


def _telegram_chat_id() -> str:
    v = os.getenv("TELEGRAM_CHAT_ID", "")
    if not v:
        try:
            from utils.gcp_secrets import get_secret
            v = get_secret("TELEGRAM_CHAT_ID") or ""
        except Exception:
            pass
    return v


# DeFiLlama pool filters: (project, chain, symbol, label, risk_tier, min_tvl_usd)
# risk_tier: "stable" | "medium" | "exposure"
# min_tvl_usd: filters out dust pools so we always hit the main pool
_TRACKED = [
    # ── Tier 1: Pure stablecoins — smart contract risk only ───────────────────
    ("aave-v3",     "Arbitrum", "USDC",  "Aave v3 · Arbitrum · USDC",          "stable"),
    ("aave-v3",     "Arbitrum", "USDT",  "Aave v3 · Arbitrum · USDT",          "stable"),
    ("morpho-blue", "Arbitrum", "USDC",  "Morpho · Arbitrum · USDC",           "stable"),
    ("fluid-lending", "Arbitrum", "USDC", "Fluid · fUSDC · Arbitrum",          "stable"),
    ("compound-v3",   "Arbitrum", "USDC",  "Compound v3 · Arbitrum · USDC",       "stable"),
    ("gains-network", "Arbitrum", "USDC",  "Gains Network · gUSDC · Arbitrum",  "stable"),
    ("aave-v3",       "Ethereum", "USDC",  "Aave v3 · Ethereum · USDC",          "stable"),
    ("aave-v3",     "Ethereum", "USDT",  "Aave v3 · Ethereum · USDT",          "stable"),
    ("spark",       "Ethereum", "USDS",  "Spark · Ethereum · USDS (MakerDAO)", "stable"),
    ("spark",       "Ethereum", "DAI",   "Spark · Ethereum · DAI",             "stable"),
    # ── Tier 2: Delta-neutral — funding rate mechanism, higher yield ──────────
    ("ethena-usde", "Ethereum", "SUSDE", "Ethena · sUSDe (delta-neutraal)",    "medium"),
    ("curve-dex",   "Ethereum", "crvUSD","Curve · crvUSD",                     "medium"),
    # ── Tier 3: Price exposure — only relevant if you already hold the asset ──
    ("lido",        "Ethereum", "stETH", "Lido · stETH (ETH staking)",         "exposure"),
    ("aave-v3",     "Ethereum", "WBTC",  "Aave v3 · Ethereum · WBTC lending",  "exposure"),
]

# Minimum TVL per risk tier — uniform standard so all protocols compete on equal footing.
# Add a new _TRACKED entry without worrying about the threshold; it derives from the tier.
_MIN_TVL_BY_TIER = {
    "stable":   5_000_000,   # $5M — any reputable stable protocol is liquid enough
    "medium":  10_000_000,   # $10M — extra buffer for delta-neutral / less-known pools
    "exposure": 50_000_000,  # $50M — price-risk instruments require deeper liquidity
}

# Thresholds (deployment)
_YIELD_SWITCH_MIN_SPREAD = 1.5   # % APY improvement needed to trigger an automatic yield switch
_YIELD_SWITCH_MIN_USD    = 100   # minimum deployed balance worth switching (gas cost break-even)


# Statussen waarin een DEPLOY_YIELD geld onderweg heeft (zelfde set als de in-flight-checks).
_DEPLOY_ONDERWEG = {"APPROVED", "WITHDRAWING", "NEEDS_MANUAL_WITHDRAWAL", "BRIDGED"}
# Een switch is onderweg zodra hij APPROVED is: de executor pakt hem dezelfde ronde op.
_SWITCH_ONDERWEG = {"APPROVED", "SWITCHING"}
# Een rebalance trekt aan dezelfde Aave-positie en daarna aan hetzelfde wallet-saldo als
# een switch of deploy; ze kunnen elkaars USDC claimen (A1-audit 2026-09-16, V6).
_REBALANCE_ONDERWEG = {"APPROVED", "REBALANCING", "BRIDGE_BACK_NEEDED", "BRIDGING_TO_HL"}
# FUND_TRADING telt (nog) NIET als onderweg. Dat hoort wel — flows.ONDERWEG_TYPES doet het
# al — maar de A1-audit van 2026-09-16 wees uit dat blokkeren zonder tijdsgrens kasbeheer
# permanent kan bevriezen: de TTL-opruiming van stale PENDING draait juist alleen als er
# géén blokkade is. Komt terug mét een leeftijdsgrens (zie docs/audits/2026-09-16-zes-bevindingen.md).


def _yield_beweging_onderweg(proposals) -> bool:
    """True als kasbeheer al geld naar of tussen rendementsprotocollen onderweg heeft.

    De cap per protocol ziet dat geld niet, dus nooit een tweede beweging ernaast
    (A1-audit kasbeheer-fixes ronde 2 + hertoets). Eén definitie voor alle aanmaakplekken:
    generate in run/run_fast, HL-overschot, switch en diversificatie.
    """
    return any(
        (p.get("type") == "DEPLOY_YIELD" and p.get("status") in _DEPLOY_ONDERWEG)
        or (p.get("type") == "YIELD_SWITCH" and p.get("status") in _SWITCH_ONDERWEG)
        or (p.get("type") == "REBALANCE" and p.get("status") in _REBALANCE_ONDERWEG)
        for p in proposals
    )


def _max_aandeel_per_protocol() -> tuple:
    """(max aandeel van het rendementspotje per niet-benchmark-protocol, benchmark-id).

    Uit config/experimenten.json (één bron voor drempels). A2-audit 2026-09-15: zonder
    cap zou een switch naar Fluid op 68% van de dagen 100% van het potje verplaatsen,
    zonder dat iemand dat besloot. Onleesbaar register -> 0,65, niet "geen cap": bij
    twijfel de risicoverlagende kant.
    """
    try:
        with open("config/experimenten.json", encoding="utf-8") as f:
            reg = json.load(f)
        frac = float(reg["globaal"]["max_aandeel_per_rendementsprotocol"])
        bench = (reg.get("benchmark") or {}).get("id") or "aave-v3-arbitrum-usdc"
        if 0.0 < frac <= 1.0:
            return frac, bench
    except Exception as e:
        logger.warning(f"TreasuryAgent: protocol-cap niet uit register te lezen ({e}) — 0,65")
    return 0.65, "aave-v3-arbitrum-usdc"

# Thresholds
_IDLE_DEPLOY_PCT       = 0.60   # free margin > 60% of HL balance → consider deploying
_IDLE_TARGET_PCT       = 0.35   # after deployment: keep 35% of HL balance as buffer
_MIN_DEPLOY_USD        = 100    # minimum worth bridging
_MIN_APY               = 3.0    # minimum APY to bother recommending
_PROPOSAL_TTL_H        = 6      # hours before refreshing a PENDING proposal
_REBALANCE_TRIGGER_PCT = 0.25   # HL free margin < 25% of total capital → rebalance
_REBALANCE_MIN_USD     = 50     # minimum Aave balance worth reclaiming
_HL_EXCESS_MIN_USD     = 100    # minimum HL excess worth withdrawing to yield

# Yield diversification thresholds
_MAX_SINGLE_CONCENTRATION = 80.0   # % above which auto-diversification triggers
_DIVERSIFY_TARGET_PCT     = 65.0   # target max % for source protocol after diversification
_DIVERSIFY_MIN_TOTAL_USD  = 150.0  # min total yield before diversifying (gas efficiency)
_DIVERSIFY_COOLDOWN_H     = 12     # hours between diversification proposals


class TreasuryAgent:
    def __init__(self, exchange_client=None, db_client=None):
        self.exchange_client = exchange_client
        self.db_client = db_client
        try:
            from utils.treasury_allocation import AllocationOptimizer
            self._optimizer = AllocationOptimizer()
        except Exception as e:
            logger.warning(f"TreasuryAgent: AllocationOptimizer init failed ({e}) — will use rule-based fallback")
            self._optimizer = None

    # ── HL snapshot ───────────────────────────────────────────────────────────

    def get_hl_snapshot(self) -> dict:
        if not self.exchange_client:
            return {"error": "no exchange client", "balance": 0, "free_margin": 0, "idle_pct": 0}
        try:
            balance  = self.exchange_client.get_balance()
            free     = self.exchange_client.get_free_margin()
            deployed = max(0.0, balance - free)
            idle_pct = free / balance * 100 if balance > 0 else 0.0
            return {
                "balance":         round(balance,  2),
                "free_margin":     round(free,     2),
                "deployed_margin": round(deployed, 2),
                "idle_pct":        round(idle_pct, 1),
            }
        except Exception as e:
            logger.error(f"HL snapshot failed: {e}")
            return {"error": str(e), "balance": 0, "free_margin": 0, "idle_pct": 0}

    def _get_sleeve_allocation(self) -> dict:
        """Read-only saldo van de Thematic Exposure Sleeve's APARTE wallet (0xBd6c).
        Valt buiten total_portfolio (fysiek gescheiden wallet, telt niet mee in de
        trade/yield-split) maar wordt apart gerapporteerd voor de meta-allocator
        (G2 FUND_SLEEVE) + monitoring. Gebruikt publieke HL info-calls: alleen het
        adres nodig, geen key/auth."""
        try:
            from utils.gcp_secrets import get_secret
            addr = get_secret("HL_THEMATIC_WALLET_ADDRESS")
            if not addr:
                return {}
            # Verse, ongeauthenticeerde ccxt-client: publieke info-calls hebben geen
            # key nodig, en de main-wallet's signing_client geeft voor de xyz
            # builder-dex ten onrechte $0 terug (state-interferentie). Gecachet.
            client = getattr(self, "_sleeve_read_client", None)
            if client is None:
                import ccxt
                client = ccxt.hyperliquid()
                self._sleeve_read_client = client

            spot = 0.0
            s = client.publicPostInfo({"type": "spotClearinghouseState", "user": addr})
            for b in s.get("balances", []) or []:
                if b.get("coin") == "USDC":
                    spot = float(b.get("total", 0) or 0)

            def _dex(dex: str) -> tuple[float, float]:
                body = {"type": "clearinghouseState", "user": addr}
                if dex:
                    body["dex"] = dex
                r = client.publicPostInfo(body)
                ms = r.get("marginSummary", {}) or {}
                return (float(ms.get("accountValue", 0) or 0), float(r.get("withdrawable", 0) or 0))

            main_perp, _ = _dex("")
            xyz, xyz_withdrawable = _dex("xyz")
            return {
                "wallet":           addr,
                "spot_usdc":        round(spot, 2),
                "main_perp_usd":    round(main_perp, 2),
                "xyz_dex_usd":      round(xyz, 2),
                # withdrawable = idle collateral (niet vastgezet onder open posities);
                # G3 pull-back trekt alleen dit + spot terug, nooit positie-marge.
                "xyz_withdrawable": round(xyz_withdrawable, 2),
                "withdrawable_total": round(spot + xyz_withdrawable, 2),
                "total":            round(spot + main_perp + xyz, 2),
            }
        except Exception as e:
            logger.warning(f"Sleeve allocation read failed: {e}")
            return {}

    # ── Thematic Exposure Sleeve funding (G2 meta-allocator) ──────────────────
    def _master_signing_client(self):
        """ccxt-client met de MASTER-key (HL_VAULT_PRIVATE_KEY → 0x92D4) — nodig voor
        user-signed sendAsset. De default exchange_client tekent met de AGENT-key
        (0xe18f), die HL geen fondsen laat verplaatsen. Gecachet."""
        client = getattr(self, "_master_client", None)
        if client is not None:
            return client
        from utils.gcp_secrets import get_secret
        from utils.exchange_client import HyperliquidExchange
        addr = get_secret("HL_VAULT_ADDRESS")
        key = get_secret("HL_VAULT_PRIVATE_KEY")
        if not (addr and key):
            return None
        ex = HyperliquidExchange(testnet=False, wallet_address=addr, private_key=key)
        self._master_client = ex.signing_client
        return self._master_client

    @staticmethod
    def _send_asset(client, dest: str, amount: float, src_dex: str, dst_dex: str) -> bool:
        """Generieke HL sendAsset (HIP-3), zelf-gesigned met de mainnet EIP-712 domain
        (ccxt's helper hardcodet de testnet-chainId → HL weigert). `client` moet de
        eigenaar-key van het bron-account houden (self-custody of master).
        Cross-account MOET via spot (`src_dex="spot"`); within-account kan tussen
        dexes (bv. 'xyz'→'spot'). Returns True bij status ok."""
        token = None
        meta = client.publicPostInfo({"type": "spotMeta"})
        for t in meta.get("tokens", []) or []:
            if (t.get("name") or "").upper() == "USDC":
                token = f"USDC:{t.get('tokenId')}"
                break
        if not token:
            raise RuntimeError("USDC token-id niet gevonden")
        nonce = client.milliseconds()
        str_amt = client.number_to_string(amount)
        message = {
            "hyperliquidChain": "Mainnet", "destination": dest,
            "sourceDex": src_dex, "destinationDex": dst_dex, "token": token,
            "amount": str_amt, "fromSubAccount": "", "nonce": nonce,
        }
        types = {"HyperliquidTransaction:SendAsset": [
            {"name": "hyperliquidChain", "type": "string"}, {"name": "destination", "type": "string"},
            {"name": "sourceDex", "type": "string"}, {"name": "destinationDex", "type": "string"},
            {"name": "token", "type": "string"}, {"name": "amount", "type": "string"},
            {"name": "fromSubAccount", "type": "string"}, {"name": "nonce", "type": "uint64"}]}
        domain = {"chainId": 42161, "name": "HyperliquidSignTransaction",
                  "verifyingContract": "0x0000000000000000000000000000000000000000", "version": "1"}
        sig = client.sign_message(client.eth_encode_structured_data(domain, types, message), client.privateKey)
        req = {"action": {"type": "sendAsset", "signatureChainId": "0xa4b1",
                          "hyperliquidChain": "Mainnet", "destination": dest,
                          "sourceDex": src_dex, "destinationDex": dst_dex, "token": token,
                          "amount": str_amt, "fromSubAccount": "", "nonce": nonce},
               "nonce": nonce, "signature": sig}
        resp = client.private_post_exchange(req)
        return isinstance(resp, dict) and resp.get("status") == "ok"

    def _master_send_usdc(self, dest: str, amount: float) -> bool:
        """FUND_SLEEVE: master(0x92D4) spot → sleeve spot (cross-account, through spot)."""
        client = self._master_signing_client()
        if client is None:
            raise RuntimeError("geen master signing client (HL_VAULT_* niet gezet)")
        return self._send_asset(client, dest, amount, "spot", "spot")

    def _sleeve_signing_client(self):
        """ccxt-client met de SLEEVE-key (HL_THEMATIC_PRIVATE_KEY → 0xBd6c, self-custody)
        — nodig om G3 pull-backs (sleeve → master) te tekenen. Gecachet."""
        client = getattr(self, "_sleeve_client", None)
        if client is not None:
            return client
        from utils.gcp_secrets import get_secret
        from utils.exchange_client import HyperliquidExchange
        addr = get_secret("HL_THEMATIC_WALLET_ADDRESS")
        key = get_secret("HL_THEMATIC_PRIVATE_KEY")
        if not (addr and key):
            return None
        ex = HyperliquidExchange(testnet=False, wallet_address=addr, private_key=key)
        self._sleeve_client = ex.signing_client
        return self._sleeve_client

    def _sleeve_send_to_master(self, amount: float) -> bool:
        """G3 pull-back: verplaats `amount` van de sleeve terug naar de master.
        Twee hops met de SLEEVE-key: (1) xyz→spot binnen de sleeve (indien spot te
        laag), (2) sleeve spot → master spot (cross-account, through spot)."""
        from utils.gcp_secrets import get_secret
        client = self._sleeve_signing_client()
        master = get_secret("HL_VAULT_ADDRESS")
        sleeve = get_secret("HL_THEMATIC_WALLET_ADDRESS")
        if client is None or not master or not sleeve:
            raise RuntimeError("sleeve signing client / adressen ontbreken")

        # Huidige sleeve-spot bepalen; vul aan vanuit xyz als het tekort schiet.
        spot = 0.0
        s = client.publicPostInfo({"type": "spotClearinghouseState", "user": sleeve})
        for b in s.get("balances", []) or []:
            if b.get("coin") == "USDC":
                spot = float(b.get("total", 0) or 0)
        if spot < amount:
            need = round(amount - spot + 0.01, 2)
            if not self._send_asset(client, sleeve, need, "xyz", "spot"):
                raise RuntimeError("xyz→spot hop mislukt")
            time.sleep(2)
        return self._send_asset(client, master, amount, "spot", "spot")

    def _check_sleeve_funding(self, sleeve_alloc: dict, grand_total: float,
                              hl: dict, all_proposals: list) -> tuple[list, list]:
        """Genereer een FUND_SLEEVE-proposal als de sleeve onder de trigger zakt.
        Returns (all_proposals, notif_texts) — caller stuurt Telegram NA _save_proposals."""
        notifs: list[str] = []
        cfg = self._load_allocation_config()
        if not cfg.get("sleeve_funding_enabled", True) or not sleeve_alloc:
            return all_proposals, notifs

        target = round(min(cfg.get("sleeve_cap_usd", 500),
                           grand_total * cfg.get("sleeve_target_pct", 10) / 100.0), 2)
        current = round(float(sleeve_alloc.get("total", 0.0)), 2)
        trigger = target * cfg.get("sleeve_trigger_frac", 0.60)
        if target <= 0 or current >= trigger:
            return all_proposals, notifs

        # Geen stapeling: één FUND_SLEEVE tegelijk.
        if any(p.get("type") == "FUND_SLEEVE" and p.get("status") in {"PENDING", "APPROVED"}
               for p in all_proposals):
            return all_proposals, notifs
        # Cooldown t.o.v. de laatste geslaagde top-up.
        cooldown_s = cfg.get("sleeve_cooldown_h", 24) * 3600
        last_done = max([self._parse_ts(p.get("created_at", "")) for p in all_proposals
                         if p.get("type") == "FUND_SLEEVE" and p.get("status") == "DEPLOYED"], default=0)
        if last_done and (time.time() - last_done) < cooldown_s:
            return all_proposals, notifs

        # Bron-guard: HL-main free margin mag nooit onder de buffer zakken.
        buffer = cfg.get("min_hl_buffer_usd", 200)
        available = max(0.0, hl.get("free_margin", 0.0) - buffer)
        topup = round(min(target - current, cfg.get("sleeve_topup_cap_usd", 150), available), 2)
        if topup < 10:  # onder HL min-notional / niet de moeite
            return all_proposals, notifs

        first_done = cfg.get("sleeve_first_topup_approved", False)
        status = "APPROVED" if first_done else "PENDING"
        pid = f"TRSL_{int(time.time())}"
        all_proposals.append({
            "id": pid, "type": "FUND_SLEEVE", "status": status,
            "amount_usd": topup, "destination": sleeve_alloc.get("wallet"),
            "sleeve_target_usd": target, "sleeve_current_usd": current,
            "created_at": datetime.utcnow().isoformat(),
            "reason": f"sleeve ${current:.0f} < trigger ${trigger:.0f} (doel ${target:.0f})",
        })
        if status == "PENDING":
            notifs.append(
                f"🟡 *FUND_SLEEVE voorstel* `{pid}`\n"
                f"Thematic sleeve ${current:.0f} → doel ${target:.0f}. Top-up ${topup:.0f} "
                f"van HL-main naar de sleeve-wallet.\n"
                f"Eerste funding vereist goedkeuring: `/approve {pid}` of `/reject {pid}`.")
        else:
            notifs.append(
                f"🟢 *FUND_SLEEVE (auto)* `{pid}`\nTop-up ${topup:.0f} → thematic sleeve "
                f"(${current:.0f}→~${current + topup:.0f}, doel ${target:.0f}).")
        return all_proposals, notifs

    def _execute_fund_sleeve(self, all_proposals: list) -> list:
        """Voer APPROVED FUND_SLEEVE-proposals uit: sendAsset master→sleeve. De
        sleeve's eigen G0-sweep verplaatst het daarna spot→xyz."""
        for i, p in enumerate(all_proposals):
            if p.get("type") != "FUND_SLEEVE" or p.get("status") != "APPROVED":
                continue
            amt = round(float(p.get("amount_usd", 0) or 0), 2)
            dest = p.get("destination")
            if amt < 10 or not dest:
                p["status"] = "FAILED"; p["error"] = "ongeldig bedrag/bestemming"
                continue
            try:
                ok = self._master_send_usdc(dest, amt)
            except Exception as e:
                p["status"] = "FAILED"; p["error"] = str(e)[:200]
                self._send_telegram(f"🔴 FUND_SLEEVE `{p.get('id')}` mislukt: {e}")
                continue
            if ok:
                p["status"] = "DEPLOYED"; p["deployed_at"] = datetime.utcnow().isoformat()
                self._set_alloc_flag("sleeve_first_topup_approved", True)  # volgende top-ups auto
                self._send_telegram(
                    f"✅ FUND_SLEEVE `{p.get('id')}`: ${amt:.0f} → thematic sleeve. "
                    f"Sweep naar de xyz-dex volgt automatisch in de sleeve-cyclus.")
            else:
                p["status"] = "FAILED"; p["error"] = "sendAsset gaf geen ok"
        return all_proposals

    def _check_sleeve_rebalance(self, sleeve_alloc: dict, grand_total: float,
                                all_proposals: list) -> tuple[list, list]:
        """G3: trek OVERSCHOT uit de sleeve terug naar de main-pool wanneer de sleeve
        boven z'n band uitkomt (winst of krimpend portfolio) of boven de harde cap.
        Trekt alleen IDLE kapitaal terug (withdrawable + spot), nooit positie-marge.
        Auto (de-risking richting) maar met Telegram-notificatie. Returns (props, notifs)."""
        notifs: list[str] = []
        cfg = self._load_allocation_config()
        if not cfg.get("sleeve_rebalance_enabled", True) or not sleeve_alloc:
            return all_proposals, notifs

        target = round(min(cfg.get("sleeve_cap_usd", 500),
                           grand_total * cfg.get("sleeve_target_pct", 10) / 100.0), 2)
        current = round(float(sleeve_alloc.get("total", 0.0)), 2)
        cap = cfg.get("sleeve_cap_usd", 500)
        upper = target * cfg.get("sleeve_rebalance_frac", 1.40)
        if current <= upper and current <= cap:
            return all_proposals, notifs  # binnen band

        # Geen stapeling / niet tegelijk met een funding-actie.
        if any(p.get("type") in {"SLEEVE_REBALANCE", "FUND_SLEEVE"} and p.get("status") in {"PENDING", "APPROVED"}
               for p in all_proposals):
            return all_proposals, notifs
        cooldown_s = cfg.get("sleeve_cooldown_h", 24) * 3600
        last_done = max([self._parse_ts(p.get("created_at", "")) for p in all_proposals
                         if p.get("type") == "SLEEVE_REBALANCE" and p.get("status") == "DEPLOYED"], default=0)
        if last_done and (time.time() - last_done) < cooldown_s:
            return all_proposals, notifs

        # Trek terug tot target, maar alleen wat idle/withdrawable is.
        excess = current - target
        idle = float(sleeve_alloc.get("withdrawable_total", 0.0))
        pull = round(min(excess, idle), 2)
        if pull < 10:  # niet de moeite / kapitaal zit vast onder posities
            return all_proposals, notifs

        pid = f"TRSR_{int(time.time())}"
        all_proposals.append({
            "id": pid, "type": "SLEEVE_REBALANCE", "status": "APPROVED",
            "amount_usd": pull, "sleeve_target_usd": target, "sleeve_current_usd": current,
            "created_at": datetime.utcnow().isoformat(),
            "reason": f"sleeve ${current:.0f} > band ${max(upper, cap):.0f} (doel ${target:.0f}) — trek ${pull:.0f} terug",
        })
        notifs.append(
            f"🔵 *SLEEVE_REBALANCE (auto)* `{pid}`\nThematic sleeve ${current:.0f} boven band "
            f"(doel ${target:.0f}). Trek ${pull:.0f} idle-kapitaal terug naar de main-pool.")
        return all_proposals, notifs

    def _execute_sleeve_rebalance(self, all_proposals: list) -> list:
        """Voer APPROVED SLEEVE_REBALANCE uit: sleeve → master (xyz→spot→master)."""
        for i, p in enumerate(all_proposals):
            if p.get("type") != "SLEEVE_REBALANCE" or p.get("status") != "APPROVED":
                continue
            amt = round(float(p.get("amount_usd", 0) or 0), 2)
            if amt < 10:
                p["status"] = "FAILED"; p["error"] = "ongeldig bedrag"
                continue
            try:
                ok = self._sleeve_send_to_master(amt)
            except Exception as e:
                p["status"] = "FAILED"; p["error"] = str(e)[:200]
                self._send_telegram(f"🔴 SLEEVE_REBALANCE `{p.get('id')}` mislukt: {e}")
                continue
            if ok:
                p["status"] = "DEPLOYED"; p["deployed_at"] = datetime.utcnow().isoformat()
                self._send_telegram(
                    f"✅ SLEEVE_REBALANCE `{p.get('id')}`: ${amt:.0f} teruggetrokken uit de "
                    f"thematic sleeve naar de main-pool.")
            else:
                p["status"] = "FAILED"; p["error"] = "sendAsset gaf geen ok"
        return all_proposals

    # ── Protocol config ───────────────────────────────────────────────────────

    def _load_protocol_config(self) -> list[dict]:
        try:
            with open("config/treasury_protocols.json") as f:
                return json.load(f).get("protocols", [])
        except Exception:
            return []

    # ── Cached opportunities ──────────────────────────────────────────────────

    def _load_cached_opportunities(self) -> list[dict]:
        try:
            with open("treasury_state.json") as f:
                return json.load(f).get("opportunities", [])
        except Exception:
            return []

    # ── Allocation config ─────────────────────────────────────────────────────

    def _load_allocation_config(self) -> dict:
        defaults = {
            "target_trade_pct":      30,
            "rebalance_drift_pct":   10,
            "min_hl_buffer_usd":    200,
            "adapt_to_performance": True,
            "perf_lookback_trades":  30,
            "perf_high_wr_threshold": 45,
            "perf_high_wr_boost_pp":  10,
            "perf_low_wr_threshold":  30,
            "perf_low_wr_reduce_pp":  10,
            # ── Thematic Exposure Sleeve funding (G2 meta-allocator) ──
            "sleeve_funding_enabled":     True,
            "sleeve_target_pct":          10,     # % van grand_total (incl. sleeve)
            "sleeve_cap_usd":            500,      # harde $-cap, ongeacht %
            "sleeve_trigger_frac":       0.60,     # bijvullen als sleeve < frac*target
            "sleeve_topup_cap_usd":      150,      # max per top-up
            "sleeve_cooldown_h":          24,      # min uren tussen top-ups
            "sleeve_first_topup_approved": False,  # 1e top-up vereist Telegram-approval; daarna auto
            "sleeve_rebalance_enabled":   True,    # G3: overschot terugtrekken naar main
            "sleeve_rebalance_frac":      1.40,    # pull-back als sleeve > frac*target (symmetrisch met trigger 0.60)
        }
        try:
            with open("config/treasury_allocation.json") as f:
                defaults.update(json.load(f))
        except Exception:
            pass
        return defaults

    def _set_alloc_flag(self, key: str, value) -> None:
        """Persisteer één sleutel in config/treasury_allocation.json (volume-mounted).
        In-place write (geen rename) — zie de bind-mount-pitfall in CLAUDE.md."""
        try:
            try:
                with open("config/treasury_allocation.json") as f:
                    data = json.load(f)
            except Exception:
                data = {}
            data[key] = value
            with open("config/treasury_allocation.json", "w") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.error(f"_set_alloc_flag({key}) failed: {e}")

    # Below this many closed trades, WR swings too hard per single close to
    # trust for a capital-allocation decision (e.g. at n=8, one trade closing
    # either way moves WR by 12.5pp — enough to cross the 45%/30% thresholds
    # below and flip effective_pct). Discovered 2026-07-19: trade_log.json's
    # 436->6 data loss (2026-07-17, see CLAUDE.md bind-mount pitfall) left
    # only 6-8 usable closed trades, and _compute_target_allocation's WR
    # boost/reduction was flipping on nearly every trade close — HL<->Aave
    # rebalances firing minutes apart for the same money, pure gas/friction
    # waste. Old floor was 5, which didn't fix this since the incident-thinned
    # log was almost always right at 5-8. 20 is still below the lookback=30
    # target but requires enough fresh post-incident trades to mean something.
    _MIN_WR_SAMPLE = 20

    def _get_recent_wr(self, lookback: int = 30) -> float | None:
        """Win rate of last N closed trades. Returns None if insufficient data
        (see _MIN_WR_SAMPLE) — callers must treat None as "don't adapt", not 0."""
        try:
            with open("trade_log.json") as f:
                raw = json.load(f)
            trades = list(raw.values()) if isinstance(raw, dict) else raw
            closed = [
                t for t in trades
                if t.get("status") == "CLOSED"
                and t.get("pnl") is not None
                and not (t.get("id", "")).startswith("RECOVERED_")
                # Potje- en oogstregels zijn geen handelsbot-trades; meetellen gaf de
                # WR-boost een route om REBALANCE te wekken (A1-audit 2026-09-17).
                and not (t.get("harvest") or t.get("thematic_exposure"))
            ]
            closed.sort(key=lambda t: t.get("exit_time") or t.get("updated_at") or "")
            recent = closed[-lookback:]
            if len(recent) < self._MIN_WR_SAMPLE:
                return None
            wins = sum(1 for t in recent if (t.get("pnl") or 0) > 0)
            return wins / len(recent) * 100
        except Exception:
            return None

    def _read_current_regime(self) -> str:
        """Read last detected market regime from market_regime.json (written by ResearchAgent)."""
        try:
            with open("market_regime.json") as f:
                return json.load(f).get("regime", "NEUTRAL")
        except Exception:
            return "NEUTRAL"

    def _compute_target_allocation(self, total_portfolio: float) -> dict:
        """
        Returns target HL (trading) vs yield allocation.
        Base: target_trade_pct from config.
        Adapts: strong WR → boost trading %, weak WR → reduce it.
        Adapts: RANGING market → reduce HL target by regime_adj_pp (floor: min_trade_pct).
        When RANGING the market isn't trading — capital earns more in yield than sitting idle.
        """
        cfg = self._load_allocation_config()
        base_pct = cfg["target_trade_pct"]
        effective_pct = base_pct
        reason_parts = [f"basis {base_pct}% trading"]

        if cfg.get("adapt_to_performance"):
            wr = self._get_recent_wr(cfg.get("perf_lookback_trades", 30))
            if wr is not None:
                high_thr = cfg.get("perf_high_wr_threshold", 45)
                low_thr  = cfg.get("perf_low_wr_threshold",  30)
                if wr >= high_thr:
                    boost        = cfg.get("perf_high_wr_boost_pp", 10)
                    effective_pct = min(effective_pct + boost, 60)
                    reason_parts.append(f"WR={wr:.0f}% > {high_thr}% → +{boost}pp boost")
                elif wr < low_thr:
                    reduce       = cfg.get("perf_low_wr_reduce_pp", 10)
                    effective_pct = max(effective_pct - reduce, 10)
                    reason_parts.append(f"WR={wr:.0f}% < {low_thr}% → -{reduce}pp reductie")
                else:
                    reason_parts.append(f"WR={wr:.0f}% (neutraal)")

        if cfg.get("adapt_to_regime", True):
            regime = self._read_current_regime()
            regime_adjs = cfg.get("regime_adj_pp", {"RANGING": -10, "VOLATILE": 0, "TRENDING_BULL": 0, "TRENDING_BEAR": 0})
            adj = regime_adjs.get(regime, 0)
            if adj != 0:
                min_pct = cfg.get("min_trade_pct", 15)
                effective_pct = max(effective_pct + adj, min_pct)
                reason_parts.append(f"regime={regime} → {'+' if adj > 0 else ''}{adj}pp")

        target_trade = round(max(
            total_portfolio * effective_pct / 100,
            cfg.get("min_hl_buffer_usd", 200),
        ), 2)
        target_yield = round(max(total_portfolio - target_trade, 0), 2)

        return {
            "target_trade_usd":    target_trade,
            "target_yield_usd":    target_yield,
            "effective_trade_pct": effective_pct,
            "reason":              " | ".join(reason_parts),
        }

    # ── Yield opportunities ───────────────────────────────────────────────────

    def get_yield_opportunities(self) -> list[dict]:
        """Fetch live APY from DeFiLlama, enriched with protocol config (automated flag, addresses)."""
        try:
            req = urllib.request.Request(
                "https://yields.llama.fi/pools",
                headers={"User-Agent": "AgentTrader/1.0"},
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                pools = json.loads(resp.read()).get("data", [])
        except Exception as e:
            logger.warning(f"DeFiLlama fetch failed: {e}")
            return []

        protocol_configs = self._load_protocol_config()

        results = []
        for project, chain, sym, label, risk_tier in _TRACKED:
            min_tvl = _MIN_TVL_BY_TIER.get(risk_tier, 5_000_000)
            matches = [
                p for p in pools
                if (p.get("project") or "").lower() == project
                and (p.get("chain")   or "").lower() == chain.lower()
                and sym.lower() in (p.get("symbol") or "").lower()
                and (p.get("tvlUsd") or 0) >= min_tvl
            ]
            if not matches:
                continue
            best_pool = max(matches, key=lambda p: p.get("tvlUsd") or 0)
            apy       = round(best_pool.get("apy") or 0, 2)
            pool_id   = best_pool.get("pool", "")

            # Match to protocol config — by pool_id first, then project+chain
            cfg = next((
                c for c in protocol_configs
                if (c.get("defillama_pool_id") and c["defillama_pool_id"] == pool_id)
                or (
                    c.get("defillama_project", "").lower() == project
                    and c.get("defillama_chain", "").lower() == chain.lower()
                    and not c.get("defillama_pool_id")  # don't match specific-pool configs generically
                )
            ), None)

            automated = bool(cfg and cfg.get("automated") and (
                cfg.get("pool_address") or cfg.get("vault_address") or cfg.get("comet_address")
            ))

            results.append({
                "label":           label,
                "project":         project,
                "chain":           chain,
                "risk_tier":       risk_tier,
                "apy":             apy,
                "apy_base":        round(best_pool.get("apyBase")   or 0, 2),
                "apy_reward":      round(best_pool.get("apyReward") or 0, 2),
                "tvl_usd":         int(best_pool.get("tvlUsd") or 0),
                "pool_id":         pool_id,
                "automated":       automated,
                "protocol_config": cfg,
            })

        results.sort(key=lambda x: -x["apy"])

        # On-chain APY verification — updates 'apy' for Aave; must run before risk model
        try:
            from utils.treasury_yield_oracle import enrich_with_onchain_apy
            results = enrich_with_onchain_apy(results)
        except Exception as e:
            logger.debug(f"TreasuryAgent: YieldOracle enrichment failed: {e}")

        # Risk scoring — uses corrected 'apy' field; re-sorts by risk_adjusted_apy
        try:
            from utils.treasury_risk import enrich_opportunities
            results = enrich_opportunities(results)
        except Exception as e:
            logger.warning(f"TreasuryAgent: risk enrichment failed (falling back to raw APY sort): {e}")

        return results

    # ── Smart allocation ──────────────────────────────────────────────────────

    def _pick_best_protocol(self, opportunities: list[dict]) -> tuple[dict | None, bool]:
        """
        Returns (best_opportunity, is_automated).

        Priority:
          1. Automated Arbitrum — ranked by risk-adjusted APY (no bridge, instant, low gas)
          2. Automated any chain — only if raw APY meets threshold, ranked by risk-adjusted APY
          3. Non-automated Arbitrum — informational only (requires manual steps but same chain)
          4. Never recommend non-Arbitrum non-automated protocols (Ethereum bridge = extra risk + UX)
        """
        _rank = lambda o: o.get("risk_adjusted_apy") or o.get("apy", 0)
        # Liquidity guard: epoch-based vaults (immediate_withdraw=false, e.g. Gains
        # gUSDC) are never an automated deposit destination — capital deposited there
        # cannot be auto-withdrawn, which blocks diversification and HL rebalancing.
        _liquid = lambda o: bool((o.get("protocol_config") or {}).get("immediate_withdraw", True))

        # 1. Best automated protocol on Arbitrum — ranked by risk-adjusted APY
        automated_arb = [o for o in opportunities if o.get("automated") and o["chain"].lower() == "arbitrum" and _liquid(o)]
        if automated_arb:
            return max(automated_arb, key=_rank), True

        # 2. Automated elsewhere, but only if APY justifies the cross-chain complexity
        automated_any = [o for o in opportunities if o.get("automated") and o["apy"] >= _MIN_APY and _liquid(o)]
        if automated_any:
            return max(automated_any, key=_rank), True

        # 3. Non-automated Arbitrum — at least it's the same chain (vault address needed)
        manual_arb = [
            o for o in opportunities
            if not o.get("automated") and o["chain"].lower() == "arbitrum" and o["apy"] >= _MIN_APY
        ]
        if manual_arb:
            return max(manual_arb, key=_rank), False

        # 4. No good option on Arbitrum — nothing to recommend
        return None, False

    # ── Proposals ─────────────────────────────────────────────────────────────

    def _strikte_yield_saldi(self):
        """{protocol_id: USDC} rechtstreeks on-chain, of None als één uitlezing faalt.

        Voor de cap per protocol. `_get_yield_balances` geeft 0.0 bij een RPC-fout, en
        dan laat de cap een onleesbaar protocol weer tot 65% vollopen (A1-audit
        kasbeheer-fixes). Onleesbaar = geen kapitaalbeweging naar een niet-benchmark.
        """
        try:
            from utils.verliesbewaking import _saldi_onchain
            saldi, _wallet = _saldi_onchain(self._load_protocol_config())
            return saldi
        except Exception as e:
            logger.warning(f"TreasuryAgent: strikte saldi niet te lezen ({e}) — geen gecapte beweging")
            return None

    def _switch_en_diversificatie(self, opportunities: list, yield_balances: dict,
                                  all_proposals: list):
        """Switch- en diversificatiecheck, achter dezelfde rem als de deploys.

        A1-audit kasbeheer-fixes: faalt de storting in de bestemming steeds, dan nam een
        switch elke 6 uur opnieuw 65% van het resterende Aave-saldo op en bleef dat geld
        op de hot wallet staan. Eén plek, zodat run() en run_fast() niet uiteenlopen.
        """
        if self._deploy_geblokkeerd(all_proposals):
            return all_proposals, [], []

        # Beslissen doen we op de STRIKTE saldi. In het milde dict telt een ontbrekend of
        # onleesbaar protocol precies als nul, en dat is in een som en een percentage niet te
        # onderscheiden van "leeg". Gemeten in de audit van 19-09: een onleesbaar Aave-saldo
        # gaf een goedgekeurde switch die $305 uit een ander protocol zou trekken, op een
        # concentratie die niet bestond.
        strikt = self._strikte_yield_saldi()
        if strikt is None:
            logger.warning("TreasuryAgent: saldi onleesbaar — geen switch of diversificatie deze ronde")
            return all_proposals, [], []
        gemist = set(yield_balances) - set(strikt)
        if gemist:
            logger.warning(
                "TreasuryAgent: strikte en milde saldi lopen uiteen (%s) — geen beweging deze ronde",
                ", ".join(sorted(gemist)))
            return all_proposals, [], []

        all_proposals, switch_notifs = self._check_yield_switch(opportunities, strikt, all_proposals)
        all_proposals, diversify_notifs = self._check_yield_diversification(
            opportunities, strikt, all_proposals)
        return all_proposals, switch_notifs, diversify_notifs

    _DEPLOY_MAX_FOUTEN_24U = 2

    def _deploy_geblokkeerd(self, all_proposals: list) -> bool:
        """True na herhaald mislukte deploys: dan geen nieuwe deploy-voorstellen.

        A2-audit 2026-09-15: een mislukte deposit laat de USDC op de wallet staan, en de
        volgende fast-pass maakte meteen een nieuwe DEPLOY_YIELD naar dezelfde
        bestemming — elke 5 cycli gas, zonder einde. Na twee fouten in 24 uur is dit
        handwerk, geen herhaling.
        """
        grens = time.time() - 24 * 3600
        fouten = [
            p for p in all_proposals
            if p.get("type") in ("DEPLOY_YIELD", "YIELD_SWITCH") and p.get("status") == "FAILED"
            and self._parse_ts(p.get("updated_at") or p.get("created_at") or "") > grens
        ]
        if len(fouten) < self._DEPLOY_MAX_FOUTEN_24U:
            return False
        nu = time.time()
        if nu - getattr(self, "_deploy_blok_gemeld", 0.0) > 24 * 3600:
            self._deploy_blok_gemeld = nu
            laatste = fouten[-1]
            self._send_telegram(
                f"⚠️ *Treasury: deploys gepauzeerd*\n"
                f"{len(fouten)} mislukte deploys/switches in 24u "
                f"(laatste `{laatste.get('id')}`: {str(laatste.get('error', ''))[:120]}).\n"
                f"Er worden geen nieuwe deploy-voorstellen gemaakt tot dit is uitgezocht; "
                f"USDC blijft op de treasury-wallet."
            )
        logger.warning(f"TreasuryAgent: deploys geblokkeerd — {len(fouten)} fouten in 24u")
        return True

    _REBALANCE_MAX_FOUTEN_24U = 2

    def _rebalance_geblokkeerd(self, all_proposals: list) -> bool:
        """True na herhaald mislukte rebalances: dan geen nieuwe REBALANCE-voorstellen.

        A1-audit 2026-09-17: een weigering die blijft (bv. te weinig gas op de hoofdwallet)
        gaf elke fast-pass een nieuw voorstel en twee meldingen — ~24 per uur. Telt elke
        FAILED REBALANCE, met of zonder opname. Eén mislukte rebalance mét opname blokkeert
        hier nog niets; die meldt Check 25 (gestrand geld), en automatisch herstel is M3 (c).
        De rem gaat weer open 24 uur na de OUDSTE van de fouten in het venster.
        """
        grens = time.time() - 24 * 3600
        fouten = [
            p for p in all_proposals
            if p.get("type") == "REBALANCE" and p.get("status") == "FAILED"
            and self._parse_ts(p.get("updated_at") or p.get("created_at") or "") > grens
        ]
        if len(fouten) < self._REBALANCE_MAX_FOUTEN_24U:
            return False
        nu = time.time()
        if nu - getattr(self, "_rebalance_blok_gemeld", 0.0) > 24 * 3600:
            self._rebalance_blok_gemeld = nu
            laatste = fouten[-1]
            self._send_telegram(
                f"⚠️ *Treasury: rebalances gepauzeerd*\n"
                f"{len(fouten)} mislukte rebalances in 24u "
                f"(laatste `{laatste.get('id')}`: {str(laatste.get('error', ''))[:120]}).\n"
                f"Er komen geen nieuwe rebalance-voorstellen zolang er in de laatste 24u "
                f"{self._REBALANCE_MAX_FOUTEN_24U} of meer mislukten."
            )
        logger.warning(f"TreasuryAgent: rebalances geblokkeerd — {len(fouten)} fouten in 24u")
        return True

    @staticmethod
    def _begrens_allocaties(allocations: list, opportunities: list,
                            yield_balances: dict, to_yield: float,
                            alles_naar_benchmark: bool = False) -> list:
        """Cap per protocol op NIEUW geld (A2-audit 2026-09-15).

        Wat een niet-benchmark-protocol boven het maximale aandeel van het potje zou
        tillen, gaat naar de benchmark (Aave). Staat de benchmark niet als automatische
        opportunity klaar, dan blijft dat deel op de wallet: liever geen deploy dan
        een ongecapte.
        """
        cap_frac, bench_id = _max_aandeel_per_protocol()
        totaal_na = sum(float(v or 0) for v in yield_balances.values()) + float(to_yield or 0)
        bench_opp = next((o for o in opportunities
                          if (o.get("protocol_config") or {}).get("id") == bench_id
                          and o.get("automated")), None)
        uit: list = []
        naar_bench = 0.0
        for a in allocations:
            pid = a.get("protocol_id", "")
            bedrag = float(a.get("amount_usd") or 0)
            if pid == bench_id:
                uit.append(dict(a))
                continue
            al_gepland = sum(float(x["amount_usd"]) for x in uit if x.get("protocol_id") == pid)
            ruimte = (0.0 if alles_naar_benchmark else
                      cap_frac * totaal_na - float(yield_balances.get(pid, 0) or 0) - al_gepland)
            toegestaan = max(0.0, min(bedrag, ruimte))
            if toegestaan < _MIN_DEPLOY_USD:
                toegestaan = 0.0
            if toegestaan > 0:
                b = dict(a)
                b["amount_usd"] = round(toegestaan, 2)
                if toegestaan < bedrag:
                    b["gecapt_op_aandeel"] = cap_frac
                uit.append(b)
            if bench_opp is not None:
                naar_bench += bedrag - toegestaan
            elif bedrag > toegestaan:
                logger.warning(
                    f"TreasuryAgent: ${bedrag - toegestaan:.0f} voor {pid} boven de cap "
                    f"({cap_frac:.0%}) en geen benchmark beschikbaar — blijft op de wallet"
                )
        if naar_bench >= 1.0 and bench_opp is not None:
            bestaande = next((x for x in uit if x.get("protocol_id") == bench_id), None)
            if bestaande:
                bestaande["amount_usd"] = round(float(bestaande["amount_usd"]) + naar_bench, 2)
            else:
                uit.append({
                    "protocol_id":       bench_id,
                    "protocol_config":   bench_opp.get("protocol_config"),
                    "tranche":           "liquidity_reserve",
                    "amount_usd":        round(naar_bench, 2),
                    "apy":               bench_opp.get("apy", 0),
                    "risk_adjusted_apy": bench_opp.get("risk_adjusted_apy", bench_opp.get("apy", 0)),
                    "rationale":         f"Cap per protocol ({cap_frac:.0%}): rest naar de benchmark",
                })
        return uit

    def generate_proposals(
        self,
        hl: dict,
        opportunities: list[dict],
        treasury_usdc: float = 0,
        aave_balance: float | None = None,
        yield_balances: dict | None = None,
    ) -> list[dict]:
        """
        Portfolio-aware allocation: splits treasury USDC between HL top-up and yield.
        Uses AllocationOptimizer (LLM) to distribute yield capital across tranches;
        falls back to rule-based single-protocol if LLM is unavailable.

        Returns:
          - N × DEPLOY_YIELD proposals (one per allocated tranche)
          - 0–1 × FUND_TRADING proposal (manual HL bridge reminder)
        """
        from utils.treasury_executor import get_total_yield_balance as _get_total_yield, _TREASURY_WALLET

        hl_balance = hl.get("balance", 0)
        # Total deployed yield across ALL automated protocols — not just Aave. Counting
        # only aave_balance undersizes total_portfolio (and the target allocation) once
        # capital sits in Morpho/Gains. Prefer the explicit yield_balances passed by run();
        # fall back to aave_balance for back-compat, then to an on-chain total fetch.
        if yield_balances:
            total_yield = round(sum(yield_balances.values()), 2)
        elif aave_balance is not None:
            total_yield = aave_balance
        else:
            try:
                total_yield = _get_total_yield(_TREASURY_WALLET)
            except Exception:
                total_yield = 0.0

        total_portfolio = round(hl_balance + total_yield + treasury_usdc, 2)
        if total_portfolio < _MIN_DEPLOY_USD or not opportunities:
            return []

        # Target allocation — performance-adaptive
        target      = self._compute_target_allocation(total_portfolio)
        target_trade = target["target_trade_usd"]
        trade_pct    = target["effective_trade_pct"]
        yield_pct    = 100 - trade_pct

        # Split treasury USDC: first top up HL to target, then rest to yield
        hl_deficit  = max(0, round(target_trade - hl_balance, 2))
        hl_topup    = round(min(hl_deficit, max(0, treasury_usdc - 50)), 2)  # keep $50 gas buffer
        to_yield    = round(treasury_usdc - hl_topup, 2)

        proposals: list[dict] = []
        now_str = datetime.utcnow().strftime("%Y%m%d_%H%M")

        # ── Proposal(s): DEPLOY_YIELD ─────────────────────────────────────────
        if to_yield >= _MIN_DEPLOY_USD:
            # AllocationOptimizer: LLM-based multi-protocol split (falls back to rule-based)
            allocations: list[dict] = []
            if self._optimizer:
                try:
                    allocations = self._optimizer.optimize(
                        to_yield, opportunities, yield_balances or {}
                    )
                except Exception as e:
                    logger.warning(f"TreasuryAgent: optimizer failed ({e}), falling back")

            if not allocations:
                # Final fallback: single-protocol rule-based
                best, executable = self._pick_best_protocol(opportunities)
                if best:
                    allocations = [{
                        "protocol_id":     (best.get("protocol_config") or {}).get("id", ""),
                        "protocol_config": best.get("protocol_config"),
                        "tranche":         (best.get("risk_score") or {}).get("tranche", "yield_core"),
                        "amount_usd":      to_yield,
                        "apy":             best["apy"],
                        "risk_adjusted_apy": best.get("risk_adjusted_apy", best["apy"]),
                        "rationale":       f"Rule-based: best risk-adjusted APY ({best['label']})",
                    }]

            # Cap met STRIKTE on-chain saldi, niet met de meegegeven yield_balances: run_fast
            # gaf die niet mee (cap werkte daar niet) en _get_yield_balances geeft 0.0 bij
            # een RPC-fout. Onleesbaar -> alles naar de benchmark (A1-audit kasbeheer-fixes).
            strikt = self._strikte_yield_saldi()
            if strikt is None:
                allocations = self._begrens_allocaties(
                    allocations, opportunities, {}, to_yield, alles_naar_benchmark=True)
            else:
                allocations = self._begrens_allocaties(allocations, opportunities, strikt, to_yield)

            hl_note = (
                f" HL top-up van ${hl_topup:.0f} ook aanbevolen (zie FUND_TRADING voorstel)."
                if hl_topup >= 50 else ""
            )

            for idx, alloc in enumerate(allocations):
                pid     = alloc.get("protocol_id", "")
                cfg     = alloc.get("protocol_config") or {}
                amt     = alloc["amount_usd"]
                apy     = alloc.get("apy", 0)
                monthly = round(amt * apy / 100 / 12, 2)
                yearly  = round(amt * apy / 100, 2)
                label   = cfg.get("label", pid)
                p_type  = cfg.get("type", "aave_v3")
                executable = bool(cfg and (cfg.get("pool_address") or cfg.get("vault_address")))

                proposals.append({
                    "id":                f"TRP_{now_str}_{idx}",
                    "type":              "DEPLOY_YIELD",
                    "status":            "APPROVED",
                    "auto_initiated":    True,
                    "source":            "treasury_wallet",
                    "title":             f"Deploy ${amt:.0f} → {label} @ {apy:.1f}% APY [{alloc.get('tranche','yield_core')}]",
                    "amount_usd":        amt,
                    "source_hl":         0,
                    "source_treasury":   amt,
                    "protocol":          label,
                    "protocol_id":       pid,
                    "protocol_type":     p_type,
                    "protocol_config":   cfg or None,
                    "chain":             "Arbitrum",
                    "apy":               apy,
                    "risk_adjusted_apy": alloc.get("risk_adjusted_apy", apy),
                    "tranche":           alloc.get("tranche", "yield_core"),
                    "projected_monthly": monthly,
                    "projected_yearly":  yearly,
                    "executable":        executable,
                    "allocation": {
                        "total_portfolio":      total_portfolio,
                        "target_trade_usd":     target_trade,
                        "target_trade_pct":     trade_pct,
                        "target_yield_pct":     yield_pct,
                        "hl_topup_recommended": hl_topup,
                        "target_reason":        target["reason"],
                        "optimizer_tranches":   len(allocations),
                    },
                    "rationale": (
                        f"Portfolio ${total_portfolio:.0f}: doel {trade_pct}% trading | {yield_pct}% yield. "
                        f"[{target['reason']}]. Tranche '{alloc.get('tranche','yield_core')}': "
                        f"${amt:.0f} → {label} @ {apy:.1f}% (risk-adj {alloc.get('risk_adjusted_apy', apy):.2f}%). "
                        f"Verwacht: ${monthly:.2f}/mnd.{hl_note} "
                        f"Optimizer: {alloc.get('rationale', '')}"
                    ),
                    "created_at":  datetime.utcnow().isoformat(),
                    "approved_at": datetime.utcnow().isoformat(),
                })

        # ── Proposal 2: FUND_TRADING — manual bridge to HL ───────────────────
        if hl_topup >= 50:
            proposals.append({
                "id":           f"TRF_{now_str}",
                "type":         "FUND_TRADING",
                "status":       "PENDING",
                "title":        f"Bridge ${hl_topup:.0f} → HL (trading kapitaal top-up)",
                "amount_usd":   hl_topup,
                "chain":        "Arbitrum",
                "apy":          0.0,
                "projected_monthly": 0.0,
                "projected_yearly":  0.0,
                "executable":   False,
                "allocation": {
                    "total_portfolio":  total_portfolio,
                    "current_hl":       hl_balance,
                    "target_trade_usd": target_trade,
                    "target_trade_pct": trade_pct,
                    "target_reason":    target["reason"],
                },
                "rationale": (
                    f"HL kapitaal: ${hl_balance:.0f} → doel ${target_trade:.0f} ({trade_pct}% van ${total_portfolio:.0f}). "
                    f"Meer HL-kapitaal = grotere Kelly-posities en hogere verwachte winst. "
                    f"{target['reason']}."
                ),
                "steps": [
                    "1. Ga naar app.hyperliquid.xyz → Transfer → Deposit to HL",
                    "2. Selecteer Arbitrum als source chain",
                    f"3. Stuur ${hl_topup:.0f} USDC van treasury wallet naar HL",
                    "4. Dit voorstel wordt automatisch afgesloten zodra HL-balans stijgt",
                ],
                "created_at": datetime.utcnow().isoformat(),
            })

        return proposals

    # ── Persistence ───────────────────────────────────────────────────────────

    def _load_proposals(self) -> list[dict]:
        try:
            with open("treasury_proposals.json") as f:
                return json.load(f)
        except Exception:
            return []

    def _save_proposals(self, proposals: list[dict]) -> None:
        try:
            with open("treasury_proposals.json", "w") as f:
                json.dump(proposals, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save proposals: {e}")

    def _upsert_proposals(self, new_proposals: list[dict]) -> list[dict]:
        """Merge new proposals with existing — replace stale PENDING ones."""
        existing = self._load_proposals()
        now_ts = datetime.utcnow().timestamp()

        # Keep APPROVED/REJECTED history; drop stale PENDING
        kept = [
            p for p in existing
            if p.get("status") != "PENDING"
            or (now_ts - self._parse_ts(p.get("created_at", ""))) < _PROPOSAL_TTL_H * 3600
        ]
        # Don't duplicate proposals that are still active (any in-flight status)
        active_statuses = {
            "PENDING", "APPROVED", "WITHDRAWING", "NEEDS_MANUAL_WITHDRAWAL",
            "BRIDGED", "REBALANCING", "MONITORING",
        }
        active_types = {p["type"] for p in kept if p.get("status") in active_statuses}
        added = [p for p in new_proposals if p["type"] not in active_types]
        merged = kept + added
        self._save_proposals(merged)
        return added  # return only the truly new ones

    @staticmethod
    def _parse_ts(v: str) -> float:
        """Epoch-seconden. Een tijd zonder zone is UTC (`utcnow().isoformat()`), niet lokale
        tijd: anders was het 24u-venster van de remmen buiten de VM 26 uur (A1-audit r2)."""
        try:
            t = datetime.fromisoformat(v.replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            return t.timestamp()
        except Exception:
            return 0.0

    # ── Telegram ─────────────────────────────────────────────────────────────

    def _send_telegram(self, text: str) -> None:
        token = _telegram_token()
        chat  = _telegram_chat_id()
        if not token or not chat:
            return
        try:
            import json as _j
            body = _j.dumps({
                "chat_id": chat, "text": text, "parse_mode": "Markdown",
            }).encode('utf-8')
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=body, method="POST",
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            with urllib.request.urlopen(req, timeout=10):
                pass
        except Exception as e:
            # Markdown die Telegram niet parseert kost anders de hele melding. Zelfde
            # terugval als sleeve_nav en thematic_exposure_lab (A1-audit 2026-09-16).
            logger.warning(f"Telegram send failed: {e} — opnieuw zonder opmaak")
            try:
                import json as _j
                body = _j.dumps({"chat_id": chat, "text": text}).encode('utf-8')
                req = urllib.request.Request(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    data=body, method="POST",
                    headers={"Content-Type": "application/json; charset=utf-8"},
                )
                with urllib.request.urlopen(req, timeout=10):
                    pass
            except Exception as e2:
                logger.error(f"Telegram send failed (ook zonder opmaak): {e2}")

    # ── Auto-rebalance ────────────────────────────────────────────────────────

    def _check_rebalance_needed(self, hl: dict, all_proposals: list) -> list:
        """
        If HL balance has drifted more than rebalance_drift_pct below the target trading
        allocation, auto-create a REBALANCE proposal to pull funds back from Aave.
        """
        from utils.treasury_executor import get_aave_balance, _TREASURY_WALLET

        hl_balance = hl.get("balance", 0)
        if hl_balance <= 0:
            return all_proposals

        aave_bal = get_aave_balance(_TREASURY_WALLET)
        if aave_bal < _REBALANCE_MIN_USD:
            return all_proposals

        total = round(hl_balance + aave_bal, 2)
        target = self._compute_target_allocation(total)
        target_trade = target["target_trade_usd"]
        cfg = self._load_allocation_config()
        drift_usd = total * cfg.get("rebalance_drift_pct", 10) / 100

        # Only trigger if HL is significantly below target (drift threshold)
        if hl_balance >= target_trade - drift_usd:
            return all_proposals

        # Skip if a rebalance is already in flight — dezelfde set als _yield_beweging_onderweg,
        # anders kon een rebalance die aan het bridgen was (BRIDGING_TO_HL) een TWEEDE
        # Aave-opname voor hetzelfde tekort toelaten (A1-audit 2026-09-16, bevinding 3).
        if any(p.get("type") == "REBALANCE" and p.get("status") in _REBALANCE_ONDERWEG
               for p in all_proposals):
            return all_proposals
        if self._rebalance_geblokkeerd(all_proposals):
            return all_proposals

        needed = min(round(target_trade - hl_balance, 2), aave_bal)
        if needed < _REBALANCE_MIN_USD:
            return all_proposals

        hl_pct = round(hl_balance / total * 100, 1)
        proposal = {
            "id":             f"TRR_{datetime.utcnow().strftime('%Y%m%d_%H%M')}",
            "type":           "REBALANCE",
            "status":         "APPROVED",
            "auto_initiated": True,
            "title":          f"Rebalance: ${needed:.0f} Aave → HL (target {target['effective_trade_pct']}%)",
            "amount_usd":     needed,
            "protocol":       "Aave v3 Arbitrum",
            "chain":          "Arbitrum",
            "apy":            0.0,
            "projected_monthly": 0.0,
            "projected_yearly":  0.0,
            "rationale": (
                f"HL is ${hl_balance:.0f} ({hl_pct}% van ${total:.0f}) — "
                f"doel is {target['effective_trade_pct']}% (${target_trade:.0f}). "
                f"[{target['reason']}]. "
                f"Terughalen ${needed:.0f} uit Aave om trading capaciteit te herstellen."
            ),
            "steps": [
                f"1. Automatisch: Aave withdraw ${needed:.0f} USDC → treasury wallet",
                f"2. Handmatig (~1 min): app.hyperliquid.xyz → Deposit → Arbitrum → ${needed:.0f} USDC",
            ],
            "created_at": datetime.utcnow().isoformat(),
        }
        all_proposals.append(proposal)
        logger.info(
            f"💰 Treasury: rebalance triggered — HL ${hl_balance:.0f} ({hl_pct}%) < target "
            f"${target_trade:.0f} ({target['effective_trade_pct']}%), reclaiming ${needed:.0f} from Aave"
        )
        self._send_telegram(
            f"⚠️ *Treasury: Automatische rebalance*\n"
            f"HL: ${hl_balance:.0f} ({hl_pct}%) — doel: {target['effective_trade_pct']}% (${target_trade:.0f})\n"
            f"[{target['reason']}]\n"
            f"Aave withdraw ${needed:.0f} wordt gestart."
        )
        return all_proposals

    def _conviction_reserved_usd(self) -> float:
        """USD op HL die geoormerkt is voor de Conviction Core, maar nog niet ingezet.

        De barbell (docs/CONVICTION_BARBELL_PLAN.md) parkeert het groei-been als idle
        spot-USDC op de master-wallet terwijl de wekelijkse DCA loopt. Dat geld is GEEN
        trading-marge: wegsweepen naar yield vecht met de DCA om dezelfde dollars, en
        terughalen uit Aave vergt een handmatige bridge-stap. Zonder deze uitzondering
        hebben twee allocators tegengestelde instructies over dezelfde wallet.

        Retourneert target_usd minus wat de sleeve al aanhoudt (UBTC/UETH), dus het
        bedrag krimpt vanzelf naar 0 naarmate de DCA vordert.
        """
        try:
            with open("config/conviction_core.json") as f:
                cfg = json.load(f)
        except Exception:
            return 0.0

        target = float(cfg.get("target_usd", 0) or 0)
        if target <= 0:
            return 0.0

        deployed = 0.0
        try:
            holdings = self.exchange_client.get_spot_holdings()
            for asset, coin in (("BTC", "UBTC"), ("ETH", "UETH")):
                qty = float(holdings.get(coin, 0.0) or 0.0)
                if qty > 0:
                    deployed += qty * float(self.exchange_client.get_spot_price(asset) or 0.0)
        except Exception as e:
            # Fail-safe: bij twijfel het VOLLEDIGE target reserveren (niet sweepen).
            logger.debug(f"conviction reserve: holdings onleesbaar ({e}) — volledig target gereserveerd")

        return round(max(0.0, target - deployed), 2)

    # ── HL excess → yield ─────────────────────────────────────────────────────

    def _is_blind(self) -> bool:
        """Kon de laatste saldo-ronde iets niet lezen? Dan is elk totaal te laag en elk doel
        dat daarvan is afgeleid fout: geen nieuwe bewegingen plannen. Tussen 23 en 29-12
        werd zo 69 keer $31 uit de dip-koper besteld op een vermogen van $258 i.p.v. $2.773;
        dat ging alleen niet door omdat Hyperliquid de opname weigerde."""
        blind = getattr(self, "_yield_onleesbaar", None) or []
        if blind:
            logger.warning("TreasuryAgent: saldi onleesbaar (%s) — geen nieuwe bewegingen",
                           ", ".join(map(str, blind)))
        return bool(blind)

    def _check_hl_excess(self, hl: dict, all_proposals: list, opportunities: list) -> list:
        """
        Symmetric to _check_rebalance_needed(): if HL is significantly above the target
        trading allocation, auto-create an approved DEPLOY_YIELD (source='hl') to move
        the excess to the best automated Arbitrum yield protocol.
        Safe: caps withdrawal at 90% of free margin so open positions are never touched.
        """
        hl_balance  = hl.get("balance", 0)
        free_margin = hl.get("free_margin", 0)
        if hl_balance <= 0 or free_margin <= 0:
            return all_proposals

        # Geen HL-overschot naast een lopende deploy of switch: de cap ziet geld onderweg
        # niet, en twee gecapte bewegingen zouden samen over de cap gaan.
        if _yield_beweging_onderweg(all_proposals):
            return all_proposals

        # Strikt: een onleesbaar saldo als nul maakt het HL-doel te laag en het overschot te groot.
        try:
            from utils.verliesbewaking import _saldi_onchain
            protocollen = self._load_protocol_config()
            if not protocollen:
                raise RuntimeError("protocolconfig leeg of onleesbaar")
            saldi, treasury_usdc = _saldi_onchain(protocollen)
            yield_bal = sum(saldi.values())
        except Exception as e:
            logger.warning(f"TreasuryAgent: saldi onleesbaar ({e}) — geen HL-overschot verplaatst")
            return all_proposals

        total = round(hl_balance + yield_bal + treasury_usdc, 2)
        if total <= 0:
            return all_proposals

        target       = self._compute_target_allocation(total)
        target_trade = target["target_trade_usd"]
        cfg          = self._load_allocation_config()
        drift_usd    = total * cfg.get("rebalance_drift_pct", 10) / 100

        if hl_balance <= target_trade + drift_usd:
            return all_proposals

        excess = round(hl_balance - target_trade, 2)

        # Nooit het groei-been van de barbell wegsweepen (zie _conviction_reserved_usd)
        reserved = self._conviction_reserved_usd()
        if reserved > 0:
            excess = round(excess - reserved, 2)
            if excess <= 0:
                logger.debug(
                    f"TreasuryAgent: HL-overschot volledig geoormerkt voor Conviction Core "
                    f"(${reserved:.0f}) — geen sweep"
                )
                return all_proposals

        # Never touch margin in use — cap at 90% of free margin
        safe_withdraw = round(min(excess, free_margin * 0.9), 2)
        if safe_withdraw < _HL_EXCESS_MIN_USD:
            return all_proposals

        best, is_automated = self._pick_best_protocol(opportunities or [])
        if not best or not is_automated:
            logger.debug("TreasuryAgent: HL excess detected but no automated protocol available — skipping")
            return all_proposals

        # Cap per protocol ook op HL-overschot (A1-audit kasbeheer-fixes). Past het niet
        # onder de cap, dan gaat het overschot naar de benchmark.
        cap_frac, bench_id = _max_aandeel_per_protocol()
        best_cfg_id = (best.get("protocol_config") or {}).get("id", "")
        if best_cfg_id != bench_id:
            strikt = self._strikte_yield_saldi()
            bench_opp = next((o for o in (opportunities or [])
                              if (o.get("protocol_config") or {}).get("id") == bench_id
                              and o.get("automated")), None)
            ruimte = (None if strikt is None else
                      cap_frac * (sum(float(v or 0) for v in strikt.values()) + safe_withdraw)
                      - float(strikt.get(best_cfg_id, 0) or 0))
            if ruimte is None or safe_withdraw > ruimte:
                if bench_opp is not None:
                    best = bench_opp
                elif ruimte is not None and ruimte >= _HL_EXCESS_MIN_USD:
                    safe_withdraw = round(ruimte, 2)
                else:
                    logger.info("TreasuryAgent: HL-overschot past niet onder de protocol-cap — geen sweep")
                    return all_proposals

        protocol_label = best["label"]
        # Uit protocol_config: een opportunity heeft geen top-level id/type. Vóór
        # 2026-09-15 viel dit dus altijd terug op aave_v3, welk protocol ook gekozen was.
        protocol_cfg   = best.get("protocol_config") or {}
        protocol_id    = protocol_cfg.get("id") or best.get("id", "aave-v3-arbitrum-usdc")
        protocol_type  = protocol_cfg.get("type") or best.get("type", "aave_v3")
        apy            = best["apy"]
        hl_pct         = round(hl_balance / total * 100, 1)
        monthly        = round(safe_withdraw * (apy / 100) / 12, 2)
        now_str        = datetime.utcnow().strftime("%Y%m%d_%H%M")

        proposal = {
            "id":                f"TRP_{now_str}_excess",
            "type":              "DEPLOY_YIELD",
            "status":            "APPROVED",
            "source":            "hl",
            "auto_initiated":    True,
            "title":             f"HL excess ${safe_withdraw:.0f} → {protocol_label} @ {apy:.1f}% APY",
            "amount_usd":        safe_withdraw,
            "source_hl":         safe_withdraw,
            "source_treasury":   0.0,
            "protocol":          protocol_label,
            "protocol_id":       protocol_id,
            "protocol_type":     protocol_type,
            "protocol_config":   protocol_cfg,
            "chain":             best.get("chain", "Arbitrum"),
            "apy":               apy,
            "projected_monthly": monthly,
            "projected_yearly":  round(safe_withdraw * (apy / 100), 2),
            "executable":        True,
            "rationale": (
                f"HL ${hl_balance:.0f} ({hl_pct}% van ${total:.0f}) — "
                f"doel {target['effective_trade_pct']}% (${target_trade:.0f}). "
                f"Excess ${excess:.0f}, vrij margin ${free_margin:.0f}. "
                f"Withdrawal ${safe_withdraw:.0f} → {protocol_label} @ {apy:.1f}% APY. "
                f"Verwacht: ${monthly:.2f}/mnd."
            ),
            "created_at":  datetime.utcnow().isoformat(),
            "approved_at": datetime.utcnow().isoformat(),
        }

        all_proposals.append(proposal)
        logger.info(
            f"💰 Treasury: HL excess — ${hl_balance:.0f} ({hl_pct}%) > target "
            f"${target_trade:.0f} ({target['effective_trade_pct']}%) — "
            f"auto-withdrawing ${safe_withdraw:.0f} to {protocol_label}"
        )
        self._send_telegram(
            f"💸 *Treasury: HL excess → yield*\n"
            f"HL: ${hl_balance:.0f} ({hl_pct}%) — doel: {target['effective_trade_pct']}% (${target_trade:.0f})\n"
            f"Withdrawing ${safe_withdraw:.0f} → {protocol_label} @ {apy:.1f}% APY\n"
            f"Verwacht: ${monthly:.2f}/mnd"
        )
        return all_proposals

    # ── Yield balance tracking ────────────────────────────────────────────────

    def _get_yield_balances(self) -> dict:
        """{protocol_id: saldo_usd} voor elk protocol dat geld KAN houden.

        Ook protocollen met `automated: false`. Die vlag zegt of er automatisch geld
        HEEN mag, niet of er geld LIGT. Tot 2026-09-19 sloeg deze lus ze over, en dus
        verdween geld uit het totaal zodra een protocol werd teruggezet op
        `automated: false` — precies wat er gebeurt bij het terugdraaien van Fluid
        (A2-audit 2026-09-15, bevinding 6). Gevolg: een valse drawdown, een verkeerde
        concentratie en een diversificatie die op lucht rekent.

        Een saldo dat we niet kúnnen lezen (onbekend type, RPC weg) telt niet stil als
        nul mee: het protocol blijft dan uit de dict en er gaat een waarschuwing in de log.
        `self._yield_onleesbaar` noemt ze, want voor wie alleen de dict leest is "ontbreekt"
        niet van "leeg" te onderscheiden: de dagsnapshot boekte zo zes dagen $0 (23-12).
        """
        self._yield_onleesbaar: list[str] = []
        # De strikte lezers: `get_aave_balance`/`get_erc4626_balance` geven 0.0 terug bij een
        # RPC-fout, en dat zou hier stil als "geen geld" tellen.
        from utils.treasury_executor import lees_aave_saldo, lees_erc4626_saldo, _TREASURY_WALLET
        balances: dict[str, float] = {}
        protocollen = self._load_protocol_config()
        if not protocollen:     # config onleesbaar geeft []; dat is geen "nergens geld"
            self._yield_onleesbaar.append("protocolconfig")
        for cfg in protocollen:
            pid   = cfg["id"]
            ptype = cfg.get("type", "")
            try:
                if ptype == "aave_v3":
                    balances[pid] = lees_aave_saldo(_TREASURY_WALLET)
                elif ptype == "erc4626":
                    vault = cfg.get("vault_address")
                    if not vault:
                        logger.warning(f"TreasuryAgent: {pid} heeft geen vault_address — saldo onbekend")
                        self._yield_onleesbaar.append(pid)
                        continue
                    balances[pid] = lees_erc4626_saldo(vault, _TREASURY_WALLET)
                elif cfg.get("vault_address") or cfg.get("receipt_token") or cfg.get("comet_address"):
                    # Wél een adres, maar geen leesroute voor dit type: dat is een storing.
                    logger.warning(
                        f"TreasuryAgent: saldo van {pid} (type {ptype or 'onbekend'}) niet te lezen — "
                        "telt NIET als nul mee"
                    )
                    self._yield_onleesbaar.append(pid)
                else:
                    # Bewust niet geconfigureerd (compound zonder comet_address): geen alarm,
                    # anders staat er elke ronde een waarschuwing over iets dat uit staat.
                    logger.debug(f"TreasuryAgent: {pid} heeft geen adres — overgeslagen")
            except Exception as e:
                logger.warning(f"TreasuryAgent: saldo van {pid} onleesbaar ({e}) — telt NIET als nul mee")
                self._yield_onleesbaar.append(pid)
        return balances

    def _check_yield_switch(
        self,
        opportunities: list,
        yield_balances: dict,
        all_proposals: list,
    ) -> tuple[list, list]:
        """
        Auto-create a YIELD_SWITCH proposal when a better automated Arbitrum protocol
        offers ≥ _YIELD_SWITCH_MIN_SPREAD % more APY than the currently deployed protocol.
        Only one switch runs at a time.
        """
        pending_notifs: list[str] = []

        # Niet naast een lopende switch of deploy (één tegelijk; cap ziet geld onderweg niet)
        if _yield_beweging_onderweg(all_proposals):
            return all_proposals, pending_notifs

        # Cooldown: skip if any switch was created within the last 6 hours (prevents restart spam)
        _SWITCH_COOLDOWN_H = 6
        cutoff = datetime.utcnow().timestamp() - _SWITCH_COOLDOWN_H * 3600
        recent = next(
            (p for p in all_proposals
             if p.get("type") == "YIELD_SWITCH"
             and self._parse_ts(p.get("created_at", "")) > cutoff),
            None,
        )
        if recent:
            logger.debug(
                f"TreasuryAgent: yield switch cooldown — last switch {recent['id']} "
                f"({recent.get('status')}) < {_SWITCH_COOLDOWN_H}h ago"
            )
            return all_proposals, pending_notifs

        # Risk-adjusted APY with raw fallback — the decision basis for switching.
        def _ra(o):
            return o.get("risk_adjusted_apy", o.get("apy", 0.0))

        # Candidate switch DESTINATIONS: automated Arbitrum protocols that we can also
        # withdraw from. Exclude immediate_withdraw=false (epoch-based, e.g. Gains gUSDC) —
        # switching INTO a one-way vault traps the capital (no auto-exit; it then blocks
        # diversification and HL rebalancing). Such protocols can still be funded by the
        # LLM allocator's opportunistic tranche (which is capped), just not by this blind switch.
        auto_arb = [
            o for o in opportunities
            if o.get("automated")
            and o.get("chain", "").lower() == "arbitrum"
            and (o.get("protocol_config") or {}).get("immediate_withdraw", True)
        ]
        if not auto_arb:
            return all_proposals, pending_notifs
        # Rank by RISK-ADJUSTED APY, not raw — consistent with _pick_best_protocol() and
        # _check_yield_diversification(). Ranking on raw APY alone consolidates everything
        # into the highest-headline-yield vault regardless of counterparty risk.
        best     = max(auto_arb, key=_ra)
        best_cfg = best.get("protocol_config") or {}
        best_id  = best_cfg.get("id", "")
        best_apy = best.get("apy", 0.0)   # raw — for display / projected yield
        best_ra  = _ra(best)              # risk-adjusted — for the switch decision

        # APY lookup tables for currently deployed protocols (raw for display, risk-adj for decision)
        apy_by_id = {
            (o.get("protocol_config") or {}).get("id", ""): o.get("apy", 0.0)
            for o in opportunities
            if o.get("protocol_config")
        }
        ra_by_id = {
            (o.get("protocol_config") or {}).get("id", ""): _ra(o)
            for o in opportunities
            if o.get("protocol_config")
        }

        protocol_cfgs = {c["id"]: c for c in self._load_protocol_config()}

        for pid, deployed_bal in yield_balances.items():
            if deployed_bal < _YIELD_SWITCH_MIN_USD:
                continue
            if pid == best_id:
                continue  # already in the best protocol
            if pid not in apy_by_id:
                # Protocol APY unknown (not in opportunities list) — skip rather than assume 0%
                logger.debug(f"TreasuryAgent: {pid} not in opportunities — skipping yield switch (APY unknown)")
                continue
            from_cfg = protocol_cfgs.get(pid, {})
            if not from_cfg.get("immediate_withdraw", True):
                logger.debug(f"TreasuryAgent: {pid} skipped as switch source — immediate_withdraw=false (epoch-based)")
                continue
            current_apy = apy_by_id[pid]
            if current_apy <= 0.0:
                # A deployed automated protocol with 0% APY almost always means the APY
                # read failed (DeFiLlama partial fetch / blocked on-chain call), not a real
                # 0% yield. Treat it as "unknown — don't move" to avoid a spurious switch.
                logger.debug(f"TreasuryAgent: {pid} reports {current_apy}% APY — skipping switch (assume stale read)")
                continue
            # Decide on RISK-ADJUSTED spread; display the raw spread (real extra yield).
            current_ra = ra_by_id.get(pid, current_apy)
            spread_ra  = best_ra - current_ra
            if spread_ra < _YIELD_SWITCH_MIN_SPREAD:
                continue
            spread = best_apy - current_apy
            # Cap per protocol: een switch naar een niet-benchmark-protocol mag dat
            # protocol niet boven het maximale aandeel van het potje tillen.
            switch_amt = float(deployed_bal)
            cap_frac, bench_id = _max_aandeel_per_protocol()
            if best_id != bench_id:
                strikt = self._strikte_yield_saldi()
                if strikt is None:
                    continue    # saldi onleesbaar: geen switch naar een niet-benchmark
                totaal_yield = sum(float(v or 0) for v in strikt.values())
                ruimte = cap_frac * totaal_yield - float(strikt.get(best_id, 0) or 0)
                switch_amt = min(switch_amt, ruimte)
                if switch_amt < _YIELD_SWITCH_MIN_USD:
                    logger.debug(
                        f"TreasuryAgent: switch naar {best_id} begrensd door cap "
                        f"({cap_frac:.0%}) — ruimte ${ruimte:.0f}"
                    )
                    continue
            gedeeltelijk = switch_amt < float(deployed_bal) * 0.99
            now_str    = datetime.utcnow().strftime("%Y%m%d_%H%M")
            monthly    = round(switch_amt * best_apy / 100 / 12, 2)
            yearly     = round(switch_amt * best_apy / 100, 2)
            extra_mth  = round(switch_amt * spread / 100 / 12, 2)
            extra_yr   = round(switch_amt * spread / 100, 2)

            proposal = {
                "id":                   f"TRS_{now_str}",
                "type":                 "YIELD_SWITCH",
                "status":               "APPROVED",
                "auto_initiated":       True,
                "title":                f"Yield switch: {from_cfg.get('label', pid)} → {best['label']} (+{spread:.1f}% APY)",
                "amount_usd":           round(deployed_bal, 2),
                "from_protocol":        from_cfg.get("label", pid),
                "from_protocol_type":   from_cfg.get("type", "aave_v3"),
                "from_protocol_config": from_cfg,
                "protocol":             best["label"],
                "protocol_id":          best_id,
                "protocol_type":        best_cfg.get("type", "aave_v3"),
                "protocol_config":      best_cfg,
                "chain":                best["chain"],
                "apy":                  best_apy,
                "from_apy":             current_apy,
                "apy_spread":           round(spread, 2),
                "apy_spread_risk_adj":  round(spread_ra, 2),
                "projected_monthly":    monthly,
                "projected_yearly":     yearly,
                "rationale": (
                    f"${deployed_bal:.0f} in {from_cfg.get('label', pid)} @ {current_apy:.1f}% APY. "
                    f"Beter: {best['label']} @ {best_apy:.1f}% (+{spread:.1f}%). "
                    f"Extra rendement: ${extra_mth:.2f}/mnd | ${extra_yr:.2f}/jaar."
                ),
                "created_at": datetime.utcnow().isoformat(),
            }
            if gedeeltelijk:
                # Executor neemt dan alleen dit deel op (ook vanuit Aave, sinds 2026-09-15).
                proposal["switch_amount_usd"] = round(switch_amt, 2)
                proposal["gecapt_op_aandeel"] = cap_frac
            all_proposals.append(proposal)
            logger.info(
                f"💱 Treasury: yield switch triggered — {from_cfg.get('label', pid)} "
                f"({current_apy:.1f}%) → {best['label']} ({best_apy:.1f}%) on ${deployed_bal:.0f}"
            )
            pending_notifs.append(
                f"💱 *Treasury: Yield switch*\n"
                f"${deployed_bal:.0f} uit {from_cfg.get('label', pid)} @ {current_apy:.1f}%\n"
                f"→ {best['label']} @ {best_apy:.1f}% (+{spread:.1f}%)\n"
                f"Extra: ${extra_mth:.2f}/mnd | ${extra_yr:.2f}/jaar"
            )
            break  # one switch at a time

        return all_proposals, pending_notifs

    def _check_yield_diversification(
        self,
        opportunities: list,
        yield_balances: dict,
        all_proposals: list,
    ) -> tuple[list, list]:
        """
        Auto-create a partial YIELD_SWITCH proposal when one protocol holds
        more than _MAX_SINGLE_CONCENTRATION % of total yield capital.
        Moves enough to bring the concentration down to _DIVERSIFY_TARGET_PCT.
        Uses switch_amount_usd for partial withdrawal (not full balance).
        """
        pending_notifs: list[str] = []

        total_yield = sum(yield_balances.values())
        if total_yield < _DIVERSIFY_MIN_TOTAL_USD:
            return all_proposals, pending_notifs

        # Niet naast een lopende switch (ook APY-gedreven) of deploy
        if _yield_beweging_onderweg(all_proposals):
            return all_proposals, pending_notifs

        # Cooldown: skip if a diversification proposal was created recently
        cutoff = datetime.utcnow().timestamp() - _DIVERSIFY_COOLDOWN_H * 3600
        recent = next(
            (p for p in all_proposals
             if p.get("type") == "YIELD_SWITCH"
             and p.get("diversification") is True
             and self._parse_ts(p.get("created_at", "")) > cutoff),
            None,
        )
        if recent:
            logger.debug(
                f"TreasuryAgent: diversification cooldown — last proposal {recent['id']} "
                f"({recent.get('status')}) < {_DIVERSIFY_COOLDOWN_H}h ago"
            )
            return all_proposals, pending_notifs

        # Find the most concentrated protocol
        overweight_pid = max(yield_balances, key=lambda pid: yield_balances[pid], default=None)
        if not overweight_pid:
            return all_proposals, pending_notifs
        overweight_bal = yield_balances[overweight_pid]
        overweight_pct = overweight_bal / total_yield * 100

        if overweight_pct <= _MAX_SINGLE_CONCENTRATION:
            return all_proposals, pending_notifs

        # Amount to move: bring source down to target concentration. Het doel mag nooit
        # boven de cap uit het register liggen — anders staan er twee drempels voor hetzelfde
        # (CLAUDE.md: drempels op één plek; audit 19-09, bevinding 13).
        cap_pct = _max_aandeel_per_protocol()[0] * 100
        doel_pct = min(_DIVERSIFY_TARGET_PCT, cap_pct)
        move_amount = overweight_bal - total_yield * doel_pct / 100
        if move_amount < 50.0:
            return all_proposals, pending_notifs

        # Best automated Arbitrum destination other than the overweight protocol.
        # Liquidity guard: exclude epoch-based vaults (immediate_withdraw=false,
        # e.g. Gains gUSDC) — diversifying INTO a one-way vault trades a
        # concentration problem for a trapped-capital problem.
        auto_arb = [
            o for o in opportunities
            if o.get("automated")
            and o.get("chain", "").lower() == "arbitrum"
            and (o.get("protocol_config") or {}).get("id", "") != overweight_pid
            and bool((o.get("protocol_config") or {}).get("immediate_withdraw", True))
        ]
        if not auto_arb:
            return all_proposals, pending_notifs
        best     = max(auto_arb, key=lambda o: o.get("risk_adjusted_apy", o.get("apy", 0)))
        best_cfg = best.get("protocol_config") or {}
        best_id  = best_cfg.get("id", "")
        best_apy = best.get("apy", 0.0)

        # Cap per protocol ook hier: diversificatie mag de bestemming niet boven het
        # maximale aandeel tillen (anders ruilt het de ene concentratie voor de andere).
        cap_frac, bench_id = _max_aandeel_per_protocol()
        if best_id != bench_id:
            strikt = self._strikte_yield_saldi()
            if strikt is None:
                return all_proposals, pending_notifs
            ruimte = (cap_frac * sum(float(v or 0) for v in strikt.values())
                      - float(strikt.get(best_id, 0) or 0))
            move_amount = min(move_amount, ruimte)
            if move_amount < 50.0:
                return all_proposals, pending_notifs

        protocol_cfgs = {c["id"]: c for c in self._load_protocol_config()}
        from_cfg      = protocol_cfgs.get(overweight_pid, {})
        if not from_cfg:
            logger.warning(f"TreasuryAgent: diversification skipped — no config for {overweight_pid}")
            return all_proposals, pending_notifs
        if not from_cfg.get("immediate_withdraw", True):
            # Source needs epoch-based withdrawal (e.g. Gains gUSDC) — we can't auto-move it.
            # Don't silently swallow this: surface a manual-action alert. The inert
            # informational proposal (no executor active set lists MANUAL_ACTION_REQUIRED)
            # also doubles as the diversification cooldown record, so this fires at most
            # once per _DIVERSIFY_COOLDOWN_H window rather than every fast cycle.
            logger.warning(
                f"TreasuryAgent: {overweight_pid} is {overweight_pct:.0f}% of yield but requires "
                f"epoch-based withdrawal (immediate_withdraw=false) — manual rebalance needed."
            )
            now_str = datetime.utcnow().strftime("%Y%m%d_%H%M")
            all_proposals.append({
                "id":              f"TRDM_{now_str}",
                "type":            "YIELD_SWITCH",
                "status":          "MANUAL_ACTION_REQUIRED",
                "diversification": True,
                "auto_initiated":  True,
                "title": (
                    f"Manual diversificatie nodig: {from_cfg.get('label', overweight_pid)} "
                    f"{overweight_pct:.0f}% van yield"
                ),
                "amount_usd":      round(overweight_bal, 2),
                "from_protocol":   from_cfg.get("label", overweight_pid),
                "rationale": (
                    f"{from_cfg.get('label', overweight_pid)} heeft {overweight_pct:.0f}% van yield "
                    f"(${overweight_bal:.0f} van ${total_yield:.0f}) maar ondersteunt geen directe "
                    f"withdrawal (epoch-based). Handmatige herverdeling vereist."
                ),
                "created_at": datetime.utcnow().isoformat(),
            })
            pending_notifs.append(
                f"⚠️ *Treasury: handmatige diversificatie*\n"
                f"{from_cfg.get('label', overweight_pid)} = {overweight_pct:.0f}% van yield "
                f"(${overweight_bal:.0f}/${total_yield:.0f})\n"
                f"Epoch-based protocol — kan niet automatisch verplaatst worden. "
                f"Withdraw handmatig om de concentratie te verlagen."
            )
            return all_proposals, pending_notifs

        now_str  = datetime.utcnow().strftime("%Y%m%d_%H%M")
        proposal = {
            "id":                   f"TRD_{now_str}",
            "type":                 "YIELD_SWITCH",
            "status":               "APPROVED",
            "auto_initiated":       True,
            "diversification":      True,
            "title": (
                f"Diversificatie: ${move_amount:.0f} uit "
                f"{from_cfg.get('label', overweight_pid)} → {best['label']}"
            ),
            "amount_usd":           round(overweight_bal, 2),
            "switch_amount_usd":    round(move_amount, 2),
            "from_protocol":        from_cfg.get("label", overweight_pid),
            "from_protocol_type":   from_cfg.get("type", "erc4626"),
            "from_protocol_config": from_cfg,
            "protocol":             best["label"],
            "protocol_id":          best_id,
            "protocol_type":        best_cfg.get("type", "aave_v3"),
            "protocol_config":      best_cfg,
            "chain":                best["chain"],
            "apy":                  best_apy,
            "rationale": (
                f"{from_cfg.get('label', overweight_pid)} heeft {overweight_pct:.0f}% van yield "
                f"(${overweight_bal:.0f} van ${total_yield:.0f}). "
                f"Doel: max {_DIVERSIFY_TARGET_PCT:.0f}% per protocol. "
                f"${move_amount:.0f} USDC → {best['label']} @ {best_apy:.1f}% APY."
            ),
            "created_at": datetime.utcnow().isoformat(),
        }
        all_proposals.append(proposal)
        logger.info(
            f"🔀 Treasury: diversification triggered — {from_cfg.get('label', overweight_pid)} "
            f"{overweight_pct:.0f}% → move ${move_amount:.0f} to {best['label']}"
        )
        pending_notifs.append(
            f"🔀 *Treasury: Diversificatie*\n"
            f"{from_cfg.get('label', overweight_pid)} heeft {overweight_pct:.0f}% concentratie\n"
            f"${move_amount:.0f} → {best['label']} @ {best_apy:.1f}% APY\n"
            f"Doel: max {_DIVERSIFY_TARGET_PCT:.0f}% per protocol"
        )
        return all_proposals, pending_notifs

    # ── Funding Harvest ───────────────────────────────────────────────────────
    #
    # Opens a small HL short when funding rate is high, collecting funding
    # payments from longs. Auto-closes when rate drops or max hold time expires.
    # Stored in treasury_harvest.json (separate from trade_log / proposals).

    _HARVEST_MIN_RATE_8H    = 0.01   # %/8h to open  (≈10.95% APR, 8× fee break-even)
    _HARVEST_CLOSE_RATE_8H  = 0.003  # %/8h to close (≈3.28% APR)
    _HARVEST_MAX_NOTIONAL   = 150    # USD notional — small, safe
    _HARVEST_MAX_HOLD_H     = 48     # auto-close after this many hours regardless
    _HARVEST_ALLOWED_ASSETS = frozenset({"BTC", "ETH"})  # liquid only

    def _get_hl_funding_rates(self) -> dict:
        """Fetch HL funding rates via public info API. Returns {asset: %/8h}."""
        payload = json.dumps({"type": "metaAndAssetCtxs"}).encode()
        import urllib.request as _req
        r = _req.Request(
            "https://api.hyperliquid.xyz/info",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with _req.urlopen(r, timeout=10) as resp:
            data = json.loads(resp.read())
        meta   = data[0]
        ctxs   = data[1]
        assets = [a["name"] for a in meta["universe"]]
        return {
            name: float(ctx["funding"]) * 100
            for name, ctx in zip(assets, ctxs)
            if ctx.get("funding") is not None
        }

    def _get_harvest_state(self) -> dict:
        try:
            with open("treasury_harvest.json") as f:
                return json.load(f)
        except Exception:
            return {"status": "IDLE"}

    def _save_harvest_state(self, state: dict) -> None:
        try:
            with open("treasury_harvest.json", "w") as f:
                json.dump(state, f, indent=2)
        except Exception as e:
            logger.error(f"TreasuryAgent: harvest state save failed: {e}")

    def _open_harvest_position(self, asset: str, rate_pct: float) -> bool:
        """Open a market short on HL for funding harvest. Returns True on success."""
        if not self.exchange_client:
            return False
        try:
            price = self.exchange_client.get_market_price(asset)
            if not price or price <= 0:
                logger.warning(f"TreasuryAgent: harvest — no price for {asset}")
                return False

            size = round(self._HARVEST_MAX_NOTIONAL / price, 6)
            notional = size * price
            if notional < 10:
                logger.warning(f"TreasuryAgent: harvest — notional ${notional:.2f} below $10 HL minimum")
                return False

            order = self.exchange_client.create_order(asset, "SELL", size, order_type="market")
            if not order:
                logger.error(f"TreasuryAgent: harvest — order placement failed for {asset}")
                return False

            fill_price = float(order.get("average") or order.get("price") or price)
            trade_id   = f"HARVEST_{asset}_{int(datetime.utcnow().timestamp() * 1000)}"
            now_iso    = datetime.utcnow().isoformat()

            # Add to trade_log so execution_agent doesn't reconcile it as phantom
            harvest_record = {
                "id":           trade_id,
                "ticker":       asset,
                "action":       "SELL",
                "status":       "OPEN",
                "harvest":      True,   # guards: execution_agent + strategy_manager skip this
                "entry_price":  fill_price,
                "quantity":     size,
                "size_usd":     round(notional, 2),
                "entry_time":   datetime.utcnow().timestamp(),
                "pnl":          0.0,
                "rate_at_open": rate_pct,
                "analyst_signals": {},
            }
            try:
                with open("trade_log.json") as f:
                    log = json.load(f)
                if isinstance(log, dict):
                    log[trade_id] = harvest_record
                else:
                    log.append(harvest_record)
                with open("trade_log.json", "w") as f:
                    json.dump(log, f, indent=2)
            except Exception as e:
                logger.warning(f"TreasuryAgent: harvest — trade_log update failed: {e}")

            self._save_harvest_state({
                "status":       "ACTIVE",
                "asset":        asset,
                "side":         "short",
                "size":         size,
                "notional_usd": round(notional, 2),
                "entry_price":  fill_price,
                "trade_id":     trade_id,
                "opened_at":    now_iso,
                "max_close_at": datetime.utcnow().timestamp() + self._HARVEST_MAX_HOLD_H * 3600,
                "rate_at_open": rate_pct,
                "last_rate":    rate_pct,
                "last_check":   now_iso,
            })

            logger.info(
                f"💱 TreasuryAgent: harvest SHORT opened — {asset} {size:.6f} "
                f"@ ${fill_price:.2f} | funding {rate_pct:.4f}%/8h "
                f"({rate_pct * 3 * 365:.1f}% APR)"
            )
            self._send_telegram(
                f"💱 *Treasury: Funding Harvest gestart*\n"
                f"SHORT {asset} {size:.6f} (${notional:.0f} notional)\n"
                f"Funding: {rate_pct:.4f}%/8h = {rate_pct * 3 * 365:.1f}% APR\n"
                f"Auto-close na {self._HARVEST_MAX_HOLD_H}h of rate < {self._HARVEST_CLOSE_RATE_8H:.3f}%/8h"
            )
            return True
        except Exception as e:
            logger.error(f"TreasuryAgent: harvest open failed: {e}")
            return False

    def _close_harvest_position(self, state: dict, reason: str) -> bool:
        """Close the active harvest short. Returns True on success."""
        if not self.exchange_client:
            return False
        try:
            asset    = state.get("asset", "")
            size     = float(state.get("size", 0))
            trade_id = state.get("trade_id", "")
            if not asset or size <= 0:
                return False

            # reduce_only: bestaat de short niet (meer), dan opent een gewone BUY een long.
            order = self.exchange_client.create_order(asset, "BUY", size, order_type="market",
                                                      reduce_only=True)
            if not order:
                logger.error(f"TreasuryAgent: harvest close — order failed for {asset}")
                return False

            fill_price   = float(order.get("average") or order.get("price") or state.get("entry_price", 0))
            entry_price  = float(state.get("entry_price", fill_price))
            pnl          = round((entry_price - fill_price) * size, 4)
            now_iso      = datetime.utcnow().isoformat()

            # Mark trade_log entry CLOSED
            if trade_id:
                try:
                    with open("trade_log.json") as f:
                        log = json.load(f)
                    update = {"status": "CLOSED", "exit_price": fill_price,
                              "pnl": pnl, "close_reason": reason, "exit_time": now_iso}
                    if isinstance(log, dict):
                        if trade_id in log:
                            log[trade_id].update(update)
                    else:
                        for t in log:
                            if t.get("id") == trade_id:
                                t.update(update)
                                break
                    with open("trade_log.json", "w") as f:
                        json.dump(log, f, indent=2)
                except Exception as e:
                    logger.warning(f"TreasuryAgent: harvest close — trade_log update failed: {e}")

            self._save_harvest_state({"status": "IDLE"})
            logger.info(f"💱 TreasuryAgent: harvest closed — {asset} @ ${fill_price:.2f} pnl=${pnl:.2f} reason={reason}")
            self._send_telegram(
                f"✅ *Treasury: Funding Harvest gesloten*\n"
                f"SHORT {asset} @ ${fill_price:.2f} | P&L: ${pnl:+.2f}\n"
                f"Reden: {reason}"
            )
            return True
        except Exception as e:
            logger.error(f"TreasuryAgent: harvest close failed: {e}")
            return False

    def _check_funding_harvest(self) -> None:
        """Open a harvest short if conditions are met. Called from run()."""
        state = self._get_harvest_state()
        if state.get("status") != "IDLE":
            return
        if not self.exchange_client:
            return
        try:
            rates = self._get_hl_funding_rates()
        except Exception as e:
            logger.debug(f"TreasuryAgent: funding rate fetch failed: {e}")
            return

        candidates = [
            (asset, rate) for asset, rate in rates.items()
            if asset in self._HARVEST_ALLOWED_ASSETS and rate >= self._HARVEST_MIN_RATE_8H
        ]
        if not candidates:
            logger.debug(
                f"TreasuryAgent: no harvest candidate "
                f"(best BTC={rates.get('BTC',0):.4f}% ETH={rates.get('ETH',0):.4f}%/8h, "
                f"threshold={self._HARVEST_MIN_RATE_8H}%)"
            )
            return

        asset, rate = max(candidates, key=lambda x: x[1])
        logger.info(f"💱 TreasuryAgent: harvest candidate — {asset} @ {rate:.4f}%/8h ({rate*3*365:.1f}% APR)")
        self._open_harvest_position(asset, rate)

    def _monitor_funding_harvest(self) -> None:
        """Monitor open harvest position; close if conditions no longer met. Called from run() + run_fast()."""
        state = self._get_harvest_state()
        if state.get("status") != "ACTIVE":
            return
        if not self.exchange_client:
            return

        asset     = state.get("asset", "")
        max_close = float(state.get("max_close_at", 0))
        now       = datetime.utcnow().timestamp()

        # 1. Max hold time
        if max_close > 0 and now >= max_close:
            logger.info(f"TreasuryAgent: harvest — max hold {self._HARVEST_MAX_HOLD_H}h reached for {asset}")
            self._close_harvest_position(state, f"max_hold_{self._HARVEST_MAX_HOLD_H}h")
            return

        # 2. Check current funding rate
        try:
            rates = self._get_hl_funding_rates()
        except Exception as e:
            logger.debug(f"TreasuryAgent: harvest rate check failed: {e}")
            return

        current_rate = rates.get(asset, 0.0)
        state["last_rate"]  = current_rate
        state["last_check"] = datetime.utcnow().isoformat()
        self._save_harvest_state(state)

        if current_rate < self._HARVEST_CLOSE_RATE_8H:
            logger.info(
                f"TreasuryAgent: harvest — {asset} rate {current_rate:.4f}%/8h "
                f"< {self._HARVEST_CLOSE_RATE_8H}%/8h → closing"
            )
            self._close_harvest_position(
                state, f"rate_below_threshold ({current_rate:.4f}%/8h)"
            )
            return

        # 3. Confirm position still live on HL (guard against external closure)
        try:
            positions = self.exchange_client.fetch_all_positions()
            live = [
                p for p in positions
                if p.get("symbol", "").split("/")[0].upper() == asset.upper()
                and abs(float((p.get("info") or {}).get("szi", 0) or p.get("contracts") or 0)) > 1e-9
            ]
            if not live:
                logger.warning(f"TreasuryAgent: harvest — {asset} no longer on HL (externally closed)")
                trade_id = state.get("trade_id", "")
                if trade_id:
                    try:
                        with open("trade_log.json") as f:
                            log = json.load(f)
                        update = {"status": "CLOSED", "close_reason": "external_closure",
                                  "exit_time": datetime.utcnow().isoformat()}
                        if isinstance(log, dict):
                            if trade_id in log:
                                log[trade_id].update(update)
                        else:
                            for t in log:
                                if t.get("id") == trade_id:
                                    t.update(update); break
                        with open("trade_log.json", "w") as f:
                            json.dump(log, f, indent=2)
                    except Exception:
                        pass
                self._save_harvest_state({"status": "IDLE"})
                return
        except Exception as e:
            logger.debug(f"TreasuryAgent: harvest position check failed: {e}")

        logger.info(
            f"💱 TreasuryAgent: harvest OK — {asset} rate={current_rate:.4f}%/8h "
            f"(open={state.get('rate_at_open', 0):.4f}%/8h, "
            f"hold={int((now - float(state.get('opened_at', now) if isinstance(state.get('opened_at'), (int,float)) else now)) / 3600 + 1)}h)"
        )

    # ── Execution ─────────────────────────────────────────────────────────────

    def execute_approved_proposals(self, all_proposals: list) -> list:
        """Advance state machine for all active (non-terminal) proposals."""
        from utils.treasury_executor import advance_proposal, get_executor_private_key

        private_key, wallet_address = get_executor_private_key()
        active = {
            "APPROVED", "WITHDRAWING", "NEEDS_MANUAL_WITHDRAWAL", "BRIDGED",
            "MONITORING", "REBALANCING", "BRIDGE_BACK_NEEDED", "BRIDGING_TO_HL",
            "SWITCHING",
        }

        for i, p in enumerate(all_proposals):
            if p.get("status") in active:
                all_proposals[i] = advance_proposal(
                    p,
                    exchange_client=self.exchange_client,
                    private_key=private_key,
                    wallet_address=wallet_address,
                    telegram_fn=self._send_telegram,
                )
        return all_proposals

    # ── Fast path (every 5 cycles) ────────────────────────────────────────────

    def run_fast(self) -> None:
        """
        Lightweight execution-only pass. Called every 5 cycles (~5 min).
        Uses cached yield data from last full run() to avoid DeFiLlama API call.
        """
        from utils.treasury_executor import get_arb_usdc_balance, _TREASURY_WALLET

        hl            = self.get_hl_snapshot()
        all_proposals = self._load_proposals()

        # Check if rebalance is needed (HL margin < 25% of total capital)
        all_proposals = self._check_rebalance_needed(hl, all_proposals)

        # Yield switch + HL excess checks using cached opportunities (avoid DeFiLlama call in fast path)
        cached_opps = self._load_cached_opportunities()
        switch_notifs: list[str] = []
        diversify_notifs: list[str] = []
        if cached_opps:
            try:
                yield_balances = self._get_yield_balances()
                all_proposals, switch_notifs, diversify_notifs = self._switch_en_diversificatie(
                    cached_opps, yield_balances, all_proposals)
            except Exception as e:
                logger.debug(f"TreasuryAgent fast: yield switch/diversification check failed: {e}")
            try:
                if not self._deploy_geblokkeerd(all_proposals) and not self._is_blind():
                    all_proposals = self._check_hl_excess(hl, all_proposals, cached_opps)
            except Exception as e:
                logger.debug(f"TreasuryAgent fast: HL excess check failed: {e}")

        # Monitor open funding harvest position
        self._monitor_funding_harvest()

        # Detect treasury wallet USDC — generate proposal if none in-flight.
        # Ook niet naast een switch — APPROVED telt mee: de switch-check hierboven kan hem
        # deze ronde net hebben aangemaakt (A1-hertoets), en de cap ziet switchgeld niet.
        has_in_flight = _yield_beweging_onderweg(all_proposals)
        if not has_in_flight and not self._deploy_geblokkeerd(all_proposals) and not self._is_blind():
            treasury_usdc = get_arb_usdc_balance(_TREASURY_WALLET)
            if treasury_usdc >= _MIN_DEPLOY_USD:
                cached_opps = self._load_cached_opportunities()
                if cached_opps:
                    new_proposals = self.generate_proposals(hl, cached_opps, treasury_usdc=treasury_usdc)
                    if new_proposals:
                        self._upsert_proposals(new_proposals)
                        all_proposals = self._load_proposals()
                        logger.info(f"💰 TreasuryAgent fast: ${treasury_usdc:.0f} treasury USDC → proposal created")
                else:
                    logger.debug("TreasuryAgent fast: no cached yield data yet — skipping proposal generation")
        else:
            treasury_usdc = 0.0

        # Advance any APPROVED / in-flight proposals (including FUND_TRADING MONITORING)
        active = {
            "APPROVED", "WITHDRAWING", "NEEDS_MANUAL_WITHDRAWAL", "BRIDGED",
            "REBALANCING", "MONITORING", "BRIDGE_BACK_NEEDED", "BRIDGING_TO_HL",
            "SWITCHING",
        }
        # Execute any FUND_SLEEVE approved via /approve, and auto SLEEVE_REBALANCE
        # pull-backs, within 5 cycles.
        all_proposals = self._execute_fund_sleeve(all_proposals)
        all_proposals = self._execute_sleeve_rebalance(all_proposals)
        has_active = any(p.get("status") in active for p in all_proposals)
        if has_active:
            all_proposals = self.execute_approved_proposals(all_proposals)
        self._save_proposals(all_proposals)
        for msg in switch_notifs:
            self._send_telegram(msg)
        for msg in diversify_notifs:
            self._send_telegram(msg)
        logger.info("💰 TreasuryAgent fast run: complete")

    # ── Main entry point ──────────────────────────────────────────────────────

    def run(self) -> dict:
        logger.info("💰 TreasuryAgent: analysing capital efficiency...")
        from utils.treasury_executor import get_arb_usdc_balance, lees_arb_usdc_saldo, _TREASURY_WALLET

        hl            = self.get_hl_snapshot()
        opportunities = self.get_yield_opportunities()
        treasury_usdc = get_arb_usdc_balance(_TREASURY_WALLET)

        # Fetch all deployed yield balances (Aave + ERC-4626 vaults + future protocols)
        yield_balances: dict[str, float] = {}
        try:
            yield_balances = self._get_yield_balances()
        except Exception as e:
            logger.warning(f"Yield balance fetch failed: {e}")
            self._yield_onleesbaar = ["alle protocollen"]
        if not treasury_usdc:       # 0.0 kan ook een leesfout zijn; dat verschil telt hier
            try:
                treasury_usdc = lees_arb_usdc_saldo(_TREASURY_WALLET)
            except Exception as e:
                logger.warning(f"TreasuryAgent: USDC op de treasury-wallet onleesbaar ({e})")
                self._yield_onleesbaar = list(getattr(self, "_yield_onleesbaar", [])) + ["treasury_wallet"]
        blind = self._is_blind()

        total_yield   = sum(yield_balances.values())
        aave_balance  = yield_balances.get("aave-v3-arbitrum-usdc", 0.0)  # kept for proposal generation compat
        total_portfolio = round(hl.get("balance", 0) + total_yield + treasury_usdc, 2)
        allocation = self._compute_target_allocation(total_portfolio) if total_portfolio > 0 else {}

        # Thematic Exposure Sleeve (aparte wallet) — read-only, telt NIET mee in de
        # trade/yield-split (total_portfolio), wel apart voor de meta-allocator (G2).
        sleeve_allocation = self._get_sleeve_allocation()
        grand_total = round(total_portfolio + sleeve_allocation.get("total", 0.0), 2)

        all_proposals = self._load_proposals()

        # Marge-herstel EERST, zoals in run_fast. Andersom konden een rebalance
        # (Aave → wallet) en een deploy (wallet → Aave) in dezelfde cyclus ontstaan en om
        # dezelfde dollars vechten — in productie twee keer gebeurd (18-07 en 23-07, de
        # deploy werd in dezelfde seconde aangemaakt als `aave_withdrawn_at`).
        # `_check_rebalance_needed` staat bewust NIET achter `_yield_beweging_onderweg`:
        # marge-herstel heeft voorrang, en hij heeft zijn eigen guard op lopende rebalances.
        all_proposals = self._check_rebalance_needed(hl, all_proposals)

        # Generate proposals only if none are already in-flight (avoid duplicates).
        # Also block when a YIELD_SWITCH is SWITCHING: the USDC in the treasury wallet
        # already belongs to that switch and must not be claimed by a new DEPLOY_YIELD.
        has_in_flight = _yield_beweging_onderweg(all_proposals)
        new_ones: list[dict] = []
        if not has_in_flight and not blind and not self._deploy_geblokkeerd(all_proposals):
            proposals = self.generate_proposals(
                hl, opportunities,
                treasury_usdc=treasury_usdc,
                aave_balance=aave_balance,
                yield_balances=yield_balances,
            )
            new_ones  = self._upsert_proposals(proposals)
            all_proposals = self._load_proposals()

        # Auto HL excess: move surplus above trading target to best yield protocol
        if not blind and not self._deploy_geblokkeerd(all_proposals):
            all_proposals = self._check_hl_excess(hl, all_proposals, opportunities)

        # Auto yield-switch + diversification — beide achter de retry-rem
        all_proposals, _switch_notifs, _diversify_notifs = self._switch_en_diversificatie(
            opportunities, yield_balances, all_proposals)

        # Funding harvest: open/monitor HL short when funding rate is high
        self._check_funding_harvest()
        self._monitor_funding_harvest()

        # Meta-allocator: fund the thematic sleeve when below target (G2), or pull
        # excess idle capital back to the main pool when above band (G3). Mutually
        # exclusive per run (sleeve can't be both below trigger and above band).
        _sleeve_notifs, _rebal_notifs = [], []
        if not blind:
            all_proposals, _sleeve_notifs = self._check_sleeve_funding(
                sleeve_allocation, grand_total, hl, all_proposals)
        all_proposals = self._execute_fund_sleeve(all_proposals)
        if not blind:
            all_proposals, _rebal_notifs = self._check_sleeve_rebalance(
                sleeve_allocation, grand_total, all_proposals)
        all_proposals = self._execute_sleeve_rebalance(all_proposals)
        _sleeve_notifs = _sleeve_notifs + _rebal_notifs

        # Advance state machine for any approved/in-progress proposals
        all_proposals = self.execute_approved_proposals(all_proposals)
        self._save_proposals(all_proposals)

        state = {
            "hl_snapshot":          hl,
            "aave_balance":         round(aave_balance, 2),
            "yield_balances":       {k: round(v, 2) for k, v in yield_balances.items()},
            "yield_onleesbaar":     list(getattr(self, "_yield_onleesbaar", [])),
            "total_yield":          round(total_yield, 2),
            "treasury_wallet_usdc": round(treasury_usdc, 2),
            "total_portfolio":      total_portfolio,
            "sleeve_allocation":    sleeve_allocation,
            "grand_total_portfolio": grand_total,
            "allocation":           allocation,
            "opportunities":        opportunities,
            "proposals":            all_proposals,
            "pending_count":        sum(1 for p in all_proposals if p.get("status") == "PENDING"),
            "funding_harvest":      self._get_harvest_state(),
            "timestamp":            datetime.utcnow().isoformat(),
        }

        try:
            with open("treasury_state.json", "w") as f:
                json.dump(state, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save treasury_state: {e}")

        # Telegram for yield switch / diversification notifications (sent after save)
        for msg in _switch_notifs:
            self._send_telegram(msg)
        for msg in _diversify_notifs:
            self._send_telegram(msg)
        for msg in _sleeve_notifs:
            self._send_telegram(msg)

        # Telegram for genuinely new proposals
        for p in new_ones:
            ptype  = p.get("type", "")
            status = p.get("status", "PENDING")
            if ptype == "FUND_TRADING":
                action_line = "_Handmatige stap vereist — zie stappen hieronder_"
            elif status == "APPROVED":
                action_line = "🤖 _Wordt automatisch uitgevoerd_"
            else:
                action_line = f"✅ `/approve {p['id']}` · 🚫 `/reject {p['id']}`"
            msg = (
                f"💰 *Treasury Voorstel* — `{p['id']}`\n"
                f"*{p['title']}*\n\n"
                f"{p['rationale']}\n\n"
                f"{action_line}"
            )
            self._send_telegram(msg)
            logger.info(f"📨 Treasury proposal sent: {p['id']}")

        opp_str = f"{opportunities[0]['apy']:.1f}% ({opportunities[0]['label']})" if opportunities else "—"
        logger.info(
            f"💰 Treasury: HL idle={hl.get('idle_pct', 0):.0f}% (${hl.get('free_margin', 0):.0f}) | "
            f"treasury wallet=${treasury_usdc:.0f} | "
            f"best yield={opp_str} | {len(new_ones)} new proposal(s)"
        )
        return state
