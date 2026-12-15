"""
SwarmMonitor Agent - Proactive Health Watchdog
Runs as a background thread inside the swarm container.

Checks every 5 minutes:
1. Supabase swarm_health: stale agents, ERROR status, frozen cycle counts
2. Docker logs (from within the container): ERROR/CRITICAL/Traceback patterns
3. Telegram alerts for issues (with deduplication)

Writes findings back to Supabase (swarm_health table as 'SwarmMonitor' agent)
so the dashboard can display them.
"""

import json
import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger("SwarmMonitor")

# ──────────────────────────────────────────────
# Configuration (from env vars with defaults)
# ──────────────────────────────────────────────
CHECK_INTERVAL_SEC = int(os.getenv("MONITOR_CHECK_INTERVAL_MINUTES", "5")) * 60
ALERT_COOLDOWN_SEC = int(os.getenv("MONITOR_ALERT_COOLDOWN_MINUTES", "30")) * 60
STALE_THRESHOLD_MIN = int(os.getenv("MONITOR_STALE_AGENT_MINUTES", "10"))
# Heartbeat cycles legitimately take 6-19 min (heavy convergence cycles stack
# TreasuryAgent + SwarmLearner + a full scout/sentiment scan). Only alert on a
# TRUE hang: cycle_count not advancing for longer than the legit max.
CYCLE_FROZEN_THRESHOLD_MIN = int(os.getenv("MONITOR_CYCLE_FROZEN_MINUTES", "25"))
DRAWDOWN_ALERT_USD = float(os.getenv("PORTFOLIO_DRAWDOWN_ALERT_USD", "-10"))
DRAWDOWN_ALERT_COOLDOWN_SEC = 4 * 3600  # 4 hours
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


def _md_escape(text) -> str:
    """Neutraliseer Markdown-tekens in tekst die we NIET als opmaak bedoelen.

    Alarmnamen als DB_ERROR openen anders een cursief-blok dat nooit sluit, en
    Telegram weigert dan het complete bericht (HTTP 400). Zie _send_telegram.
    """
    return re.sub(r"([_*`\[])", r"\\\1", str(text))


CONTAINER_NAME = os.getenv("DOCKER_CONTAINER_NAME", "agent_trader_swarm")
LOG_TAIL_LINES = 100  # how many recent log lines to scan
LOG_ERROR_PATTERNS = [
    r" - ERROR - ",
    r" - CRITICAL - ",
    r"Traceback \(most recent call last\)",
    r"Exception:",
    r"\bquota\b",
    r"HTTP(?:/1\.[01])?\s*429",
    r"\b429 Too Many Requests\b",
    r"Connection refused",
    r"\bFATAL\b",
]

EXPECTED_AGENTS = ["Heartbeat", "ProjectLead", "Scout", "PerformanceAuditor", "ProductOwner"]

# Agents die alleen iets doen als de handelspijplijn aan staat.
PIJPLIJN_AGENTS = ("Scout", "ProjectLead")


def _pijplijn_aan() -> bool:
    """Staat de handelspijplijn aan (subsystem_handelspijplijn_enabled)?

    Staat hij uit, dan zijn stilte, geen trades en geen beslissingen het BEDOELDE
    gedrag. Zonder deze vraag stuurde de monitor vijf weken lang elke dag een
    droogte-alarm over een bewuste pauze. Faalt open: bij twijfel alarmeren.
    """
    try:
        from utils.auto_params import subsysteem_aan
        return subsysteem_aan("handelspijplijn")
    except Exception:
        return True


class SwarmMonitor:
    """
    Proactive health watchdog that runs inside the swarm as a daemon thread.
    It monitors other agents and reports issues to the dashboard via Supabase.
    """

    AUTO_PARAMS_FILE = "config/auto_params.json"
    ALERT_STATE_FILE = "monitor_alert_state.json"

    def __init__(self, db_client=None, exchange_client=None, thematic_exchange_client=None):
        self.db = db_client
        self.exchange_client = exchange_client
        # Only set when the Thematic Exposure Sleeve runs on its OWN segregated
        # HL wallet (see main.py HL_THEMATIC_WALLET_ADDRESS split) — None while
        # it still shares exchange_client, in which case Check 8 already covers it.
        self.thematic_exchange_client = thematic_exchange_client
        self._thematic_wallet_zero_streak = 0
        self._thematic_wallet_empty_alert_time: float = 0
        self._thematic_xyz_empty_alert_time: float = 0  # Check 22: xyz-dex collateral alert cooldown
        self._bridge_alert_times: dict = {}             # Check 23: per-slot cooldown barbell-brug
        self._running = False
        self._thread: Optional[threading.Thread] = None
        # Alert deduplication: maps alert_key -> last_sent_timestamp
        self._sent_alerts: Dict[str, datetime] = {}
        self._load_alert_state()
        # Snapshot of previous cycle counts for freeze detection
        self._prev_cycle_counts: Dict[str, int] = {}
        # Timestamp when each agent's cycle_count last advanced (cumulative freeze timer)
        self._cycle_last_advance: Dict[str, datetime] = {}
        self._prev_check_time: Optional[datetime] = None
        self._check_count = 0
        # Pipeline output snapshots for stale detection
        self._prev_output_snapshots: Dict[str, str] = {}
        # Last known auto_params snapshot for change detection
        self._prev_auto_params: Dict = {}
        # Wallet empty alert cooldown timestamp
        self._wallet_empty_alert_time: float = 0
        self._wallet_zero_streak: int = 0  # consecutive 0-readings before alert (debounce HL API blips)
        # AutoExecutor for pending veto checks
        try:
            from utils.auto_executor import AutoExecutor
            self._auto_executor = AutoExecutor()
        except Exception as e:
            logger.warning(f"SwarmMonitor: AutoExecutor unavailable: {e}")
            self._auto_executor = None

    # ──────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────

    def start(self):
        """Start the monitoring loop in a background daemon thread."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="SwarmMonitor")
        self._thread.start()
        self._start_telegram_poll_thread()
        logger.info(f"🔍 SwarmMonitor started (interval={CHECK_INTERVAL_SEC}s)")

    def stop(self):
        """Stop the monitoring loop."""
        self._running = False
        logger.info("🔍 SwarmMonitor stopped")

    def run_once(self) -> Dict:
        """Run a single check cycle and return results dict (for testing)."""
        return self._run_checks()

    # ──────────────────────────────────────────
    # Internal loop
    # ──────────────────────────────────────────

    def _loop(self):
        """Main monitoring loop."""
        # Stagger first check by 60s to allow agents to initialize
        time.sleep(60)
        while self._running:
            try:
                self._run_checks()
            except Exception as e:
                logger.error(f"SwarmMonitor check failed: {e}", exc_info=True)
            time.sleep(CHECK_INTERVAL_SEC)

    def _safe_check(self, fn, *args):
        """Run a single check in isolation.

        Previously an exception in any one check (e.g. a NoneType in
        _check_supabase_health) propagated out of _run_checks, skipping every
        remaining check AND the prev_check_time update at the end — which in turn
        corrupted freeze detection. Isolating each check keeps the round complete.
        """
        try:
            return fn(*args)
        except Exception as e:
            logger.error(f"SwarmMonitor: check {fn.__name__} failed: {e}", exc_info=True)
            return None

    def _run_checks(self) -> Dict:
        """Run all checks and return consolidated findings."""
        self._check_count += 1
        now = datetime.now(timezone.utc)
        findings = []  # list of issue dicts
        all_ok = True

        logger.info(f"🔍 SwarmMonitor: running check #{self._check_count}")

        # Staat de handelspijplijn uit, dan slaan de checks die op zijn uitvoer
        # wachten over: stilte en geen trades zijn dan bedoeld gedrag, geen storing.
        pijplijn_aan = _pijplijn_aan()

        # ── Check 1: Supabase swarm_health ──────────
        db_issues = self._safe_check(self._check_supabase_health, now) or []
        findings.extend(db_issues)
        if db_issues:
            all_ok = False

        # ── Check 2: Docker log errors ───────────────
        log_issues = self._safe_check(self._check_docker_logs) or []
        findings.extend(log_issues)
        if log_issues:
            all_ok = False

        # ── Check 3: Pipeline output analysis ────────
        pipeline_issues = ((self._safe_check(self._check_pipeline_output, now) or [])
                           if pijplijn_aan else [])
        findings.extend(pipeline_issues)
        if pipeline_issues:
            all_ok = False

        # ── Check 4: Portfolio drawdown ───────────────
        self._safe_check(self._check_portfolio_health, now)

        # ── Check 5: Auto-param changes ───────────────
        self._safe_check(self._check_auto_param_changes)

        # ── Check 6: AutoExecutor pending veto windows ────
        self._safe_check(self._check_auto_executor)

        # ── Check 7: Pipeline null-signal detection ───────
        if pijplijn_aan:
            self._safe_check(self._check_signal_health, now)

        # ── Check 8: Wallet balance ────────────────────
        self._safe_check(self._check_wallet_balance)

        # ── Check 9: Threshold deadlock ────────────────
        if pijplijn_aan:
            self._safe_check(self._check_threshold_deadlock, now)

        # ── Check 10: HL position sync ─────────────────
        self._safe_check(self._check_position_sync, now)

        # ── Check 11: BUILD_CASE orphan detection ──────
        if pijplijn_aan:
            self._safe_check(self._check_build_case_orphan, now)

        # ── Check 12: 3-day P&L digest ─────────────────
        self._safe_check(self._check_pnl_digest, now)

        # ── Check 12b: sustained performance degradation (standalone) ─
        self._safe_check(self._check_sustained_degradation, now)

        # ── Check 13: Health heartbeat ──────────────────
        self._safe_check(self._check_heartbeat, now)

        # ── Check 14: Stuck treasury proposals ─────────
        self._safe_check(self._check_stuck_proposals, now)

        # ── Check 15: MONITOR deadlock per ticker ──────
        if pijplijn_aan:
            self._safe_check(self._check_monitor_deadlock, now)

        # ── Check 16: XYZ zero-execute detection ───────
        if pijplijn_aan:
            self._safe_check(self._check_xyz_zero_execute, now)

        # ── Check 17: Treasury state staleness ─────────
        self._safe_check(self._check_treasury_staleness, now)

        # Check 18: trade drought — silent funnel halt, threshold-independent
        if pijplijn_aan:
            self._safe_check(self._check_trade_drought, now)

        # ── Check 19: HL API wallet expiry warning ──────
        self._safe_check(self._check_api_key_expiry, now)

        # ── Check 20: Thematic Exposure Sleeve wallet ───
        self._safe_check(self._check_thematic_wallet)

        # ── Check 21: directional pathology (G2, flag-only) ──
        if pijplijn_aan:
            self._safe_check(self._check_directional_pathology, now)

        # ── Check 22: Thematic sleeve xyz perp-dex collateral ──
        self._safe_check(self._check_thematic_xyz_collateral)

        # 23. Barbell-brug: tijdelijk instrument dat over zijn vervaldatum heen loopt
        self._safe_check(self._check_barbell_bridge_expiry)

        # 24. Verliesbewaking (plan 2026-09-15): alle potjes tegen config/experimenten.json.
        # Bewust NIET achter de pijplijnschakelaar: dit bewaakt geld dat ook zonder
        # handelsbot beweegt.
        self._safe_check(self._check_verliesbewaking)

        # 25. Gestrand rebalance-geld — alleen melden, geen actie (A1-audit 2026-09-16).
        self._safe_check(self._check_gestrand_rebalance_geld, now)

        # 26. ETH voor gas op de treasury-wallet en de hoofdwallet — alleen melden.
        self._safe_check(self._check_eth_gas, now)

        # Add detected_at timestamp to all findings
        now_str = now.strftime("%H:%M:%S UTC")
        for f in findings:
            if "detected_at" not in f:
                f["detected_at"] = now_str

        # ── Summarize and persist ────────────────────
        status = "ACTIVE" if all_ok else "ERROR"
        issue_count = len(findings)
        summary = f"All {len(EXPECTED_AGENTS)} agents healthy" if all_ok else f"{issue_count} issue(s) detected"

        # Build metadata for dashboard
        meta = {
            "check_count": self._check_count,
            "last_checked": now.isoformat(),
            "check_interval_min": CHECK_INTERVAL_SEC // 60,
            "issues": findings,
            "all_ok": all_ok,
            "current_task": "Monitoring swarm health" if all_ok else f"⚠️ {issue_count} issues detected",
            "last_activity": summary,
        }

        # Write to swarm_health so dashboard shows it
        self._report_to_supabase(status, meta, error_summary=None if all_ok else summary)

        # ── Send Telegram alerts for new issues ──────
        if findings:
            self._maybe_send_telegram_alert(findings)

        # Store snapshot for next freeze-detection round
        self._prev_check_time = now
        self._save_alert_state()
        return {"ok": all_ok, "issues": findings, "check_count": self._check_count}

    # ──────────────────────────────────────────
    # Check 1: Supabase swarm_health
    # ──────────────────────────────────────────

    def _check_supabase_health(self, now: datetime) -> List[Dict]:
        """Check swarm_health table for stale/erroring agents."""
        issues = []
        if not self.db:
            return [{"type": "DB_UNAVAILABLE", "severity": "HIGH",
                     "message": "Cannot check swarm health – database client not available",
                     "agent": "SwarmMonitor"}]

        # Only query if DB is accessible (use raw client directly to avoid circuit breaker noise)
        try:
            result = self.db.client.table("swarm_health").select("*").execute()
            agents = result.data or []
        except Exception as e:
            return [{"type": "DB_ERROR", "severity": "HIGH",
                     "message": f"Failed to read swarm_health: {e}",
                     "agent": "SwarmMonitor"}]

        agent_map = {a["agent_name"]: a for a in agents}
        pijplijn_aan = _pijplijn_aan()

        # Check each expected agent
        for agent_name in EXPECTED_AGENTS:
            if agent_name == "SwarmMonitor":
                continue  # Don't check ourselves
            if agent_name == "ProductOwner":
                continue  # Disabled to reduce Gemini API costs — no pulse expected
            if agent_name in PIJPLIJN_AGENTS and not pijplijn_aan:
                continue  # handelspijplijn bewust uit — geen pulse verwacht

            agent = agent_map.get(agent_name)

            # Missing entirely (never reported)
            if not agent:
                issues.append({
                    "type": "AGENT_MISSING",
                    "severity": "HIGH",
                    "agent": agent_name,
                    "message": f"Agent '{agent_name}' has no health record – never started or crashed at init",
                })
                continue

            # Status ERROR
            if agent.get("status") == "ERROR":
                # .get(key, default) returns None when the key exists but is null,
                # so the default is NOT applied — guard with `or` to avoid None[:200].
                error_msg = agent.get("last_error") or "No details"
                issues.append({
                    "type": "AGENT_ERROR",
                    "severity": "HIGH",
                    "agent": agent_name,
                    "message": f"Agent is in ERROR state: {error_msg[:200]}",
                    "last_pulse": agent.get("last_pulse"),
                })

            # Stale pulse (agent silently died)
            pulse_raw = agent.get("last_pulse")
            if pulse_raw:
                try:
                    pulse_dt = datetime.fromisoformat(pulse_raw.replace("Z", "+00:00").replace("+00:00+00:00", "+00:00"))
                    if pulse_dt.tzinfo is None:
                        pulse_dt = pulse_dt.replace(tzinfo=timezone.utc)
                    age_min = (now - pulse_dt).total_seconds() / 60
                    
                    # Agent-specific thresholds
                    threshold = STALE_THRESHOLD_MIN
                    if agent_name == "Scout": threshold = 45 # Runs every 30m
                    elif agent_name == "ProductOwner": threshold = 4 * 60 # CPO runs every 10 cycles, can be hours
                    elif agent_name == "PerformanceAuditor": threshold = 2 * 60
                    elif agent_name == "Heartbeat": threshold = 30 # Main loop can take 15-20 minutes
                    elif agent_name in ["Auditor", "Judge", "ExecutionAgent", "RiskManager"]: threshold = 999999 # Often idle for long times
                    
                    if age_min > threshold:
                        issues.append({
                            "type": "AGENT_STALE",
                            "severity": "HIGH" if age_min > (threshold * 3) else "MEDIUM",
                            "agent": agent_name,
                            "message": f"No pulse for {age_min:.0f} min (threshold: {threshold} min)",
                            "last_pulse": pulse_raw,
                        })
                except Exception:
                    pass  # Bad timestamp, skip

            # Frozen cycle count — cumulative time since cycle_count last advanced.
            # Only Heartbeat is expected to advance every cycle; Scout / auditors
            # cycle irregularly by design, so freeze-checking them here would false-
            # positive (the stale-pulse check above already covers a truly dead agent).
            curr_count = int(agent.get("cycle_count") or 0)
            prev_count = self._prev_cycle_counts.get(agent_name)
            if prev_count is None or curr_count != prev_count:
                # First sighting or counter advanced → reset the freeze timer.
                self._cycle_last_advance[agent_name] = now
            elif agent_name == "Heartbeat":
                frozen_min = (now - self._cycle_last_advance.get(agent_name, now)).total_seconds() / 60
                if frozen_min > CYCLE_FROZEN_THRESHOLD_MIN:
                    issues.append({
                        "type": "CYCLE_FROZEN",
                        "severity": "HIGH" if frozen_min > CYCLE_FROZEN_THRESHOLD_MIN * 2 else "MEDIUM",
                        "agent": agent_name,
                        "message": f"Cycle count frozen at {curr_count} for {frozen_min:.0f} min "
                                   f"(threshold {CYCLE_FROZEN_THRESHOLD_MIN} min)",
                        "last_pulse": pulse_raw,
                    })

            # Update snapshot
            self._prev_cycle_counts[agent_name] = curr_count

        return issues

    # ──────────────────────────────────────────
    # Check 2: Docker log inspection
    # ──────────────────────────────────────────

    def _check_docker_logs(self) -> List[Dict]:
        """
        Reads our own container's logs via 'docker logs' command.
        Since we run inside the container, we use docker CLI if available,
        otherwise fall back to reading the heartbeat.log file written by main.py.
        """
        issues = []

        # ── Strategy A: Read heartbeat.log (always available inside container) ──
        log_content = self._read_log_file("heartbeat.log")
        if not log_content:
            log_content = self._read_log_file("swarm_vm.log")

        if not log_content:
            # ── Strategy B: Try docker logs (if docker CLI is available) ──
            log_content = self._run_docker_logs()

        if not log_content:
            return []  # Can't check logs, skip silently

        lines = log_content.splitlines()
        # Take last N lines only
        recent_lines = lines[-LOG_TAIL_LINES:]

        matched_lines = []
        compiled_patterns = [re.compile(p, re.IGNORECASE) for p in LOG_ERROR_PATTERNS]

        for line in recent_lines:
            for pattern in compiled_patterns:
                if pattern.search(line):
                    matched_lines.append(line.strip())
                    break  # Don't double-count

        if matched_lines:
            # Group into a single finding, keep last 10
            snippet = "\n".join(matched_lines[-10:])
            issues.append({
                "type": "LOG_ERRORS",
                "severity": "HIGH" if len(matched_lines) > 3 else "MEDIUM",
                "agent": "Container",
                "message": f"{len(matched_lines)} error-pattern lines found in recent logs",
                "detail": snippet,
            })

        return issues

    def _read_log_file(self, filename: str) -> Optional[str]:
        """Read last N bytes of a log file."""
        try:
            if not os.path.exists(filename):
                return None
            size = os.path.getsize(filename)
            read_bytes = min(size, 50000)  # last 50KB
            with open(filename, "r", encoding="utf-8", errors="replace") as f:
                if size > read_bytes:
                    f.seek(size - read_bytes)
                return f.read()
        except Exception:
            return None

    def _run_docker_logs(self) -> Optional[str]:
        """Try to run 'docker logs' on the swarm container."""
        try:
            result = subprocess.run(
                ["docker", "logs", "--tail", str(LOG_TAIL_LINES), CONTAINER_NAME],
                capture_output=True, text=True, timeout=10
            )
            return (result.stdout or "") + (result.stderr or "")
        except Exception:
            return None

    # ──────────────────────────────────────────
    # Check 3: Pipeline output analysis
    # ──────────────────────────────────────────

    # Define the expected pipeline flow and what output each agent should produce
    PIPELINE_EXPECTATIONS = {
        "Scout": {
            "output_keys": ["tickers_scanned", "universe_size", "approved_count", "proposals_count"],
            "downstream": "ProjectLead",
            "output_label": "approved tickers",
            "min_output": 0,  # Scout finding 0 is valid if market is quiet
        },
        "ProjectLead": {
            "output_keys": ["latest_decisions"],
            "downstream": None,  # End of decision pipeline
            "output_label": "decisions",
            "min_output": 0,
        },
        "ProductOwner": {
            "output_keys": [],  # Checked via system_backlog table instead
            "downstream": None,
            "output_label": "improvement ideas",
            "min_output": 0,
        },
    }

    def _check_pipeline_output(self, now: datetime) -> List[Dict]:
        """Check if agents are producing output and if the pipeline flows correctly."""
        issues = []
        if not self.db:
            return []

        try:
            result = self.db.client.table("swarm_health").select("*").execute()
            agents = result.data or []
        except Exception:
            return []  # Can't check, skip silently

        agent_map = {}
        for a in agents:
            if isinstance(a, dict):
                agent_map[a.get("agent_name", "")] = a

        # ── Check each pipeline agent for output ──
        scout_approved = 0
        pl_decisions_count = 0

        for agent_name, expect in self.PIPELINE_EXPECTATIONS.items():
            agent = agent_map.get(agent_name)
            if not agent:
                continue  # Missing agents are caught by Check 1

            status = agent.get("status", "")
            meta = agent.get("metadata") or {}
            if not isinstance(meta, dict):
                meta = {}
            cycle = int(agent.get("cycle_count") or 0)

            # Skip agents that haven't started yet (cycle 0)
            if cycle == 0:
                continue

            # ── NO_OUTPUT: Agent is active but has no output in metadata ──
            if agent_name == "Scout":
                scanned = meta.get("scanned_count", meta.get("universe_size", 0))
                scout_approved = meta.get("approved_count", meta.get("proposals_count", 0))
                if cycle >= 2 and not scanned and meta.get("total_universe", 0) == 0:
                    issues.append({
                        "type": "NO_OUTPUT",
                        "severity": "MEDIUM",
                        "agent": "Scout",
                        "message": f"Scout has run {cycle} cycles but reports 0 tickers scanned — possible data source issue",
                    })

            elif agent_name == "ProjectLead":
                decisions = meta.get("latest_decisions", [])
                if isinstance(decisions, list):
                    pl_decisions_count = len(decisions)
                else:
                    pl_decisions_count = 0
                    
                pl_task_meta = meta.get("current_task", "")
                pl_task_db = agent.get("task", "") or ""
                is_scouting = "Scouting" in str(pl_task_meta) or "Scouting" in str(pl_task_db) or "Research" in str(pl_task_meta)
                
                if cycle >= 2 and pl_decisions_count == 0 and status == "IDLE" and not is_scouting:
                    issues.append({
                        "type": "NO_OUTPUT",
                        "severity": "MEDIUM",
                        "agent": "ProjectLead",
                        "message": f"ProjectLead has run {cycle} cycles but made 0 decisions — possible analysis failure",
                    })

            elif agent_name == "ProductOwner":
                # Check system_backlog for recent entries
                try:
                    backlog = self.db.client.table("system_backlog").select("created_at").order("created_at", desc=True).limit(1).execute()
                    if backlog.data:
                        last_idea_time = backlog.data[0].get("created_at", "")
                        try:
                            last_dt = datetime.fromisoformat(last_idea_time.replace("Z", "+00:00"))
                            if last_dt.tzinfo is None:
                                last_dt = last_dt.replace(tzinfo=timezone.utc)
                            days_since = (now - last_dt).total_seconds() / 86400
                            if cycle >= 11 and days_since > 7:
                                issues.append({
                                    "type": "STALE_OUTPUT",
                                    "severity": "MEDIUM",
                                    "agent": "ProductOwner",
                                    "message": f"CPO hasn't produced new ideas in {days_since:.0f} days — possible data source issue",
                                })
                        except Exception:
                            pass
                    elif cycle >= 11:
                        issues.append({
                            "type": "NO_OUTPUT",
                            "severity": "MEDIUM",
                            "agent": "ProductOwner",
                            "message": "CPO has no entries in system_backlog — never produced any ideas",
                        })
                except Exception:
                    pass

            # ── STALE_OUTPUT: Output hash hasn't changed between checks ──
            output_hash = str(meta.get("last_activity", "")) + str(cycle)
            prev_hash = self._prev_output_snapshots.get(agent_name)
            if prev_hash and output_hash == prev_hash and self._prev_check_time:
                elapsed = (now - self._prev_check_time).total_seconds() / 60
                if elapsed > 30:
                    issues.append({
                        "type": "STALE_OUTPUT",
                        "severity": "LOW",
                        "agent": agent_name,
                        "message": f"Output unchanged for {elapsed:.0f}min (same activity + cycle count)",
                    })
            self._prev_output_snapshots[agent_name] = output_hash

        # ── PIPELINE_BLOCKED: Scout produces but ProjectLead doesn't consume ──
        if scout_approved > 0 and pl_decisions_count == 0:
            scout_agent = agent_map.get("Scout", {})
            pl_agent = agent_map.get("ProjectLead", {})
            
            scout_cycle = int(scout_agent.get("cycle_count") or 0) if isinstance(scout_agent, dict) else 0
            pl_cycle = int(pl_agent.get("cycle_count") or 0) if isinstance(pl_agent, dict) else 0
            pl_status = pl_agent.get("status", "") if isinstance(pl_agent, dict) else ""
            
            pl_meta = pl_agent.get("metadata", {}) if isinstance(pl_agent, dict) else {}
            pl_task_meta = pl_meta.get("current_task", "") if isinstance(pl_meta, dict) else ""
            pl_task_db = pl_agent.get("task", "") if isinstance(pl_agent, dict) else ""
            is_scouting = "Scouting" in str(pl_task_meta) or "Scouting" in str(pl_task_db) or "Research" in str(pl_task_meta)
            
            # Only flag if both have run at least 1 cycle, and PL finished its cycle but produced 0 decisions
            if scout_cycle >= 1 and pl_cycle >= 1 and pl_status == "IDLE" and not is_scouting:
                issues.append({
                    "type": "PIPELINE_BLOCKED",
                    "severity": "HIGH",
                    "agent": "ProjectLead",
                    "message": f"Scout approved {scout_approved} tickers but ProjectLead made 0 decisions (status: {pl_status})",
                })

        return issues

    # ──────────────────────────────────────────
    # Check 4: Portfolio drawdown alert
    # ──────────────────────────────────────────

    def _check_portfolio_health(self, now: datetime):
        """Sum P&L of OPEN trades from trade_log.json and alert if below threshold."""
        try:
            if not os.path.exists("trade_log.json"):
                return
            with open("trade_log.json", "r", encoding="utf-8") as f:
                trades = json.load(f)
        except Exception as e:
            logger.debug(f"SwarmMonitor: could not read trade_log.json: {e}")
            return

        open_trades = [t for t in trades if t.get("status") == "OPEN"]
        if not open_trades:
            return

        total_pnl = sum(float(t.get("pnl") or 0) for t in open_trades)
        underwater = sum(1 for t in open_trades if float(t.get("pnl") or 0) < 0)

        if total_pnl >= DRAWDOWN_ALERT_USD:
            return  # Within acceptable range

        alert_key = "portfolio_drawdown"
        last_sent = self._sent_alerts.get(alert_key)
        if last_sent and (now - last_sent).total_seconds() < DRAWDOWN_ALERT_COOLDOWN_SEC:
            return  # Already alerted recently

        self._sent_alerts[alert_key] = now
        msg = (
            f"Portfolio drawdown: ${total_pnl:.2f} | "
            f"{underwater} of {len(open_trades)} positions underwater"
        )
        logger.warning(f"SwarmMonitor: {msg}")

        # Telegram alert
        if _telegram_token() and _telegram_chat_id():
            self._send_telegram(f"Portfolio drawdown: ${total_pnl:.2f} | {underwater}/{len(open_trades)} positions underwater")

        # DB backlog item
        if self.db:
            try:
                existing = self.db.client.table("system_backlog") \
                    .select("id").eq("title", "Portfolio Drawdown Alert").eq("status", "PENDING").execute()
                if not existing.data:
                    self.db.client.table("system_backlog").insert({
                        "title": "Portfolio Drawdown Alert",
                        "description": (
                            f"SwarmMonitor detected portfolio P&L at ${total_pnl:.2f} "
                            f"({underwater}/{len(open_trades)} positions underwater). "
                            f"Threshold: ${DRAWDOWN_ALERT_USD}. "
                            f"Consider running `python scripts/market_retrospective.py` for root-cause analysis."
                        ),
                        "priority": 9,
                        "status": "PENDING",
                        "category": "PERFORMANCE",
                        "created_by": "SwarmMonitor",
                        "created_at": now.isoformat(),
                    }).execute()
            except Exception as e:
                logger.debug(f"SwarmMonitor: could not push drawdown backlog item: {e}")

    # ──────────────────────────────────────────
    # Check 5: Auto-param change notifications
    # ──────────────────────────────────────────

    def _check_auto_param_changes(self):
        """
        Detect changes to config/auto_params.json written by the Auditor.
        Fires a Telegram notification for each changed parameter.
        Uses deduplication so the same change is not re-alerted.
        """
        if not os.path.exists(self.AUTO_PARAMS_FILE):
            return

        try:
            with open(self.AUTO_PARAMS_FILE, "r") as f:
                current = json.load(f)
        except Exception as e:
            logger.debug(f"SwarmMonitor: could not read auto_params.json: {e}")
            return

        # Skip meta/bounds keys; compare only tunable values
        tunable_keys = [k for k in current if not k.startswith("_")]

        if not self._prev_auto_params:
            # First read — just store snapshot, no alert
            self._prev_auto_params = {k: current[k] for k in tunable_keys}
            return

        meta = current.get("_meta", {})
        changed_by = meta.get("last_changed_by", "unknown")
        reason = meta.get("change_reason", "")

        changes = []
        for k in tunable_keys:
            old_val = self._prev_auto_params.get(k)
            new_val = current.get(k)
            if old_val is not None and old_val != new_val:
                changes.append((k, old_val, new_val))

        # Update snapshot regardless
        self._prev_auto_params = {k: current[k] for k in tunable_keys}

        if not changes:
            return

        if not _telegram_token() or not _telegram_chat_id():
            for k, old_val, new_val in changes:
                logger.info(f"[AutoTune] {k}: {old_val} -> {new_val} | {reason}")
            return

        now = datetime.now(timezone.utc)
        for k, old_val, new_val in changes:
            alert_key = f"auto_param_change:{k}:{new_val}"
            last_sent = self._sent_alerts.get(alert_key)
            if last_sent and (now - last_sent).total_seconds() < ALERT_COOLDOWN_SEC:
                continue
            self._sent_alerts[alert_key] = now

            msg = (
                f"[AutoTune] `{k}`: {old_val} -> {new_val}\n"
                f"By: {changed_by} | Reason: {reason}"
            )
            logger.info(f"SwarmMonitor: {msg}")
            self._send_telegram(msg)

    # ──────────────────────────────────────────
    # Check 6: AutoExecutor pending veto
    # ──────────────────────────────────────────

    def _check_auto_executor(self):
        """Process pending AUTO_PARAM veto windows — apply or discard as time expires."""
        if not self._auto_executor:
            return
        try:
            self._auto_executor.check_pending()
        except Exception as e:
            logger.debug(f"SwarmMonitor: AutoExecutor check failed: {e}")

    # ──────────────────────────────────────────
    # Check 7: Pipeline null-signal detection
    # ──────────────────────────────────────────

    DECISION_HISTORY_FILE = "decision_history.json"
    SIGNAL_HEALTH_WINDOW = 10          # number of recent decisions to inspect
    SIGNAL_HEALTH_COOLDOWN_SEC = 3600  # 1 hour between repeat alerts

    def _check_signal_health(self, now: datetime):
        """
        Detect the symptom of all-null scored decisions — the signature of a
        crashed or API-mismatched analyst (e.g. TechnicalAnalyst returning None
        due to a signature mismatch after a hot-patch).

        If every one of the last SIGNAL_HEALTH_WINDOW decisions has score=None
        (or weighted_score=None), fire an immediate Telegram alert.
        """
        if not os.path.exists(self.DECISION_HISTORY_FILE):
            return

        try:
            with open(self.DECISION_HISTORY_FILE, "r") as f:
                history = json.load(f)
        except Exception as e:
            logger.debug(f"SwarmMonitor: could not read decision_history.json: {e}")
            return

        if not isinstance(history, list) or len(history) == 0:
            return

        # Take the most recent N entries
        recent = history[-self.SIGNAL_HEALTH_WINDOW:]
        if len(recent) < self.SIGNAL_HEALTH_WINDOW:
            return  # Not enough data yet — avoid false positives at startup

        def _is_null_score(entry):
            # A score of 0.0 is a VALID neutral reading (e.g. closed-market XYZ
            # tickers), not a null. Only a genuinely absent/None score signals a
            # pipeline failure. NB: decision_history has no "weighted_score" field
            # (the real field is "score"), so `score or weighted_score` used to turn
            # every 0.0 into None — the false "TA crash" alarm.
            score = entry.get("score")
            if score is None:
                score = entry.get("weighted_score")
            return score is None

        if not all(_is_null_score(e) for e in recent):
            return  # At least one valid score — pipeline is working

        # All null — check cooldown before alerting
        alert_key = "signal_health_all_null"
        last_sent = self._sent_alerts.get(alert_key)
        if last_sent and (now - last_sent).total_seconds() < self.SIGNAL_HEALTH_COOLDOWN_SEC:
            return

        self._sent_alerts[alert_key] = now
        n = len(recent)
        msg = (
            f"[Swarm] Pipeline signal failure — last {n} decisions all null. "
            f"TA crash likely. Check logs."
        )
        logger.warning(f"SwarmMonitor: {msg}")

        if _telegram_token() and _telegram_chat_id():
            self._send_telegram(msg)

    # ──────────────────────────────────────────
    # Check 9: Threshold deadlock detection
    # ──────────────────────────────────────────

    DEADLOCK_THRESHOLD_MIN = 0.47   # Alert when score_threshold reaches this
    DEADLOCK_NO_TRADE_HOURS = 48    # And no new trades opened in this window
    DEADLOCK_ALERT_COOLDOWN_SEC = 6 * 3600  # Max once per 6 hours

    # Sustained-degradation alert (added 2026-07-14, EXP-003 postmortem): the daily
    # P&L digest already flags a WR swing ≥10pp on noisy 3-day windows, but that's one
    # bullet buried in a long routine message — real degradation (WR 45.5%→18.6%,
    # -$55.57/9d) sat unescalated for ~12 days while an unrelated experiment's review
    # date got pushed 3x. This check is deliberately independent of any experiment's
    # calendar: it fires the same day sustained underperformance is statistically
    # visible, as its own standalone message, not a line item.
    PF_DEGRADATION_MIN_N_7D = 10       # need a real sample, not 2-3 trades
    PF_DEGRADATION_MIN_N_30D = 15      # baseline needs its own minimum sample
    PF_DEGRADATION_PF_THRESHOLD = 0.80  # 7d profit factor below this = alert
    PF_DEGRADATION_ALERT_COOLDOWN_SEC = 24 * 3600  # daily reminder while unresolved

    # ──────────────────────────────────────────
    # Check 18: Trade drought (threshold-independent)
    # ──────────────────────────────────────────

    DROUGHT_HOURS = 72            # Alert when no entry for this long
    DROUGHT_ALERT_COOLDOWN_SEC = 24 * 3600  # Max once per day

    # ── Check 21: directional pathology (G2, flag-only) ──
    # Supervisor for the directional-core redesign (docs/DIRECTIONAL_CORE_REDESIGN.md).
    # Flags — never blocks — structural direction scheefstand before it bleeds capital.
    DIR_ONE_SIDED_N = 8            # last N opened trades all same direction → flag
    DIR_MISMATCH_LOOKBACK_H = 48   # window for the regime-mismatch fraction
    DIR_MISMATCH_MIN_TRADES = 5    # need at least this many recent trades to judge
    DIR_MISMATCH_FRAC = 0.70       # >this share counter-trend → flag
    DIR_ALERT_COOLDOWN_SEC = 12 * 3600  # per-signal cooldown

    def _check_trade_drought(self, now: datetime):
        """
        Alert when no trade has been OPENED for DROUGHT_HOURS, regardless of
        score_threshold. The threshold-deadlock check (below) only fires at
        threshold >= 0.47 — in June 2026 the swarm sat at threshold 0.20 and
        still traded zero for 5 days (LLM-band dead zone) without any alarm,
        while fixed costs kept running. A silent halt is the most expensive
        failure mode and must page regardless of WHY the funnel is dry.
        """
        # The monitor passes an aware `now` (UTC); trade_log timestamps are a mix
        # of naive and aware. Normalize EVERYTHING to naive UTC before arithmetic.
        if now.tzinfo is not None:
            now = now.replace(tzinfo=None)

        try:
            with open("trade_log.json", "r", encoding="utf-8") as f:
                trades = json.load(f)
        except Exception:
            return

        last_entry = None
        for t in trades:
            raw = t.get("entry_time")
            if not raw:
                continue
            try:
                ts = datetime.fromtimestamp(float(raw))
            except (TypeError, ValueError):
                try:
                    ts = datetime.fromisoformat(str(raw).replace("Z", ""))
                except (TypeError, ValueError):
                    continue
            # trade_log mixes naive and tz-aware ISO strings — normalize to
            # naive so subtraction against the monitor's naive `now` works
            ts = ts.replace(tzinfo=None)
            if last_entry is None or ts > last_entry:
                last_entry = ts

        if last_entry is None:
            return  # empty/unparseable log — covered by other checks
        drought_h = (now - last_entry).total_seconds() / 3600
        if drought_h < self.DROUGHT_HOURS:
            return

        # F1: als de directional trader BEWUST armed-waiting is (armed_mode aan +
        # equity-markt niet in uptrend → tech-LONG-gate dicht), is "geen trades" het
        # bedoelde gedrag, geen probleem. Onderdruk de drought-alert dan. Zodra equity
        # bull wordt en het STILL niet handelt, vuurt de alert wél (terecht).
        try:
            with open("config/auto_params.json") as _f:
                _armed = json.load(_f).get("armed_mode_enabled", False)
            if _armed:
                from core.equity_regime import is_equity_bull
                if not is_equity_bull():
                    return  # bewuste wacht op equity-uptrend — geen alert
        except Exception:
            pass

        alert_key = "trade_drought"
        last_sent = self._sent_alerts.get(alert_key)
        # _load_alert_state() forces persisted timestamps to AWARE utc while
        # this check runs on a naive clock — normalize before arithmetic.
        if last_sent is not None and last_sent.tzinfo is not None:
            last_sent = last_sent.replace(tzinfo=None)
        if last_sent and (now - last_sent).total_seconds() < self.DROUGHT_ALERT_COOLDOWN_SEC:
            return
        self._sent_alerts[alert_key] = now
        msg = (
            f"🏜️ TRADE DROUGHT: geen nieuwe trade in {drought_h:.0f}u "
            f"(laatste entry {last_entry:%Y-%m-%d %H:%M}).\n"
            f"Swarm draait maar handelt niet — check funnel (learning_report.json: "
            f"bottleneck_gate), score-verdeling en LLM-band-alignment.\n"
            f"Kosten lopen door; HL-marge staat idle."
        )
        self._send_telegram(msg)
        logger.warning(f"[SwarmMonitor] Trade drought alert verstuurd ({drought_h:.0f}h)")

    def _check_directional_pathology(self, now: datetime):
        """Check 21 (G2, flag-only): detect structural direction scheefstand.

        Two signals, both alert-only (no blocking — one gate system per dimension):
          1. One-sidedness: the last N opened trades are ALL the same direction.
          2. Regime mismatch: >X% of trades opened in the last H hours fight the
             current BTC regime (e.g. shorting a confirmed bull — the 26/26 pattern
             that lost -$33 on 2026-07-21).

        This is the supervisor half of the directional-core redesign; it would have
        flagged the 2026-07-21 short-bias after ~5 trades instead of 26.
        See docs/DIRECTIONAL_CORE_REDESIGN.md.
        """
        if now.tzinfo is not None:
            now = now.replace(tzinfo=None)

        try:
            with open("trade_log.json", "r", encoding="utf-8") as f:
                trades = json.load(f)
        except Exception:
            return
        if not isinstance(trades, list) or not trades:
            return

        # Normalize opened trades to (entry_epoch_naive, direction).
        opened = []
        for t in trades:
            # Sleeve- en oogst-trades zijn GEEN richtingsbesluit van de council:
            # de dip-koper is per ontwerp alleen LONG en de rente-oogst altijd
            # SHORT. Meetellen maakt "eenzijdigheid" een permanent vals alarm —
            # gemeten 2026-08-25 meldde deze check 8× LONG terwijl de
            # richtingshandelaar al twee weken gepauzeerd was. Zelfde guard als
            # in execution_agent, strategy_manager en main.py's Pass 3.
            if t.get("thematic_exposure") or t.get("harvest"):
                continue
            raw = t.get("entry_time")
            if not raw:
                continue
            try:
                ts = datetime.fromtimestamp(float(raw))
            except (TypeError, ValueError):
                try:
                    ts = datetime.fromisoformat(str(raw).replace("Z", ""))
                except (TypeError, ValueError):
                    continue
            ts = ts.replace(tzinfo=None)
            act = (t.get("action") or "").upper()
            direction = "LONG" if act == "BUY" else ("SHORT" if act == "SELL" else None)
            if direction is None:
                continue
            opened.append((ts, direction, (t.get("ticker") or "")))
        if not opened:
            return
        opened.sort(key=lambda x: x[0])

        # Current BTC regime (written by ResearchAgent).
        regime = "NEUTRAL"
        try:
            with open("market_regime.json") as f:
                regime = (json.load(f).get("regime") or "NEUTRAL").upper()
        except Exception:
            pass
        with_trend = {"TRENDING_BULL": "LONG", "TRENDING_BEAR": "SHORT"}.get(regime)

        # ── Signal 1: one-sidedness of the last N opened trades ──
        recent_n = opened[-self.DIR_ONE_SIDED_N:]
        if len(recent_n) >= self.DIR_ONE_SIDED_N:
            dirs = {d for _, d, _ in recent_n}
            if len(dirs) == 1:
                only_dir = next(iter(dirs))
                if self._dir_alert_ok("dir_one_sided", now):
                    ct = with_trend is not None and only_dir != with_trend
                    self._send_telegram(
                        f"🧭 RICHTING-EENZIJDIGHEID: laatste {self.DIR_ONE_SIDED_N} "
                        f"trades allemaal {only_dir}."
                        + (f"\n⚠️ Dat is TEGEN de trend in ({regime}) — zelfde patroon als "
                           f"de -$33 short-bias van 07-21." if ct else
                           f"\nRegime: {regime}.")
                        + "\nSupervisor flag-only (blokkeert niet). Check de funnel-richting."
                    )
                    logger.warning(f"[SwarmMonitor] Directional one-sidedness: {self.DIR_ONE_SIDED_N}× {only_dir} (regime={regime})")

        # ── Signal 2: counter-trend fraction over the lookback window ──
        if with_trend is not None:
            cutoff = now - timedelta(hours=self.DIR_MISMATCH_LOOKBACK_H)
            window = [d for ts, d, _ in opened if ts >= cutoff]
            if len(window) >= self.DIR_MISMATCH_MIN_TRADES:
                counter = sum(1 for d in window if d != with_trend)
                frac = counter / len(window)
                if frac > self.DIR_MISMATCH_FRAC and self._dir_alert_ok("dir_regime_mismatch", now):
                    self._send_telegram(
                        f"🧭 RICHTING-vs-REGIME MISMATCH: {counter}/{len(window)} "
                        f"({frac*100:.0f}%) trades in {self.DIR_MISMATCH_LOOKBACK_H}u gaan TEGEN "
                        f"de {regime}-trend in.\n"
                        f"De funnel opent structureel counter-trend — check de richting-gating.\n"
                        f"Supervisor flag-only (blokkeert niet)."
                    )
                    logger.warning(f"[SwarmMonitor] Directional regime mismatch: {counter}/{len(window)} counter-trend in {regime}")

    def _dir_alert_ok(self, key: str, now: datetime) -> bool:
        """Cooldown gate for directional-pathology alerts (naive-UTC clock)."""
        last_sent = self._sent_alerts.get(key)
        if last_sent is not None and last_sent.tzinfo is not None:
            last_sent = last_sent.replace(tzinfo=None)
        if last_sent and (now - last_sent).total_seconds() < self.DIR_ALERT_COOLDOWN_SEC:
            return False
        self._sent_alerts[key] = now
        return True

    def _check_threshold_deadlock(self, now: datetime):
        """
        Alert via Telegram when score_threshold is high AND no trades have been
        opened in the last 48 hours — the signature of the Auditor deadlock.
        """
        # Read current threshold
        try:
            with open(self.AUTO_PARAMS_FILE, "r") as f:
                params = json.load(f)
            threshold = float(params.get("score_threshold", 0))
        except Exception:
            return

        if threshold < self.DEADLOCK_THRESHOLD_MIN:
            return

        # Check whether any trade was opened in the last N hours
        try:
            with open("trade_log.json", "r", encoding="utf-8") as f:
                trades = json.load(f)
            cutoff = (now - timedelta(hours=self.DEADLOCK_NO_TRADE_HOURS)).isoformat()
            recent = [t for t in trades if (t.get("entry_time") or "") >= cutoff]
        except Exception:
            return

        if recent:
            return  # Trades are flowing — no deadlock

        # Deadlock confirmed — check cooldown
        alert_key = "threshold_deadlock"
        last_sent = self._sent_alerts.get(alert_key)
        if last_sent and (now - last_sent).total_seconds() < self.DEADLOCK_ALERT_COOLDOWN_SEC:
            return

        self._sent_alerts[alert_key] = now
        msg = (
            f"⚠️ THRESHOLD DEADLOCK gedetecteerd\n"
            f"score_threshold = {threshold:.2f} (≥ {self.DEADLOCK_THRESHOLD_MIN})\n"
            f"Geen nieuwe trades in de laatste {self.DEADLOCK_NO_TRADE_HOURS}u.\n"
            f"Actie: reset score_threshold handmatig naar 0.40 via config/auto_params.json"
        )
        self._send_telegram(msg)
        logger.warning(f"[SwarmMonitor] Threshold deadlock alert verstuurd (threshold={threshold:.2f})")

    # ──────────────────────────────────────────
    # Check 8: Wallet balance
    # ──────────────────────────────────────────

    # Require N consecutive zero-readings (~15 min) before treating as real
    # empty wallet. Single HL API blips can return spot=0+perp=0 transiently;
    # logged false-positive 2026-04-25 07:33 UTC where one reading at $0 was
    # bracketed by $475 readings 5 min before/after.
    WALLET_ZERO_STREAK_REQUIRED = 3

    def _check_wallet_balance(self):
        """Alert once per hour if the HL wallet has $0 USDC for N consecutive checks."""
        if not self.exchange_client:
            return
        try:
            balance = self.exchange_client.get_balance()
            if balance > 0:
                self._wallet_zero_streak = 0
                self._wallet_empty_alert_time = 0  # Reset cooldown once funded
                return
            # Balance = 0 — increment streak; only alert after threshold reached
            self._wallet_zero_streak += 1
            if self._wallet_zero_streak < self.WALLET_ZERO_STREAK_REQUIRED:
                logger.info(
                    f"[SwarmMonitor] Wallet $0 reading {self._wallet_zero_streak}/"
                    f"{self.WALLET_ZERO_STREAK_REQUIRED} — debouncing API blip"
                )
                return
            if time.time() - self._wallet_empty_alert_time < 3600:
                return
            self._wallet_empty_alert_time = time.time()
            msg = (
                f"⚠️ WALLET LEEG: HL USDC balance = $0.00 ({self._wallet_zero_streak}× achtereen)\n"
                "Trading is gepauzeerd totdat USDC wordt gestort.\n"
                "Actie: deposit USDC op de HL wallet om trading te hervatten."
            )
            self._send_telegram(msg)
            logger.warning("[SwarmMonitor] Wallet empty — Telegram alert verstuurd")
        except Exception as e:
            logger.error(f"_check_wallet_balance: {e}")

    # ──────────────────────────────────────────
    # Check 20: Thematic Exposure Sleeve wallet (segregated HL wallet)
    # ──────────────────────────────────────────

    THEMATIC_PEAK_FILE = "thematic_wallet_peak.json"
    THEMATIC_DRAWDOWN_ALERT_PCT = 20.0   # alleen terugval als het register onleesbaar is

    def _dip_koper_alarm_pct(self) -> float:
        """Drawdown-alarm voor de dip-koper uit config/experimenten.json (één bron)."""
        try:
            with open("config/experimenten.json", encoding="utf-8") as f:
                pct = json.load(f)["experimenten"]["dip_koper"]["alarm"]["drawdown_pct"]
            return float(pct)
        except Exception:
            return self.THEMATIC_DRAWDOWN_ALERT_PCT

    def _check_thematic_wallet(self):
        """Balance + drawdown watchdog for the Thematic Exposure Sleeve's OWN
        Hyperliquid wallet (see main.py's HL_THEMATIC_WALLET_ADDRESS split —
        physically segregated from the main swarm wallet, so it needs its own
        peak/drawdown tracking rather than sharing portfolio_peak.json).
        Only runs once that wallet actually exists as its own
        HyperliquidExchange instance; while unset, the sleeve still shares
        self.exchange_client and Check 8 already covers it."""
        if not self.thematic_exchange_client:
            return
        try:
            balance = self.thematic_exchange_client.get_balance()
        except Exception as e:
            logger.error(f"_check_thematic_wallet: balance fetch failed: {e}")
            return

        # get_balance() ziet alleen de main-dex + spot; de sleeve-capital staat op de
        # aparte "xyz" builder-perp-dex (die get_balance/fetch_balance NIET meenemen).
        # Zonder deze correctie leest de check ~$0 → vals ~100%-drawdown-alarm elke
        # cooldown-window (bevestigd 2026-07-24). Tel de xyz-dex-collateral erbij via
        # een verse, ongeauthenticeerde ccxt-client (publieke info-call, alleen adres).
        try:
            addr = getattr(self.thematic_exchange_client, "wallet_address", None)
            if addr:
                import ccxt
                _rd = getattr(self, "_xyz_read_client", None)
                if _rd is None:
                    _rd = ccxt.hyperliquid(); self._xyz_read_client = _rd
                _ms = (_rd.publicPostInfo({"type": "clearinghouseState", "user": addr, "dex": "xyz"})
                       .get("marginSummary", {}) or {})
                balance += float(_ms.get("accountValue", 0) or 0)
        except Exception as e:
            logger.debug(f"_check_thematic_wallet: xyz-dex read skipped: {e}")

        if balance <= 0:
            self._thematic_wallet_zero_streak += 1
            if self._thematic_wallet_zero_streak < self.WALLET_ZERO_STREAK_REQUIRED:
                return
            if time.time() - self._thematic_wallet_empty_alert_time < 3600:
                return
            self._thematic_wallet_empty_alert_time = time.time()
            self._send_telegram(
                "⚠️ THEMATIC WALLET LEEG: HL USDC balance = $0.00 — Thematic Exposure "
                "Sleeve kan geen nieuwe posities openen totdat USDC wordt gestort."
            )
            logger.warning("[SwarmMonitor] Thematic wallet empty — Telegram alert verstuurd")
            return
        self._thematic_wallet_zero_streak = 0
        self._thematic_wallet_empty_alert_time = 0

        try:
            with open(self.THEMATIC_PEAK_FILE) as f:
                peak_data = json.load(f)
        except Exception:
            peak_data = {}
        peak = max(float(peak_data.get("peak_equity", 0)), balance)
        if peak != peak_data.get("peak_equity"):
            try:
                with open(self.THEMATIC_PEAK_FILE, "w") as f:
                    json.dump({"peak_equity": peak, "updated_at": datetime.now(timezone.utc).isoformat()}, f)
            except Exception as e:
                logger.error(f"_check_thematic_wallet: peak write failed: {e}")

        if peak <= 0:
            return
        dd = (peak - balance) / peak * 100
        if dd < self._dip_koper_alarm_pct():
            return
        alert_key = "thematic_wallet_drawdown"
        last_sent = self._sent_alerts.get(alert_key)
        now = datetime.now(timezone.utc)
        if last_sent and (now - last_sent).total_seconds() < self.THEMATIC_DRAWDOWN_ALERT_COOLDOWN_SEC:
            return
        self._sent_alerts[alert_key] = now
        self._send_telegram(
            f"🔴 THEMATIC WALLET DRAWDOWN {dd:.1f}% (peak ${peak:.0f} -> ${balance:.0f}, "
            f"limit {self._dip_koper_alarm_pct():.0f}%)\n"
            "Deze sleeve valt buiten de hoofd-CircuitBreaker — overweeg handmatig "
            "ingrijpen (t2_t4_enabled uitzetten / posities sluiten)."
        )
        logger.warning(f"[SwarmMonitor] Thematic wallet drawdown alert: {dd:.1f}%")

    # ── Check 22: Thematic sleeve xyz perp-dex collateral ──
    # XYZ-synthetics trade on a SEPARATE Hyperliquid builder perp-dex ("xyz") with
    # its own collateral pool — main-dex USDC does not count as margin there. When
    # that pool drains to ~$0, every thematic T1 order fails with "Insufficient
    # margin" while the main wallet looks healthy, and it silently stalls (happened
    # 2026-07-18 → 07-22, caught only by manual inspection). Check 8/20 read the
    # main-dex balance and miss this entirely. Refilling requires the MASTER wallet
    # key (agent/API wallets cannot transfer funds) — so this is flag-only.
    THEMATIC_XYZ_MIN_COLLATERAL = 65.0        # one T1 tranche (per_name_budget * 0.20)
    THEMATIC_XYZ_ALERT_COOLDOWN_SEC = 12 * 3600
    # Eén keer per dag: het alarm blijft waar tot Bart beslist; zes per dag zei niets extra's
    # (47 berichten tussen 02-11 en 10-11).
    THEMATIC_DRAWDOWN_ALERT_COOLDOWN_SEC = 24 * 3600

    # Check 23: dagelijks herinneren is genoeg — dit is een "ga iets regelen"-alarm,
    # geen incident. Te vaak sturen leidt tot wegkijken.
    BRIDGE_ALERT_COOLDOWN_SEC = 24 * 3600

    def _check_thematic_xyz_collateral(self):
        # Only relevant once the sleeve is actually live (its state file exists).
        if not os.path.exists("thematic_exposure_positions.json"):
            return
        # Twee fouten hersteld op 2026-08-22, samen goed voor twee VALSE alarmen per dag:
        #  (a) las de HOOFDwallet via exchange_client.signing_client, terwijl de sleeve
        #      op een eigen wallet draait (HL_THEMATIC_WALLET_ADDRESS);
        #  (b) die ccxt-client ziet de xyz-perp-dex helemaal niet — hij laadt wel 1475
        #      markten maar geen enkele xyz-perp — en gaf dus stelselmatig 0.0 terug.
        #      Dat las de check als "leeg" en alarmeerde, terwijl de sleeve gewoon zes
        #      posities open had staan. Zie CLAUDE.md over de xyz-perp-dex.
        # Nu: de sleeve-wallet, rechtstreeks via de info-API mét dex-parameter.
        try:
            from utils.gcp_secrets import get_secret
            addr = get_secret("HL_THEMATIC_WALLET_ADDRESS") or ""
        except Exception:
            addr = ""
        if not addr:
            return  # sleeve draait niet op een eigen wallet — niets te bewaken
        try:
            import urllib.request
            req = urllib.request.Request(
                "https://api.hyperliquid.xyz/info",
                data=json.dumps({"type": "clearinghouseState",
                                 "user": addr, "dex": "xyz"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=15) as resp:
                d = json.load(resp)
            ms = d.get("marginSummary", {}) or {}
            xyz_value = float(ms.get("accountValue", 0.0) or 0.0)
        except Exception as e:
            # Een mislukte uitlezing is GEEN nulwaarde. Stil overslaan is hier juist:
            # alarmeren op een netwerkfout is precies hoe dit alarm vals werd.
            logger.debug(f"_check_thematic_xyz_collateral: fetch failed: {e}")
            return

        if xyz_value >= self.THEMATIC_XYZ_MIN_COLLATERAL:
            self._thematic_xyz_empty_alert_time = 0
            return
        if time.time() - self._thematic_xyz_empty_alert_time < self.THEMATIC_XYZ_ALERT_COOLDOWN_SEC:
            return
        self._thematic_xyz_empty_alert_time = time.time()
        self._send_telegram(
            f"⚠️ THEMATIC XYZ-DEX ONDERGEFINANCIERD: collateral op de Hyperliquid "
            f"'xyz' perp-dex = ${xyz_value:.2f} (< ${self.THEMATIC_XYZ_MIN_COLLATERAL:.0f} "
            f"voor één T1). De Thematic Exposure Sleeve kan geen posities openen — "
            f"orders falen met 'Insufficient margin' terwijl de main-dex vol staat.\n"
            f"Fix: transfer USDC main→xyz met de MASTER-wallet (HL web-app of "
            f"scripts/fund_xyz_dex.py met master-key). Agent-key kan dit niet."
        )
        logger.warning(f"[SwarmMonitor] Thematic xyz-dex ondergefinancierd: ${xyz_value:.2f}")

    def _check_verliesbewaking(self):
        """Check 24 — verlies binnen één monitorronde zien (utils/verliesbewaking.py).

        De logica en de drempels staan in die module en in config/experimenten.json;
        deze check is alleen de aansluiting op de monitorlus en Telegram. Zo staat
        elke drempel op één plek.
        """
        from utils.verliesbewaking import run_check
        return run_check(send=lambda tekst: self._send_telegram(_md_escape(tekst)))

    def _check_barbell_bridge_expiry(self):
        """Check 23 — een TIJDELIJK instrument mag niet stilzwijgend permanent worden.

        De barbell draagt slot 1 voorlopig via XYZ-SMH (perp op de xyz-dex) omdat het
        broker-account nog niet geactiveerd kon worden. Perps kosten funding en kennen
        liquidatierisico; als buy-and-hold-drager is dat alleen acceptabel voor weken.
        Dit systeem heeft een geschiedenis van interim-maatregelen die permanent werden,
        dus de vervaldatum krijgt een alarm in plaats van een comment.
        """
        try:
            with open("config/barbell_targets.json", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            return

        for slot, theme in (cfg.get("themes") or {}).items():
            bridge = ((theme or {}).get("bridge") or {})
            if not bridge.get("active"):
                continue
            review_by = bridge.get("review_by")
            if not review_by:
                continue
            try:
                deadline = datetime.strptime(review_by, "%Y-%m-%d")
            except Exception:
                continue
            if datetime.now() <= deadline:
                continue

            if time.time() - self._bridge_alert_times.get(slot, 0) < self.BRIDGE_ALERT_COOLDOWN_SEC:
                continue
            self._bridge_alert_times[slot] = time.time()

            days = (datetime.now() - deadline).days
            self._send_telegram(
                f"⏳ BARBELL-BRUG VERLOPEN: slot {slot} draait {days} dag(en) langer dan gepland "
                f"op het tijdelijke instrument {bridge.get('instrument')} ({bridge.get('venue')}).\n"
                f"Dit is een perp: funding-drag en liquidatierisico, bedoeld voor weken niet maanden.\n"
                f"Actie: omzetten naar {bridge.get('converts_to')}, daarna bridge.active=false "
                f"in config/barbell_targets.json"
                + (f" EN {bridge['funded_by']}" if bridge.get("funded_by") else "") + ".\n"
                f"Kan het nog niet? Verzet review_by bewust — laat het niet vanzelf doorlopen."
            )
            logger.warning(
                f"[SwarmMonitor] Barbell-brug {slot} ({bridge.get('instrument')}) "
                f"{days}d over de vervaldatum {review_by}"
            )

    # ──────────────────────────────────────────
    # Check 10: HL position sync / ghost-asset detector
    # ──────────────────────────────────────────

    POSITION_SYNC_INTERVAL_SEC = 24 * 3600  # Once per 24 hours
    ACTIVE_ASSETS_FILE = "active_assets.json"
    TRADE_LOG_FILE = "trade_log.json"

    def _check_position_sync(self, now: datetime):
        """
        Every 24h, fetch live positions from Hyperliquid and reconcile:
        - active_assets.json: ghost entries (not on HL) removed; real HL positions added if missing
        - trade_log.json: OPEN trades with no corresponding HL position are marked CLOSED (ghost)
        Sends a Telegram summary of everything that was auto-corrected (or a clean-bill-of-health
        if nothing needed fixing).
        """
        if not self.exchange_client:
            return

        # 24h cooldown — reuse _sent_alerts dict with a sentinel key
        last_sync = self._sent_alerts.get("_position_sync_ts")
        if last_sync and (now - last_sync).total_seconds() < self.POSITION_SYNC_INTERVAL_SEC:
            return

        try:
            # ── Fetch live HL positions ──────────────────────────────────
            user_addr = (
                getattr(self.exchange_client, "vault_address", None)
                or getattr(self.exchange_client, "wallet_address", None)
            )
            signing = getattr(self.exchange_client, "signing_client", None)
            if not user_addr or not signing:
                return

            # Use fetch_all_positions() to include XYZ clearinghouse
            positions = self.exchange_client.fetch_all_positions()
            hl_open_bases = {
                pos.get("symbol", "").split("/")[0].upper()
                for pos in positions
                if abs(float(
                    pos.get("contracts")
                    or (pos.get("info") or {}).get("szi")
                    or 0
                )) > 1e-9
            }

            # ── Read current active_assets ───────────────────────────────
            try:
                with open(self.ACTIVE_ASSETS_FILE, "r") as f:
                    active_assets: list = json.load(f)
            except Exception:
                active_assets = []
            active_bases = {t.split("/")[0].upper() for t in active_assets}

            # ── Read OPEN trades in trade_log ────────────────────────────
            try:
                with open(self.TRADE_LOG_FILE, "r", encoding="utf-8") as f:
                    trades: list = json.load(f)
            except Exception:
                trades = []

            # Sleeve- en oogst-posities staan op EIGEN wallets (thema: 0xBd6c),
            # terwijl hl_open_bases van de HOOFDwallet komt. Ze kunnen daar dus
            # per definitie nooit in staan. Meetellen deed twee dingen fout:
            # de veiligheidsrem sloeg bij elke ronde aan (permanent alarm), en
            # Fix 3 hieronder zou ze allemaal als GHOST_POSITION_SYNC hebben
            # gesloten zodra de hoofdwallet óók maar één positie had — precies
            # de fout die main.py's Pass 3 vier weken lang maakte (CLAUDE.md).
            def _is_own_book(t: dict) -> bool:
                return not (t.get("thematic_exposure") or t.get("harvest"))

            open_trades = [
                t for t in trades if t.get("status") == "OPEN" and _is_own_book(t)
            ]

            # ── Safety guard: HL returned 0 positions but OPEN trades exist ────
            # This likely means the HL API is down or the account has an issue.
            # Do NOT auto-close — alert and abort to avoid false positives.
            if not hl_open_bases and open_trades:
                logger.warning(
                    f"[PositionSync] SAFETY ABORT: HL returned 0 positions but "
                    f"{len(open_trades)} OPEN trade(s) in trade_log. Skipping auto-close."
                )
                alert_key = "position_sync_hl_zero"
                last_sent = self._sent_alerts.get(alert_key)
                if not last_sent or (now - last_sent).total_seconds() > 6 * 3600:
                    self._sent_alerts[alert_key] = now
                    tickers = [t.get("ticker", "?") for t in open_trades]
                    msg = (
                        f"⚠️ *Position Sync — Handmatige review vereist*\n"
                        f"HL returned 0 posities maar {len(open_trades)} OPEN trade(s) in trade\\_log.\n"
                        f"Tickers: `{tickers}`\n"
                        f"Auto-close gepauzeerd — check HL account handmatig."
                    )
                    if _telegram_token() and _telegram_chat_id():
                        self._send_telegram(msg)
                self._sent_alerts["_position_sync_ts"] = now
                return

            corrections: list[str] = []

            # ── Fix 1: ghost entries in active_assets (not on HL) ────────
            ghost_assets = active_bases - hl_open_bases
            if ghost_assets:
                cleaned = [t for t in active_assets if t.split("/")[0].upper() not in ghost_assets]
                try:
                    with open(self.ACTIVE_ASSETS_FILE, "w") as f:
                        json.dump(cleaned, f, indent=4)
                    active_assets = cleaned
                    active_bases -= ghost_assets
                    corrections.append(f"Ghost entries verwijderd uit active\\_assets: {sorted(ghost_assets)}")
                    logger.warning(f"[PositionSync] Removed ghost active_assets: {sorted(ghost_assets)}")
                except Exception as e:
                    logger.error(f"[PositionSync] active_assets write failed: {e}")

            # ── Fix 2: real HL positions missing from active_assets ───────
            missing_assets = hl_open_bases - active_bases
            if missing_assets:
                updated = list(active_assets) + [f"{b}/USDC" for b in missing_assets]
                try:
                    with open(self.ACTIVE_ASSETS_FILE, "w") as f:
                        json.dump(updated, f, indent=4)
                    corrections.append(f"Ontbrekende HL posities toegevoegd aan active\\_assets: {sorted(missing_assets)}")
                    logger.warning(f"[PositionSync] Added missing active_assets from HL: {sorted(missing_assets)}")
                except Exception as e:
                    logger.error(f"[PositionSync] active_assets add failed: {e}")

            # ── Fix 3: phantom OPEN trades in trade_log ──────────────────
            # Skip XYZ trades if XYZ clearinghouse fetch failed
            _xyz_ok = getattr(self.exchange_client, '_xyz_fetch_ok', True)
            phantom = [
                t for t in open_trades
                if t.get("ticker", "").split("/")[0].upper() not in hl_open_bases
                and (not t.get("ticker", "").startswith("XYZ-") or _xyz_ok)
            ]
            if phantom:
                phantom_tickers = [t.get("ticker", "?") for t in phantom]
                for trade in trades:
                    base = trade.get("ticker", "").split("/")[0].upper()
                    is_xyz = trade.get("ticker", "").startswith("XYZ-")
                    # _is_own_book: schrijvende stap, dus dezelfde uitsluiting
                    # als hierboven — anders sluit deze lus alsnog de posities
                    # van een andere wallet.
                    if (trade.get("status") == "OPEN" and _is_own_book(trade)
                            and base not in hl_open_bases and (not is_xyz or _xyz_ok)):
                        trade["status"] = "CLOSED"
                        trade["close_reason"] = "GHOST_POSITION_SYNC"
                        trade["exit_time"] = now.isoformat()
                        trade["pnl"] = trade.get("pnl") or 0.0
                try:
                    with open(self.TRADE_LOG_FILE, "w", encoding="utf-8") as f:
                        json.dump(trades, f, indent=2, default=str)
                    corrections.append(f"{len(phantom)} phantom OPEN trade(s) gesloten: {phantom_tickers}")
                    logger.warning(f"[PositionSync] Closed phantom OPEN trades: {phantom_tickers}")
                except Exception as e:
                    logger.error(f"[PositionSync] trade_log write failed: {e}")

            # ── Mark cooldown ────────────────────────────────────────────
            self._sent_alerts["_position_sync_ts"] = now

            # ── Telegram report ──────────────────────────────────────────
            if corrections:
                msg = (
                    f"🔄 *Position Sync — correcties uitgevoerd*\n"
                    f"HL open: `{sorted(hl_open_bases) if hl_open_bases else 'geen'}`\n\n"
                    + "\n".join(f"✅ {c}" for c in corrections)
                )
                logger.warning(f"[PositionSync] Corrections applied: {corrections}")
            else:
                msg = (
                    f"✅ *Position Sync OK*\n"
                    f"HL open: `{sorted(hl_open_bases) if hl_open_bases else 'geen'}` | "
                    f"active\\_assets: `{sorted(active_bases) if active_bases else 'geen'}` | "
                    f"open trades: {len(open_trades)} — alles klopt"
                )
                logger.info(f"[PositionSync] All consistent. HL={sorted(hl_open_bases)}")

            if _telegram_token() and _telegram_chat_id():
                self._send_telegram(msg)

        except Exception as e:
            logger.error(f"_check_position_sync: {e}", exc_info=True)

    # ──────────────────────────────────────────
    # Check 11: BUILD_CASE orphan detection
    # ──────────────────────────────────────────

    BUILD_CASE_ORPHAN_WINDOW_HOURS = 24
    BUILD_CASE_ORPHAN_MIN_DECISIONS = 3
    BUILD_CASE_ORPHAN_COOLDOWN_SEC = 6 * 3600

    def _check_build_case_orphan(self, now: datetime):
        """
        Check 11: Alert when ≥3 BUILD_CASE decisions exist in the last 24h
        but 0 trades were executed in that same window.
        This is the early-warning signal for the ghost active_assets deadlock pattern —
        it would have fired within hours of the incident instead of days.
        """
        if not os.path.exists(self.DECISION_HISTORY_FILE):
            return
        try:
            with open(self.DECISION_HISTORY_FILE, "r") as f:
                history = json.load(f)
        except Exception:
            return

        if not isinstance(history, list):
            return

        cutoff_str = (now - timedelta(hours=self.BUILD_CASE_ORPHAN_WINDOW_HOURS)).isoformat()
        cutoff_ts  = (now - timedelta(hours=self.BUILD_CASE_ORPHAN_WINDOW_HOURS)).timestamp()
        recent = [e for e in history if (e.get("timestamp") or "") >= cutoff_str]
        build_cases = [e for e in recent if e.get("decision") == "BUILD_CASE"]

        if len(build_cases) < self.BUILD_CASE_ORPHAN_MIN_DECISIONS:
            return

        # Check whether any trades were executed in the same window
        try:
            with open(self.TRADE_LOG_FILE, "r", encoding="utf-8") as f:
                trades = json.load(f)
        except Exception:
            trades = []

        # entry_time is a unix float — compare numerically, not against ISO string
        executed = [
            t for t in trades
            if float(t.get("entry_time") or 0) >= cutoff_ts
            and t.get("status") in ("OPEN", "CLOSED", "PENDING_FOUNDER_APPROVAL")
        ]
        if executed:
            return  # Trades are flowing — pipeline is healthy

        alert_key = "build_case_orphan"
        last_sent = self._sent_alerts.get(alert_key)
        if last_sent and (now - last_sent).total_seconds() < self.BUILD_CASE_ORPHAN_COOLDOWN_SEC:
            return

        self._sent_alerts[alert_key] = now

        orphan_tickers = sorted({e.get("ticker", "?") for e in build_cases})

        # Find most common veto reason from NO_GO decisions in the same window
        no_go_entries = [e for e in recent if e.get("decision") == "NO_GO"]
        reason_counts: Dict[str, int] = {}
        for e in no_go_entries:
            key = (e.get("reason") or "unknown")[:80]
            reason_counts[key] = reason_counts.get(key, 0) + 1
        top_reason = max(reason_counts, key=reason_counts.get) if reason_counts else "unknown"

        msg = (
            f"⚠️ *BUILD\\_CASE Orphan gedetecteerd*\n"
            f"Laatste {self.BUILD_CASE_ORPHAN_WINDOW_HOURS}u: "
            f"`{len(build_cases)}` BUILD\\_CASE beslissingen, 0 uitgevoerde trades.\n"
            f"Tickers: `{orphan_tickers[:8]}`\n"
            f"Meest voorkomende veto: _{top_reason[:120]}_\n"
            f"Check: active\\_assets.json ghost entries, Risk Manager marge."
        )
        logger.warning(
            f"[SwarmMonitor] Check11: {len(build_cases)} BUILD_CASE decisions, "
            f"0 executions in {self.BUILD_CASE_ORPHAN_WINDOW_HOURS}h"
        )
        if _telegram_token() and _telegram_chat_id():
            self._send_telegram(msg)

    # ──────────────────────────────────────────
    # Check 12: 3-day P&L digest (trend view)
    # ──────────────────────────────────────────

    # Daily (was 3 days): the learning loop runs on this digest — shadow bands
    # + real trades land in Telegram every day so problems and opportunities
    # surface within 24h instead of half a week.
    PNL_DIGEST_INTERVAL_SEC = 24 * 3600

    def _check_pnl_digest(self, now: datetime):
        """
        Send a comparative P&L digest showing trend across 4 windows:
        L3d (last 3d), Prev3d (3-6d ago), L9d, L18d.
        Also splits crypto vs XYZ stocks and flags anomalies.
        """
        if not _telegram_token() or not _telegram_chat_id():
            return

        alert_key = "pnl_digest"
        last_sent = self._sent_alerts.get(alert_key)
        if last_sent and (now - last_sent).total_seconds() < self.PNL_DIGEST_INTERVAL_SEC:
            return

        try:
            if not os.path.exists("trade_log.json"):
                return
            with open("trade_log.json", "r", encoding="utf-8-sig") as f:
                trades = json.load(f)
        except Exception as e:
            logger.debug(f"SwarmMonitor: pnl_digest could not read trade_log.json: {e}")
            return

        real   = [t for t in trades if t.get("close_reason") not in ("HL_HISTORY_IMPORT", "GHOST_POSITION_SYNC")]
        closed = [t for t in real if t.get("status") == "CLOSED"]
        open_t = [t for t in real if t.get("status") == "OPEN"]

        if not closed:
            return

        from collections import Counter

        def _pnl(t):
            return float(t.get("realized_pnl") or t.get("pnl") or 0)

        def _exit_ts(t):
            et = t.get("exit_time")
            if et:
                try:
                    s = str(et).replace("Z", "+00:00")
                    return datetime.fromisoformat(s).timestamp()
                except Exception:
                    pass
            return float(t.get("entry_time") or 0)

        now_ts = now.timestamp()

        def window(days_ago_from, days_ago_to=0):
            lo = now_ts - days_ago_from * 86400
            hi = now_ts - days_ago_to   * 86400
            return [t for t in closed if lo <= _exit_ts(t) <= hi]

        def stats(subset):
            if not subset:
                return {"n": 0, "wr": 0.0, "pnl": 0.0, "pf": 0.0, "avg_w": 0.0, "avg_l": 0.0}
            pnls = [_pnl(t) for t in subset]
            wins = [p for p in pnls if p > 0]
            loss = [p for p in pnls if p < 0]
            wr   = len(wins) / len(pnls) * 100
            pf   = abs(sum(wins) / sum(loss)) if loss and sum(loss) != 0 else 0.0
            return {
                "n":     len(pnls),
                "wr":    wr,
                "pnl":   sum(pnls),
                "pf":    pf,
                "avg_w": sum(wins) / len(wins) if wins else 0.0,
                "avg_l": sum(loss) / len(loss) if loss else 0.0,
            }

        def fp(v):
            return f"+${v:.2f}" if v >= 0 else f"-${abs(v):.2f}"

        w3    = window(3)
        prev3 = window(6, 3)
        w9    = window(9)
        w18   = window(18)

        s3    = stats(w3)
        sp3   = stats(prev3)
        s9    = stats(w9)
        s18   = stats(w18)

        # ── Trend table ──────────────────────────────────────────────────────
        hdr  = f"{'':10} {'L3d':>6} {'Prev3d':>7} {'L9d':>6} {'L18d':>6}"
        r_n  = f"{'Trades':10} {s3['n']:>6} {sp3['n']:>7} {s9['n']:>6} {s18['n']:>6}"
        r_wr = f"{'WR':10} {s3['wr']:>5.0f}% {sp3['wr']:>6.0f}% {s9['wr']:>5.0f}% {s18['wr']:>5.0f}%"
        r_pnl= f"{'PnL':10} {fp(s3['pnl']):>6} {fp(sp3['pnl']):>7} {fp(s9['pnl']):>6} {fp(s18['pnl']):>6}"
        r_pf = f"{'PF':10} {s3['pf']:>6.2f} {sp3['pf']:>7.2f} {s9['pf']:>6.2f} {s18['pf']:>6.2f}"

        # ── Category split (last 3 days) ─────────────────────────────────────
        stocks3 = stats([t for t in w3 if t.get("ticker", "").startswith("XYZ-")])
        crypto3 = stats([t for t in w3 if not t.get("ticker", "").startswith("XYZ-")])
        cat_lines = [
            f"  Crypto: {crypto3['n']}x | WR {crypto3['wr']:.0f}% | {fp(crypto3['pnl'])} | PF {crypto3['pf']:.2f}",
            f"  Stocks: {stocks3['n']}x | WR {stocks3['wr']:.0f}% | {fp(stocks3['pnl'])} | PF {stocks3['pf']:.2f}",
        ]

        # ── Close reasons (last 3 days) ──────────────────────────────────────
        reasons3 = Counter(t.get("close_reason", "?") for t in w3)
        reason_lines = []
        for reason, n in reasons3.most_common(7):
            ps  = [_pnl(t) for t in w3 if t.get("close_reason") == reason]
            avg = sum(ps) / len(ps) if ps else 0
            reason_lines.append(f"  {reason}: {n}x (avg {fp(avg)})")

        # ── Direction (last 3 days) ──────────────────────────────────────────
        dir_lines = []
        for act in ("BUY", "SELL"):
            g = stats([t for t in w3 if t.get("action") == act])
            if g["n"]:
                dir_lines.append(f"  {act}: {g['n']}x | WR {g['wr']:.0f}% | {fp(g['pnl'])}")

        # ── Anomaly detection ────────────────────────────────────────────────
        anomalies = []

        # WR trend vs prev period
        if sp3["n"] >= 3 and s3["n"] >= 3:
            delta = s3["wr"] - sp3["wr"]
            if delta >= 10:
                anomalies.append(f"WR verbeterd {sp3['wr']:.0f}% → {s3['wr']:.0f}% (L3d vs prev3d)")
            elif delta <= -10:
                anomalies.append(f"WR verslechterd {sp3['wr']:.0f}% → {s3['wr']:.0f}% (L3d vs prev3d)")

        # PnL swing
        if sp3["n"] >= 3 and s3["n"] >= 3:
            pnl_delta = s3["pnl"] - sp3["pnl"]
            if abs(pnl_delta) >= 10:
                sign = "+" if pnl_delta >= 0 else ""
                anomalies.append(f"PnL swing {sign}${pnl_delta:.2f} vs vorige periode")

        # High SL rate
        sl_n = reasons3.get("STOP_LOSS", 0)
        if s3["n"] > 0 and sl_n / s3["n"] > 0.70:
            anomalies.append(f"Hoge SL-rate {sl_n}/{s3['n']} ({sl_n/s3['n']*100:.0f}%) — entries te vroeg?")

        # Stage=0 SL exits
        stage0_sl = sum(1 for t in w3 if t.get("close_reason") == "STOP_LOSS" and t.get("sl_stage", 0) == 0)
        if sl_n > 0 and stage0_sl / sl_n > 0.80:
            anomalies.append(f"{stage0_sl}/{sl_n} SL-exits op stage=0 — trades bereiken geen BE")

        # Near-zero PnL trades (possible min-notional / fee issue)
        zero_n = sum(1 for t in w3 if abs(_pnl(t)) < 0.05)
        if zero_n >= 3:
            anomalies.append(f"{zero_n} trades met ~$0 PnL — min notional of fee probleem?")

        # Stock vs crypto divergence
        if stocks3["n"] >= 2 and crypto3["n"] >= 2:
            diff = stocks3["wr"] - crypto3["wr"]
            if diff >= 20:
                anomalies.append(f"Stocks ({stocks3['wr']:.0f}% WR) >> Crypto ({crypto3['wr']:.0f}%) — overweeg universe aanpassing")
            elif diff <= -20:
                anomalies.append(f"Crypto ({crypto3['wr']:.0f}% WR) >> Stocks ({stocks3['wr']:.0f}%) — stocks underperformen")

        # Sell outperformance
        sell_s = stats([t for t in w3 if t.get("action") == "SELL"])
        buy_s  = stats([t for t in w3 if t.get("action") == "BUY"])
        if sell_s["n"] >= 3 and buy_s["n"] >= 3 and sell_s["wr"] > buy_s["wr"] + 20:
            anomalies.append(f"SELL ({sell_s['wr']:.0f}% WR) >> BUY ({buy_s['wr']:.0f}%) — bearish regime?")

        # ── Open positions ───────────────────────────────────────────────────
        open_unrealized = sum(_pnl(t) for t in open_t)
        open_flags = []
        for t in open_t:
            held_h = (now_ts - float(t.get("entry_time") or now_ts)) / 3600
            sl_pct = float(t.get("sl_pct") or 0)
            stage  = t.get("sl_stage", 0)
            ticker = t.get("ticker", "?")
            action = t.get("action", "?")
            pv     = _pnl(t)
            flag   = None
            if sl_pct > 5:
                flag = f"wide SL {sl_pct:.1f}%"
            elif stage == 0 and held_h > 48:
                flag = f"stage=0 {held_h:.0f}h"
            if flag:
                open_flags.append(f"  ⚠ {ticker} {action} — {flag} ({fp(pv)})")

        # ── Assemble message ─────────────────────────────────────────────────
        date_str = now.strftime("%d %b %H:%M UTC")
        lines = [
            f"*Agent Trader — P&L Digest [{date_str}]*",
            "",
            "*TREND (gesloten trades)*",
            f"`{hdr}`",
            f"`{r_n}`",
            f"`{r_wr}`",
            f"`{r_pnl}`",
            f"`{r_pf}`",
            "",
            "*CATEGORIE (L3d)*",
        ] + cat_lines + [
            "",
            "*CLOSE REASONS (L3d)*",
        ] + reason_lines + [
            "",
            "*RICHTING (L3d)*",
        ] + dir_lines

        if anomalies:
            lines += ["", "*OPVALLEND*"] + [f"  • {a}" for a in anomalies]

        open_header = f"*OPEN ({len(open_t)}x | unrealized: {fp(open_unrealized)})*"
        lines += ["", open_header]
        lines += open_flags if open_flags else ["  — geen risico-vlaggen"]

        # ── ShadowBook: virtual-outcome bands (signal quality at scan volume) ─
        try:
            with open("shadow_report.json", "r", encoding="utf-8") as f:
                shadow = json.load(f)
            ov = shadow.get("overall", {})
            if ov.get("n", 0) > 0:
                lines += [
                    "",
                    f"*SHADOW (virtueel, {shadow.get('window_days', 14)}d, "
                    f"n={ov['n']}, open={shadow.get('open_count', 0)})*",
                    f"  Totaal: WR {ov.get('wr', 0):.0f}% | avg {ov.get('avg_pnl_pct', 0):+.2f}%",
                ]
                for band, s in (shadow.get("by_band") or {}).items():
                    if s.get("n", 0) >= 3:
                        lines.append(
                            f"  band {band}: {s['n']}x | WR {s.get('wr', 0):.0f}% | "
                            f"avg {s.get('avg_pnl_pct', 0):+.2f}%"
                        )
                for d, s in (shadow.get("by_direction") or {}).items():
                    if s.get("n", 0) >= 3:
                        lines.append(
                            f"  {d}: {s['n']}x | WR {s.get('wr', 0):.0f}% | "
                            f"avg {s.get('avg_pnl_pct', 0):+.2f}%"
                        )
        except Exception:
            pass  # no shadow data yet — section simply absent

        self._sent_alerts[alert_key] = now
        self._send_telegram("\n".join(lines))
        logger.info("SwarmMonitor: P&L digest (trend view) sent via Telegram")

    # ──────────────────────────────────────────
    # Check 12b: Sustained performance degradation — standalone, calendar-independent
    # ──────────────────────────────────────────

    def _check_sustained_degradation(self, now: datetime):
        """
        Fires a standalone, high-visibility Telegram alert when rolling 7-day
        profit factor drops below threshold on a real sample — independent of
        any experiment's review schedule. See class docstring note above
        PF_DEGRADATION_MIN_N_7D for why this exists.
        """
        try:
            if not os.path.exists("trade_log.json"):
                return
            with open("trade_log.json", "r", encoding="utf-8-sig") as f:
                trades = json.load(f)
        except Exception as e:
            logger.debug(f"SwarmMonitor: sustained_degradation could not read trade_log.json: {e}")
            return

        real = [t for t in trades if t.get("close_reason") not in ("HL_HISTORY_IMPORT", "GHOST_POSITION_SYNC")]
        closed = [t for t in real if t.get("status") == "CLOSED"]
        if not closed:
            return

        def _pnl(t):
            v = t.get("pnl_net")
            return float(v) if v is not None else float(t.get("pnl") or 0)

        def _exit_ts(t):
            et = t.get("exit_time")
            if et:
                try:
                    return datetime.fromisoformat(str(et).replace("Z", "+00:00")).timestamp()
                except Exception:
                    pass
            return float(t.get("entry_time") or 0)

        now_ts = now.timestamp()

        def window(days):
            lo = now_ts - days * 86400
            return [t for t in closed if _exit_ts(t) >= lo]

        def stats(subset):
            pnls = [_pnl(t) for t in subset]
            wins = [p for p in pnls if p > 0]
            loss = [p for p in pnls if p <= 0]
            n = len(pnls)
            wr = (len(wins) / n * 100) if n else 0.0
            gl = abs(sum(loss))
            pf = (sum(wins) / gl) if gl else (float("inf") if wins else 0.0)
            return {"n": n, "wr": wr, "pnl": sum(pnls), "pf": pf}

        s7 = stats(window(7))
        s30 = stats(window(30))

        if s7["n"] < self.PF_DEGRADATION_MIN_N_7D:
            return  # not enough recent trades to trust the signal
        if s7["pf"] >= self.PF_DEGRADATION_PF_THRESHOLD:
            return  # healthy — nothing to escalate

        alert_key = "sustained_degradation"
        last_sent = self._sent_alerts.get(alert_key)
        if last_sent and (now - last_sent).total_seconds() < self.PF_DEGRADATION_ALERT_COOLDOWN_SEC:
            return

        baseline_note = (
            f"30d-baseline: PF {s30['pf']:.2f} | WR {s30['wr']:.0f}% (n={s30['n']})"
            if s30["n"] >= self.PF_DEGRADATION_MIN_N_30D
            else "30d-baseline: onvoldoende data"
        )
        self._sent_alerts[alert_key] = now
        msg = (
            f"🚨 AANHOUDENDE ONDERPRESTATIE — swarm verliest structureel geld\n\n"
            f"Laatste 7 dagen: {s7['n']} trades | WR {s7['wr']:.0f}% | "
            f"PF {s7['pf']:.2f} | netto {'+' if s7['pnl']>=0 else ''}${s7['pnl']:.2f}\n"
            f"{baseline_note}\n\n"
            f"Dit vraagt om een blik NU — los van welk experiment loopt of wanneer "
            f"de volgende geplande review staat. Overweeg CircuitBreaker.pause_system() "
            f"als het aanhoudt."
        )
        self._send_telegram(msg)
        logger.warning(
            f"[SwarmMonitor] Sustained degradation alert: 7d PF={s7['pf']:.2f} n={s7['n']}"
        )

    # ──────────────────────────────────────────
    # Check 13: Health heartbeat (every 4h)
    # ──────────────────────────────────────────

    HEARTBEAT_INTERVAL_SEC = 4 * 3600

    def _build_heartbeat_lines(self, now: datetime) -> list[str]:
        """Build heartbeat message lines. Returns list of strings."""
        lines = [f"🏥 *Swarm Health — {now.strftime('%d %b %H:%M UTC')}*", ""]
        blockers = []

        # Balance & free margin
        try:
            if self.exchange_client:
                bal  = self.exchange_client.get_balance()
                free = self.exchange_client.get_free_margin()
                free_pct = free / bal * 100 if bal > 0 else 0
                lines.append(f"💰 Balance: ${bal:.2f} | Free: ${free:.2f} ({free_pct:.0f}%)")
        except Exception:
            lines.append("💰 Balance: unavailable")

        # Drawdown
        try:
            with open("portfolio_peak.json") as f:
                peak_data = json.load(f)
            peak_eq = float(peak_data.get("peak_equity", 0))
            if peak_eq > 0 and self.exchange_client:
                bal = self.exchange_client.get_balance()
                # Include capital in yield protocols (Aave, Morpho, etc.) so treasury
                # redeployments don't show as false drawdowns — mirrors risk_manager logic.
                try:
                    from utils.treasury_executor import get_total_yield_balance, _TREASURY_WALLET
                    bal += get_total_yield_balance(_TREASURY_WALLET)
                except Exception:
                    pass
                dd  = (peak_eq - bal) / peak_eq * 100
                dd_icon = "✅" if dd < 10 else ("⚠️" if dd < 15 else "🔴")
                lines.append(f"{dd_icon} Drawdown: {dd:.1f}% (peak ${peak_eq:.0f}, limit 15%)")
                if dd >= 15:
                    blockers.append(f"Drawdown {dd:.1f}% ≥ 15% — TRADES GEBLOKKEERD")
        except Exception:
            pass

        # Circuit breaker
        try:
            with open("cb_state.json") as f:
                cb = json.load(f)
            if cb.get("paused"):
                lines.append(f"🔴 CircuitBreaker: GEPAUZEERD ({cb.get('reason', '?')})")
                blockers.append(f"CircuitBreaker gepauzeerd: {cb.get('reason', '?')}")
            else:
                lines.append("✅ CircuitBreaker: open")
        except Exception:
            lines.append("✅ CircuitBreaker: open")

        # Open trades & recent WR
        try:
            with open("trade_log.json") as f:
                raw = json.load(f)
            trades = list(raw.values()) if isinstance(raw, dict) else raw
            open_t   = [t for t in trades if t.get("status") == "OPEN" and not t.get("harvest")]
            closed   = [
                t for t in trades
                if t.get("status") == "CLOSED"
                and t.get("pnl") is not None
                and not str(t.get("id", "")).startswith("RECOVERED_")
                and not t.get("harvest")
            ]
            cutoff   = now.timestamp() - 30 * 86400
            closed30 = [t for t in closed if float(t.get("entry_time") or 0) >= cutoff]
            wr = (
                sum(1 for t in closed30 if (t.get("pnl") or 0) > 0) / len(closed30) * 100
                if closed30 else 0
            )
            lines.append(f"📊 Open trades: {len(open_t)} | WR (30d): {wr:.0f}% ({len(closed30)} trades)")
        except Exception:
            lines.append("📊 Trades: unavailable")

        # Auto-params
        try:
            with open("config/auto_params.json") as f:
                params = json.load(f)
            score_t   = float(params.get("score_threshold", 0))
            prefilter = float(params.get("tech_prefilter_min", 0))
            lines.append(f"⚙️ Auto-params: score={score_t:.2f} | prefilter={prefilter:.2f}")
            if score_t >= 0.47:
                blockers.append(f"score_threshold={score_t:.2f} ≥ 0.47 — dreigt deadlock")
        except Exception:
            pass

        # Treasury yield + wallet
        try:
            with open("treasury_state.json") as f:
                ts = json.load(f)
            total_yield   = float(ts.get("total_yield", 0))
            treasury_usdc = float(ts.get("treasury_wallet_usdc", 0))
            ts_age_h = (now.timestamp() - datetime.fromisoformat(ts["timestamp"].replace("Z", "+00:00")).timestamp()) / 3600
            stale = " ⚠️ STALE" if ts_age_h > 3 else ""
            lines.append(f"🏦 Yield: ${total_yield:.0f} | Treasury wallet: ${treasury_usdc:.0f}{stale}")
        except Exception:
            lines.append("🏦 Treasury: unavailable")

        # Pending/in-flight proposals
        try:
            with open("treasury_proposals.json") as f:
                proposals = json.load(f)
            pending  = [p for p in proposals if p.get("status") == "PENDING"]
            inflight = [p for p in proposals if p.get("status") in {
                "APPROVED", "SWITCHING", "WITHDRAWING", "BRIDGED", "REBALANCING"
            }]
            parts = []
            if pending:
                parts.append(f"{len(pending)} PENDING")
            if inflight:
                parts.append(f"{len(inflight)} in-flight")
            if parts:
                lines.append(f"📋 Proposals: {', '.join(parts)}")
                if pending:
                    pids = ", ".join(p.get("id", "?") for p in pending[:3])
                    lines.append(f"   `/approve {pending[0].get('id','?')}` om te activeren")
        except Exception:
            pass

        # Blockers summary
        lines.append("")
        if blockers:
            lines.append("⛔ *BLOCKERS:*")
            for b in blockers:
                lines.append(f"  • {b}")
        else:
            lines.append("✅ Geen actieve blockers")

        return lines

    def _check_heartbeat(self, now: datetime):
        """Send health heartbeat every 4 hours."""
        if not _telegram_token() or not _telegram_chat_id():
            return
        alert_key = "health_heartbeat"
        last_sent = self._sent_alerts.get(alert_key)
        if last_sent and (now - last_sent).total_seconds() < self.HEARTBEAT_INTERVAL_SEC:
            return
        self._sent_alerts[alert_key] = now
        self._send_telegram("\n".join(self._build_heartbeat_lines(now)))
        logger.info("SwarmMonitor: health heartbeat sent")

    # ──────────────────────────────────────────
    # Check 14: Stuck treasury proposals
    # ──────────────────────────────────────────

    STUCK_PENDING_H  = 24
    STUCK_APPROVED_H = 6
    STUCK_COOLDOWN_SEC = 6 * 3600

    def _check_stuck_proposals(self, now: datetime):
        """Alert on proposals stuck in PENDING >24h or in-flight >6h without advancing."""
        try:
            with open("treasury_proposals.json") as f:
                proposals = json.load(f)
        except Exception:
            return

        stuck = []
        for p in proposals:
            status = p.get("status", "")
            created = p.get("created_at", "")
            if not created:
                continue
            try:
                age_h = (
                    now.timestamp()
                    - datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
                ) / 3600
            except Exception:
                continue

            if status == "PENDING" and age_h > self.STUCK_PENDING_H:
                stuck.append((p.get("id", "?"), status, age_h, p.get("title", "")))
            # NEEDS_MANUAL_WITHDRAWAL blokkeert alle yield-bewegingen tot hij verloopt:
            # nooit stil laten hangen (A1-hertoets kasbeheer 2026-09-15).
            elif status in {"APPROVED", "SWITCHING", "WITHDRAWING", "BRIDGED", "REBALANCING",
                            "NEEDS_MANUAL_WITHDRAWAL",
                            # Sinds 2026-09-16 blokkeren deze twee ook alle yield-bewegingen
                            # (_REBALANCE_ONDERWEG), dus ze mogen niet stil blijven hangen.
                            "BRIDGE_BACK_NEEDED", "BRIDGING_TO_HL"} and age_h > self.STUCK_APPROVED_H:
                stuck.append((p.get("id", "?"), status, age_h, p.get("title", "")))

        if not stuck:
            return

        alert_key = "stuck_proposals"
        last_sent = self._sent_alerts.get(alert_key)
        if last_sent and (now - last_sent).total_seconds() < self.STUCK_COOLDOWN_SEC:
            return

        self._sent_alerts[alert_key] = now
        lines = ["⏰ *Treasury: Vastgelopen voorstellen*", ""]
        for pid, status, age_h, title in stuck:
            lines.append(f"• `{pid}` [{status}] {age_h:.0f}h — {title[:60]}")
            if status == "PENDING":
                lines.append(f"  → `/approve {pid}` om te activeren")
        if _telegram_token() and _telegram_chat_id():
            self._send_telegram("\n".join(lines))
        logger.warning(f"SwarmMonitor: {len(stuck)} stuck proposal(s)")

    # ──────────────────────────────────────────
    # Check 25: gestrand rebalance-geld (alleen melden)
    # ──────────────────────────────────────────

    GESTRAND_MAX_DAGEN = 14           # ouder = dood record, alleen een INFO-regel
    GESTRAND_HERHAAL_SEC = 24 * 3600  # tweede en laatste melding pas na 24 uur
    GESTRAND_BRIDGE_MIN_USD = 10.0    # daaronder valt er niets meer te bridgen
    GESTRAND_POGING_SEC = 3600        # na een mislukte melding hooguit 1× per uur opnieuw
    GESTRAND_METING_SEC = 6 * 3600    # saldo hooguit 1× per 6u meten als er niets te melden is
    GESTRAND_LANG_SEC = 72 * 3600     # daarna nog hooguit elke 3 dagen, mits er geld ligt
    GESTRAND_HERHAAL_MIN_USD = 100.0  # onder dit bedrag is doorzeuren de moeite niet waard
    #   (let op: onder _MIN_DEPLOY_USD ruimt géén enkel pad het op — het blijft liggen)
    # Daarna alleen INFO: hooguit twee meldingen per voorstel (sleutels ":1" en ":2"),
    # anders levert één gebeurtenis er veertien op (A1-audit 2026-09-16, ronde 2).

    def _check_gestrand_rebalance_geld(self, now: datetime):
        """Meldt een rebalance die faalde ná de Aave-opname. Alleen melden, geen actie.

        Meldt op de **gebeurtenis**, niet op het wallet-saldo. In beide echte incidenten
        (18-07 en 23-07) was het geld binnen een minuut al door een concurrerende deploy
        naar Aave teruggeduwd, dus de wallet was leeg — een saldo-drempel had daar niets
        gezien (A1-audit 2026-09-16). Het saldo staat er als veld bij, met onderscheid
        tussen $0 en onmeetbaar: `get_arb_usdc_balance` slikt RPC-fouten in als nul, dus
        die gebruiken we hier bewust niet.

        Een eerdere versie die dit geld automatisch naar HL stuurde kreeg A1-STOP; de
        voorwaarden voor die herbouw staan in docs/audits/2026-09-16-zes-bevindingen.md.
        """
        try:
            with open("treasury_proposals.json") as f:
                proposals = json.load(f)
        except Exception:
            return
        if isinstance(proposals, dict):
            proposals = proposals.get("proposals", [])

        def _tijd(waarde):
            try:
                t = datetime.fromisoformat(str(waarde).replace("Z", "+00:00"))
                return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t
            except Exception:
                return None

        # Een latere GESLAAGDE rebalance betekent dat het margeprobleem is opgelost; dan is
        # doormelden ruis (A1-audit 2026-09-16: 14 meldingen voor één gebeurtenis).
        opgelost_na = [t for t in (
            _tijd(q.get("completed_at") or q.get("aave_withdrawn_at"))
            for q in proposals
            if isinstance(q, dict) and q.get("type") == "REBALANCE" and q.get("status") == "COMPLETED"
        ) if t is not None]

        kandidaten, oud, scheef, mogelijk_opgelost = [], [], [], []
        for p in proposals:
            if not isinstance(p, dict):
                continue
            if (p.get("type") != "REBALANCE" or p.get("status") != "FAILED"
                    or not p.get("aave_withdrawn_at") or p.get("completed_at")):
                continue
            t = _tijd(p.get("aave_withdrawn_at"))
            if t is None:
                continue
            dagen = (now - t).total_seconds() / 86400.0
            if dagen < 0:                       # klokscheefheid of toekomstige stempel
                scheef.append((p, dagen))
            elif dagen > self.GESTRAND_MAX_DAGEN:
                oud.append((p, dagen))
            elif any(k > t for k in opgelost_na):
                mogelijk_opgelost.append((p, dagen))
            else:
                kandidaten.append((p, dagen))

        for naam, lijst in (("ouder dan %d dagen" % self.GESTRAND_MAX_DAGEN, oud),
                            ("met een tijdstempel in de toekomst", scheef)):
            if lijst:
                logger.info(
                    "SwarmMonitor: %d gestrande rebalance(s) %s — niet gemeld: %s",
                    len(lijst), naam,
                    ", ".join("%s (%.0fd)" % (q.get("id") or "zonder id", d) for q, d in lijst),
                )
        if not (kandidaten or mogelijk_opgelost):
            return

        saldi = {}

        def _meet(adres):
            """(tekst, bedrag) — bedrag is None als het saldo onmeetbaar is."""
            if not adres:
                return ("niet gemeten", None)
            if adres not in saldi:
                try:
                    from utils.treasury_executor import (_rpc, _USDC_ARB, _encode_balance_of,
                                                         _USDC_DECIMALS)
                    ruw = _rpc("eth_call",
                               [{"to": _USDC_ARB, "data": _encode_balance_of(adres)}, "latest"])
                    bedrag = int(ruw, 16) / 10 ** _USDC_DECIMALS
                    saldi[adres] = ("$%.2f" % bedrag, bedrag)
                except Exception as e:
                    logger.warning(f"SwarmMonitor: saldo {str(adres)[:10]}… onmeetbaar: {e}")
                    saldi[adres] = ("onmeetbaar", None)
            return saldi[adres]

        # Eén definitie van het vault-adres, gedeeld met kasbeheer (env → SDK → REST, nooit
        # HL_WALLET_ADDRESS). Een eigen kopie hier liep al uit de pas: hij miste de REST-weg
        # (A1-audit 2026-09-17).
        from utils.treasury_executor import _TREASURY_WALLET, _vault_adres
        vault = _vault_adres()

        # De MEEST RECENTE stranding hoort bij de huidige situatie; het oudste record
        # noemen zou een bedrag melden dat nergens bij hoort (A1-audit 2026-09-16).
        alle = kandidaten + mogelijk_opgelost
        p, dagen = min(alle, key=lambda k: k[1])
        mogelijk_klaar = any(q is p for q, _ in mogelijk_opgelost)
        basis = "gestrand_rebalance_geld:%s" % (p.get("id") or p.get("aave_withdrawn_at"))
        naam = p.get("id") or "voorstel zonder id"

        # ── Tijdpoort vóór de meting ──────────────────────────────────────────
        # Meten kost twee eth_calls; stond dat vóór de cooldown, dan liep dat op tot ~8.000
        # calls per 14 dagen, ook bij nul meldingen (A1-audit ronde 4). Dus eerst bepalen
        # of er überhaupt iets te melden kán zijn.
        eerste = self._sent_alerts.get(basis + ":1")
        tweede = self._sent_alerts.get(basis + ":2")
        herhaald = self._sent_alerts.get(basis + ":h")
        if not eerste:
            beurt = ":1"
        elif not tweede:
            beurt = ":2" if (now - eerste).total_seconds() >= self.GESTRAND_HERHAAL_SEC else None
        else:
            laatste = herhaald or tweede
            beurt = ":h" if (now - laatste).total_seconds() >= self.GESTRAND_LANG_SEC else None
        if beurt is None:
            return
        # Mislukte melding: niet stempelen (dan zou hij 24u zwijgen), maar wél afremmen.
        poging = self._sent_alerts.get(basis + ":poging")
        if poging and (now - poging).total_seconds() < self.GESTRAND_POGING_SEC:
            return
        # En na een meting die niets opleverde: hooguit elke 6 uur opnieuw meten.
        meting = self._sent_alerts.get(basis + ":meting")
        if meting and (now - meting).total_seconds() < self.GESTRAND_METING_SEC:
            return

        t_tekst, t_bedrag = _meet(_TREASURY_WALLET)
        v_tekst, v_bedrag = _meet(vault)
        totaal = None if (t_bedrag is None or v_bedrag is None) else t_bedrag + v_bedrag

        # Een latere GESLAAGDE rebalance bewijst niets over geld op de treasury-wallet: de
        # bridge leegt alleen het vault-adres, en onder _MIN_DEPLOY_USD ($100) raakt ook het
        # deploy-pad het niet aan. Afsluiten mag dus alleen op een GEMETEN saldo.
        if mogelijk_klaar and totaal is not None and totaal < self.GESTRAND_BRIDGE_MIN_USD:
            logger.info(
                "SwarmMonitor: gestrande rebalance %s afgesloten — latere rebalance geslaagd "
                "en saldo treasury %s + vault %s", naam, t_tekst, v_tekst,
            )
            self._sent_alerts[basis + ":meting"] = now
            return

        # Derde en latere melding alleen zolang er echt geld ligt. Onmeetbaar is GEEN "te
        # weinig": dan blijft hij melden, net als bij het afsluiten hierboven — anders
        # zwijgt hij permanent zodra de RPC of het vault-adres een dag wegvalt (A1-audit
        # ronde 5). En onder $100 is doorzeuren niet de moeite; níét omdat een ander pad
        # het opruimt, want onder _MIN_DEPLOY_USD doet niets dat.
        if beurt == ":h" and totaal is not None and totaal < self.GESTRAND_HERHAAL_MIN_USD:
            logger.info(
                "SwarmMonitor: gestrande rebalance %s blijft open, saldo treasury %s + vault %s "
                "— geen herhaalmelding", naam, t_tekst, v_tekst,
            )
            self._sent_alerts[basis + ":meting"] = now
            return

        bedrag = float(p.get("amount_usd") or 0.0)
        extra = ("\n(%d gestrande voorstellen; dit is de meest recente)" % len(alle)
                 if len(alle) > 1 else "")
        kop = "rebalance-bridge niet bevestigd" if beurt == ":1" else "herinnering"
        gelukt = self._send_telegram(
            f"⚠️ *Treasury: {kop}*\n"
            f"`{naam}` haalde ${bedrag:.0f} uit Aave ({dagen:.1f} dagen geleden); "
            f"de bridge naar HL is niet bevestigd.{extra}\n"
            f"Treasury wallet …{_TREASURY_WALLET[-4:]}: {t_tekst} · "
            f"vault-Arb …{(vault[-4:] if vault else 'onbekend')}: {v_tekst}\n\n"
            f"Hoogstens ${bedrag:.0f} hoort bij dít voorstel. Het geld kan op een van deze "
            f"adressen staan, al terug in Aave zijn, óf tóch op HL zijn aangekomen (de "
            f"bevestiging kan verlopen zijn). Controleer dat vóór je iets bridget — "
            f"kasbeheer doet hier zelf niets mee."
        )
        # Alleen stempelen als de melding echt weg is: anders geeft een mislukte melding
        # 24 uur stilte (A1-audit 2026-09-16, ronde 2).
        if gelukt:
            self._sent_alerts[basis + beurt] = now
        else:
            self._sent_alerts[basis + ":poging"] = now
        logger.warning(
            "SwarmMonitor: gestrande rebalance %s ($%.2f, %.1f dagen), melding %s verstuurd=%s",
            naam, bedrag, dagen, beurt, bool(gelukt),
        )

    # ──────────────────────────────────────────
    # Check 26: ETH voor gas (alleen melden)
    # ──────────────────────────────────────────

    # De grens is een AANTAL transacties, geen vast ETH-bedrag: na de bijvulling van 17-09
    # houdt de hoofdwallet ~0,000147 ETH over (~27 bridges); een vaste 0,00015 zou daar
    # meteen en blijvend alarm geven. Kosten per transactie, het aantal en de reserve van
    # de hoofdwallet komen uit treasury_executor — één plek, zodat bijvullen, de
    # REBALANCE-voorcontrole en deze check dezelfde grens gebruiken (A1-audit 2026-09-17).
    GAS_ROLLEN = (
        # rol, naam voor Bart (docs/NAMEN.md), wat er stopt als het op is
        ("treasury", "treasury-wallet", "kasbeheer: Aave/Fluid-opnames en -stortingen"),
        ("vault", "hoofdwallet", "bridges naar Hyperliquid (REBALANCE, FUND_TRADING)"),
    )
    GAS_HERSTEL_FACTOR = 1.5          # pas weer 'goed' boven grens × 1,5 — geen melding per schommeling
    GAS_METING_SEC = 3600             # saldo hooguit 1× per uur meten
    GAS_HERHAAL_SEC = 72 * 3600       # zolang het laag blijft: hooguit elke 3 dagen opnieuw
    GAS_ONMEETBAAR_SEC = 24 * 3600    # zo lang onmeetbaar → één melding (daarna elke 3 dagen)
    # Een mislukte melding wordt niet gestempeld; de uurpoort op de meting remt de
    # volgende poging al af.

    def _check_eth_gas(self, now: datetime):
        """Waarschuwt vóórdat kasbeheer of een bridge op gebrek aan gas vastloopt.

        `_check_eth_gas` in treasury_executor blokkeert elke transactie onder
        `_MIN_ETH_FOR_GAS`. Zonder deze check blijkt dat pas midden in een beweging —
        bij een REBALANCE ná de Aave-opname, precies het patroon van gestrand geld
        (A2-audit gasbijvulling 2026-09-16, "gemiste kans").

        Onmeetbaar is geen 'genoeg' en ook geen 'op': de bestaande staat blijft staan,
        en pas na een dag zonder meting volgt één melding.
        """
        vorige = self._sent_alerts.get("eth_gas:gemeten")
        if vorige and (now - vorige).total_seconds() < self.GAS_METING_SEC:
            return
        self._sent_alerts["eth_gas:gemeten"] = now

        from utils.treasury_executor import (_GAS_KOSTEN_AAVE_ETH, _GAS_KOSTEN_BRIDGE_ETH,
                                             _GAS_WAARSCHUW_TX, _HOOFDWALLET_RESERVE_ETH,
                                             _MIN_ETH_FOR_GAS, _TREASURY_WALLET, _rpc,
                                             _vault_adres)
        kosten = {"treasury": _GAS_KOSTEN_AAVE_ETH, "vault": _GAS_KOSTEN_BRIDGE_ETH}
        adressen = {"treasury": _TREASURY_WALLET, "vault": _vault_adres()}

        saldi = {}
        for rol, _naam, _wat in self.GAS_ROLLEN:
            adres = adressen.get(rol)
            saldi[rol] = None
            if not adres:
                logger.warning("SwarmMonitor: ETH-saldo %s onmeetbaar — adres onbekend", rol)
                continue
            try:
                saldi[rol] = int(_rpc("eth_getBalance", [adres, "latest"]), 16) / 10 ** 18
            except Exception as e:
                logger.warning(f"SwarmMonitor: ETH-saldo {rol} onmeetbaar: {e}")

        for rol, naam, wat in self.GAS_ROLLEN:
            saldo, adres = saldi[rol], adressen.get(rol) or ""
            if saldo is None:
                self._eth_gas_onmeetbaar(rol, naam, wat, now)
                continue
            self._sent_alerts.pop(f"eth_gas_onmeetbaar:{rol}:sinds", None)
            self._sent_alerts.pop(f"eth_gas_onmeetbaar:{rol}", None)

            ruimte = max(0.0, (saldo - _MIN_ETH_FOR_GAS) / kosten[rol])
            sleutel = f"eth_gas_laag:{rol}"
            if ruimte >= _GAS_WAARSCHUW_TX * self.GAS_HERSTEL_FACTOR:
                if self._sent_alerts.pop(sleutel, None):
                    logger.info("SwarmMonitor: ETH-saldo %s weer voldoende (%.6f ETH)", rol, saldo)
                continue
            if ruimte >= _GAS_WAARSCHUW_TX:
                continue     # tussen grens en herstel: staat laten zoals hij is

            gemeld = self._sent_alerts.get(sleutel)
            if gemeld and (now - gemeld).total_seconds() < self.GAS_HERHAAL_SEC:
                continue

            if rol == "treasury":
                hoofd = saldi.get("vault")
                if hoofd is None:
                    oplossing = "Of de hoofdwallet kan bijvullen, is nu onbekend (saldo onmeetbaar)."
                elif hoofd - _HOOFDWALLET_RESERVE_ETH >= _GAS_WAARSCHUW_TX * _GAS_KOSTEN_AAVE_ETH:
                    oplossing = (f"De hoofdwallet kan {hoofd - _HOOFDWALLET_RESERVE_ETH:.6f} ETH missen: "
                                 "intern bijvullen met `stuur_eth_voor_gas` (vraagt een A2-GO).")
                else:
                    oplossing = ("De hoofdwallet kan niets missen zonder zelf in gebrek te komen: "
                                 "dit vraagt nieuw ETH, dus een besluit van Bart.")
            else:
                oplossing = ("De hoofdwallet is zelf de bron voor bijvullen: dit vraagt nieuw ETH, "
                             "dus een besluit van Bart.")
            op = "is OP" if ruimte < 1 else f"nog ~{ruimte:.0f} transacties"
            gelukt = self._send_telegram(
                f"⛽ Gas bijna op — {naam} …{adres[-4:]}: {saldo:.6f} ETH, {op} "
                f"voordat {wat} stopt (grens {_MIN_ETH_FOR_GAS} ETH).\n{oplossing}"
            )
            if gelukt:
                self._sent_alerts[sleutel] = now
            logger.warning(
                "SwarmMonitor: ETH-saldo %s laag (%.6f ETH, ~%.0f tx), melding verstuurd=%s",
                rol, saldo, ruimte, bool(gelukt),
            )

    def _eth_gas_onmeetbaar(self, rol: str, naam: str, wat: str, now: datetime):
        """Eén melding als een saldo een dag lang niet te meten is (A1-audit 2026-09-17)."""
        k_sinds = f"eth_gas_onmeetbaar:{rol}:sinds"
        k_melding = f"eth_gas_onmeetbaar:{rol}"
        sinds = self._sent_alerts.get(k_sinds)
        if sinds is None:
            self._sent_alerts[k_sinds] = now
            return
        if (now - sinds).total_seconds() < self.GAS_ONMEETBAAR_SEC:
            return
        gemeld = self._sent_alerts.get(k_melding)
        if gemeld and (now - gemeld).total_seconds() < self.GAS_HERHAAL_SEC:
            return
        uren = (now - sinds).total_seconds() / 3600
        if self._send_telegram(
            f"⛽ ETH-saldo van de {naam} al {uren:.0f} uur onmeetbaar. Een gastekort voor "
            f"{wat} zou nu pas midden in een beweging blijken. Controleer de RPC en het adres."
        ):
            self._sent_alerts[k_melding] = now

    # ──────────────────────────────────────────
    # Check 15: MONITOR deadlock per ticker
    # ──────────────────────────────────────────

    MONITOR_DEADLOCK_THRESHOLD = 50   # consecutive MONITOR cycles before alerting
    MONITOR_DEADLOCK_COOLDOWN_SEC = 6 * 3600

    def _check_monitor_deadlock(self, now: datetime):
        """Alert when a ticker has been stuck in MONITOR for too many consecutive cycles."""
        try:
            with open("ticker_state.json") as f:
                states = json.load(f)
        except Exception:
            return

        deadlocked = []
        for setup_id, state in states.items():
            if setup_id == "__ticker_cooldowns__" or not isinstance(state, dict):
                continue
            count = state.get("consecutive_monitor_count", 0)
            if count >= self.MONITOR_DEADLOCK_THRESHOLD:
                deadlocked.append((setup_id, count, state.get("last_score", 0.0)))

        if not deadlocked:
            return

        alert_key = "monitor_deadlock"
        last_sent = self._sent_alerts.get(alert_key)
        if last_sent and (now - last_sent).total_seconds() < self.MONITOR_DEADLOCK_COOLDOWN_SEC:
            return

        self._sent_alerts[alert_key] = now
        lines = ["⏸ *MONITOR Deadlock gedetecteerd*", ""]
        for sid, cnt, score in deadlocked[:5]:
            lines.append(f"• `{sid}` — {cnt} cycles, score={score:.2f}")
        if len(deadlocked) > 5:
            lines.append(f"  … en {len(deadlocked) - 5} meer")
        lines.append("\nAuto-promote wordt na 50 cycles getriggerd in main.py.")
        if _telegram_token() and _telegram_chat_id():
            self._send_telegram("\n".join(lines))
        logger.warning(f"SwarmMonitor: {len(deadlocked)} ticker(s) in MONITOR deadlock")

    # ──────────────────────────────────────────
    # Check 16: XYZ zero-execute detection
    # ──────────────────────────────────────────

    XYZ_ZERO_EXECUTE_WINDOW = 200  # decisions to look back
    XYZ_ZERO_EXECUTE_COOLDOWN_SEC = 12 * 3600  # max once per 12h

    def _check_xyz_zero_execute(self, now: datetime):
        """Alert when XYZ stocks have had 0 executes in the last N decisions.
        Only checks decisions from within US market hours (14:30–21:00 UTC Mon–Fri)
        to avoid false positives when the market is closed."""
        # Skip check when currently outside US market hours
        is_market_hours = (now.weekday() < 5 and 14 <= now.hour <= 20)
        if not is_market_hours:
            return

        try:
            with open("decision_history.json") as f:
                history = json.load(f)
        except Exception:
            return

        if not isinstance(history, list):
            return

        recent = history[-self.XYZ_ZERO_EXECUTE_WINDOW:]
        # Only include XYZ decisions with non-zero scores (market-hours analysis produces
        # scores > 0; closed-market NO_GO decisions have score=0.0)
        xyz_decisions = [
            d for d in recent
            if d.get("ticker", "").startswith("XYZ-") and abs(d.get("score", 0.0)) > 0.01
        ]

        if len(xyz_decisions) < 20:
            return  # Not enough market-hours data

        executes = sum(1 for d in xyz_decisions if d.get("next_step") == "BUILD_CASE")
        if executes > 0:
            return

        alert_key = "xyz_zero_execute"
        last_sent = self._sent_alerts.get(alert_key)
        if last_sent and (now - last_sent).total_seconds() < self.XYZ_ZERO_EXECUTE_COOLDOWN_SEC:
            return

        self._sent_alerts[alert_key] = now
        msg = (
            f"📉 *XYZ Stocks: 0 executes in last {len(xyz_decisions)} decisions*\n"
            f"Bekijk de SA-gate, market-hours skip en MONITOR deadlock in ticker_state.json."
        )
        if _telegram_token() and _telegram_chat_id():
            self._send_telegram(msg)
        logger.warning(f"SwarmMonitor: XYZ stocks — 0 executes in last {len(xyz_decisions)} decisions")

    # ──────────────────────────────────────────
    # Check 17: Treasury state staleness
    # ──────────────────────────────────────────

    TREASURY_STALE_HOURS = 3.0
    TREASURY_STALE_COOLDOWN_SEC = 4 * 3600

    def _check_treasury_staleness(self, now: datetime):
        """Alert when treasury_state.json hasn't been refreshed in TREASURY_STALE_HOURS."""
        try:
            with open("treasury_state.json") as f:
                state = json.load(f)
            ts_str = state.get("timestamp")
            if not ts_str:
                return
            ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            age_h = (now - ts).total_seconds() / 3600
        except Exception:
            return

        if age_h < self.TREASURY_STALE_HOURS:
            return

        alert_key = "treasury_stale"
        last_sent = self._sent_alerts.get(alert_key)
        if last_sent and (now - last_sent).total_seconds() < self.TREASURY_STALE_COOLDOWN_SEC:
            return

        self._sent_alerts[alert_key] = now
        msg = (
            f"⚠️ *Treasury state {age_h:.1f}h oud*\n"
            f"TreasuryAgent.run() vuurt bij cycle_count % 60 == 0. "
            f"Frequent deploys kunnen dit blokkeren."
        )
        if _telegram_token() and _telegram_chat_id():
            self._send_telegram(msg)
        logger.warning(f"SwarmMonitor: treasury_state.json is {age_h:.1f}h stale")

    # Check 19: HL API wallet expiry
    # Hyperliquid API wallets expire after 180 days. Warn at 170/175/180.
    _API_KEY_EXPIRY_DAYS   = 180
    _API_KEY_WARN_DAYS     = [170, 175, 180]
    _API_KEY_COOLDOWN_SEC  = 24 * 3600   # one alert per day per severity
    # Eenmaal verlopen verandert er niets meer tot iemand de sleutel vernieuwt; twee keer
    # per dag "URGENT" (11-12 t/m 15-12) maakte de melding ruis.
    _API_KEY_EXPIRED_COOLDOWN_SEC = 7 * 24 * 3600
    _SECRETS_META_FILE     = "config/secrets_meta.json"
    _API_KEY_DATE_CACHE_TTL = 6 * 3600   # re-query GCP at most every 6h
    _api_key_date_cache: "Optional[Tuple[float, datetime]]" = None

    def _get_api_key_created_at(self) -> "Optional[datetime]":
        """Return the creation date of the latest HL_PRIVATE_KEY version.

        Primary source: GCP Secret Manager (create_time of the latest version).
        This updates automatically on every secret rotation — no manual step needed.
        Fallback: secrets_meta.json (created_at field) for local dev without GCP.
        Result is cached for _API_KEY_DATE_CACHE_TTL seconds.
        """
        now_ts = time.time()
        if self._api_key_date_cache is not None:
            cache_ts, cached_dt = self._api_key_date_cache
            if now_ts - cache_ts < self._API_KEY_DATE_CACHE_TTL:
                return cached_dt

        # ── Try GCP Secret Manager first ──────────────────────────────────
        try:
            from google.cloud import secretmanager
            project_id = (
                os.getenv("GOOGLE_CLOUD_PROJECT")
                or os.getenv("GCP_PROJECT")
                or os.getenv("GCP_PROJECT_ID", "gen-lang-client-0441524375")
            )
            client = secretmanager.SecretManagerServiceClient()
            name = f"projects/{project_id}/secrets/HL_PRIVATE_KEY/versions/latest"
            version = client.get_secret_version(request={"name": name})
            ct = version.create_time
            # create_time is a protobuf Timestamp or already a datetime depending on library
            if hasattr(ct, "ToDatetime"):
                created = ct.ToDatetime()          # → naive UTC datetime
            else:
                created = ct.replace(tzinfo=None)  # already datetime, strip tz
            self._api_key_date_cache = (now_ts, created)
            return created
        except Exception as e:
            logger.debug(f"SwarmMonitor: GCP secret version date unavailable: {e}")

        # ── Fallback: secrets_meta.json ────────────────────────────────────
        try:
            with open(self._SECRETS_META_FILE) as f:
                meta = json.load(f)
            created_str = meta.get("hl_api_wallet", {}).get("created_at")
            if created_str:
                created = datetime.fromisoformat(created_str).replace(tzinfo=None)
                self._api_key_date_cache = (now_ts, created)
                return created
        except Exception:
            pass

        return None

    def _check_api_key_expiry(self, now: datetime):
        """Warn before the HL API wallet's 180-day expiry on Hyperliquid."""
        if now.tzinfo is not None:
            now = now.replace(tzinfo=None)

        created = self._get_api_key_created_at()
        if created is None:
            return  # source unavailable — skip silently

        age_days = (now - created).days
        if age_days < min(self._API_KEY_WARN_DAYS):
            return

        if age_days >= 180:
            severity  = "🚨 URGENT"
            days_left = 0
            cooldown  = self._API_KEY_EXPIRED_COOLDOWN_SEC
            alert_key = "api_key_expiry_urgent"
        elif age_days >= 175:
            severity  = "⚠️ DRINGEND"
            days_left = 180 - age_days
            cooldown  = self._API_KEY_COOLDOWN_SEC
            alert_key = "api_key_expiry_dringend"
        else:
            severity  = "⚠️ WAARSCHUWING"
            days_left = 180 - age_days
            cooldown  = self._API_KEY_COOLDOWN_SEC
            alert_key = "api_key_expiry_warning"

        last_sent = self._sent_alerts.get(alert_key)
        # Na een herstart zijn de stempels tijdzone-bewust (_load_alert_state) en is `now`
        # hier naief; zonder dit crashte de check na elke herstart (audit 15-12).
        if last_sent is not None and last_sent.tzinfo is not None:
            last_sent = last_sent.replace(tzinfo=None)
        if last_sent and (now - last_sent).total_seconds() < cooldown:
            return

        # Display address from meta file if available
        addr = ""
        try:
            with open(self._SECRETS_META_FILE) as f:
                addr = json.load(f).get("hl_api_wallet", {}).get("address", "")
        except Exception:
            pass
        short = f"{addr[:8]}…{addr[-6:]}" if len(addr) > 14 else (addr or "onbekend")
        days_msg = "VERLOPEN" if days_left == 0 else f"nog {days_left} dag(en)"
        msg = (
            f"{severity}: *HL API wallet loopt af*\n"
            f"Wallet `{short}` is {age_days} dagen oud ({days_msg}).\n\n"
            f"Raakt het kopen en verkopen van BTC/ETH (kopen en vasthouden), de funding-oogst "
            f"van het kasbeheer en de gepauzeerde handelsbot. Rente, overboekingen, de "
            f"dip-koper en de HYPE-basis werken door: die tekenen met een andere sleutel.\n\n"
            f"Stappen:\n"
            f"1. Maak nieuwe API wallet aan op Hyperliquid\n"
            f"2. Update `HL_WALLET_ADDRESS` + `HL_PRIVATE_KEY` in GCP Secret Manager\n"
            f"3. `docker restart agent_trader_swarm`"
        )
        # Pas stempelen als de melding weg is: met een wachttijd van een week zou een
        # mislukte verzending anders een week stilte geven.
        if not (_telegram_token() and _telegram_chat_id()) or self._send_telegram(msg):
            self._sent_alerts[alert_key] = now
        logger.warning(
            f"SwarmMonitor: HL API wallet {age_days}d oud "
            f"(limiet {self._API_KEY_EXPIRY_DAYS}d, {days_msg})"
        )

    # ──────────────────────────────────────────
    # Telegram command polling
    # ──────────────────────────────────────────

    _TELEGRAM_OFFSET_FILE = "monitor_telegram_offset.json"

    def _start_telegram_poll_thread(self):
        """Start background thread to receive Telegram commands via getUpdates."""
        if not _telegram_token() or not _telegram_chat_id():
            logger.info("SwarmMonitor: Telegram not configured — command polling disabled")
            return
        t = threading.Thread(target=self._telegram_poll_loop, daemon=True, name="TelegramPoll")
        t.start()
        logger.info("SwarmMonitor: Telegram command polling started")

    def _telegram_poll_loop(self):
        """Poll getUpdates every 30s for incoming commands."""
        offset = 0
        try:
            with open(self._TELEGRAM_OFFSET_FILE) as f:
                offset = json.load(f).get("offset", 0)
        except Exception:
            pass

        while self._running:
            try:
                updates = self._get_telegram_updates(offset)
                for upd in updates:
                    offset = upd["update_id"] + 1
                    self._dispatch_telegram_command(upd)
                try:
                    with open(self._TELEGRAM_OFFSET_FILE, "w") as f:
                        json.dump({"offset": offset}, f)
                except Exception:
                    pass
            except Exception as e:
                logger.debug(f"TelegramPoll: {e}")
            time.sleep(30)

    def _get_telegram_updates(self, offset: int) -> list:
        import urllib.request as _req, urllib.parse as _parse
        params = _parse.urlencode({
            "offset": offset, "timeout": 5,
            "allowed_updates": '["message"]',
        })
        url = f"https://api.telegram.org/bot{_telegram_token()}/getUpdates?{params}"
        with _req.urlopen(_req.Request(url), timeout=15) as resp:
            data = json.loads(resp.read())
        return data.get("result", []) if data.get("ok") else []

    def _dispatch_telegram_command(self, update: dict):
        msg = update.get("message") or update.get("edited_message")
        if not msg:
            return
        # Security: only from the configured chat
        if str(msg.get("chat", {}).get("id", "")) != str(_telegram_chat_id()):
            return
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return
        parts = text.split()
        cmd   = parts[0].lower().split("@")[0]
        args  = parts[1:]
        logger.info(f"TelegramPoll: command {cmd} args={args}")
        if cmd == "/approve" and args:
            self._cmd_approve(args[0])
        elif cmd == "/reject" and args:
            self._cmd_reject(args[0])
        elif cmd == "/proposals":
            self._cmd_proposals()
        elif cmd == "/status":
            self._cmd_status()
        elif cmd == "/themeapprove" and args:
            self._cmd_theme_approve(args[0])
        elif cmd == "/themeedit" and len(args) >= 2:
            self._cmd_theme_edit(args[0], args[1])
        elif cmd == "/themeignore" and args:
            self._cmd_theme_ignore(args[0])
        elif cmd == "/themelist":
            self._cmd_theme_list()
        elif cmd == "/help":
            self._cmd_help()
        else:
            self._send_telegram(f"Onbekend commando: `{cmd}`\nGebruik /help voor een overzicht.")

    # ──────────────────────────────────────────
    # Thematic Exposure Sleeve (EXP-008): nieuwe-ticker-classificatie goedkeuren
    # via de bestaande, altijd-actieve Telegram-poller — GEEN nieuwe getUpdates
    # consumer (die zou botsen met de bestaande stocks-poller/AutoExecutor,
    # zie EXP-008 in roadmap.json).
    # ──────────────────────────────────────────

    _THEMATIC_EXPOSURE_THEMES_FILE = "config/thematic_exposure_themes.json"

    def _load_theme_registry(self):
        with open(self._THEMATIC_EXPOSURE_THEMES_FILE) as f:
            return json.load(f)

    def _cmd_theme_approve(self, ticker: str):
        from utils.thematic_exposure_lab import approve_ticker
        ok, message = approve_ticker(ticker)
        self._send_telegram(f"✅ {message}" if ok else f"❌ {message}")
        if ok:
            logger.info(f"TelegramPoll: {ticker} thematic-exposure CONFIRMED via Telegram")

    def _cmd_theme_edit(self, ticker: str, theme_spec: str):
        """theme_spec: 'semiconductors:0.6,memory_storage:0.2'"""
        from utils.thematic_exposure_lab import edit_ticker
        ok, message = edit_ticker(ticker, theme_spec)
        self._send_telegram(f"✅ {message}" if ok else f"❌ {message}")
        if ok:
            logger.info(f"TelegramPoll: {ticker} thematic-exposure edited+CONFIRMED via Telegram")

    def _cmd_theme_ignore(self, ticker: str):
        from utils.thematic_exposure_lab import ignore_ticker
        ok, message = ignore_ticker(ticker)
        self._send_telegram(f"🚫 {message}" if ok else f"❌ {message}")
        if ok:
            logger.info(f"TelegramPoll: {ticker} thematic-exposure IGNORED via Telegram")

    def _cmd_theme_list(self):
        try:
            data = self._load_theme_registry()
        except Exception as e:
            self._send_telegram(f"❌ Kan {self._THEMATIC_EXPOSURE_THEMES_FILE} niet laden: {e}")
            return
        pending = [
            (t, e) for t, e in data.get("tickers", {}).items()
            if e.get("status") in ("PENDING_REVIEW", "PENDING_MANUAL")
        ]
        if not pending:
            self._send_telegram("📋 Geen tickers wachten op classificatie-review.")
            return
        lines = ["📋 *Thematic Exposure Sleeve — wacht op review*"]
        for ticker, entry in pending[:20]:
            if entry.get("themes"):
                themes_str = ", ".join(f"{k} ({v:.2f})" for k, v in entry["themes"].items())
                lines.append(f"  `{ticker}`: {themes_str}")
            else:
                lines.append(f"  `{ticker}`: geen voorstel — gebruik /themeedit")
        self._send_telegram("\n".join(lines))

    def _cmd_approve(self, proposal_id: str):
        try:
            with open("treasury_proposals.json") as f:
                proposals = json.load(f)
        except Exception as e:
            self._send_telegram(f"❌ Kan proposals niet laden: {e}")
            return
        for p in proposals:
            if p.get("id", "").upper() == proposal_id.upper():
                if p.get("status") != "PENDING":
                    self._send_telegram(
                        f"⚠️ `{proposal_id}` heeft status `{p.get('status')}` — "
                        f"alleen PENDING kan worden goedgekeurd."
                    )
                    return
                p["status"] = "APPROVED"
                p["approved_at"] = datetime.utcnow().isoformat()
                p["approved_via"] = "telegram"
                try:
                    with open("treasury_proposals.json", "w") as f:
                        json.dump(proposals, f, indent=2)
                    self._send_telegram(
                        f"✅ *`{proposal_id}` goedgekeurd*\n"
                        f"{p.get('title', '')}\n"
                        f"De executor pikt dit op binnen 5 min."
                    )
                    logger.info(f"TelegramPoll: {proposal_id} approved via Telegram")
                except Exception as e:
                    self._send_telegram(f"❌ Opslaan mislukt: {e}")
                return
        self._send_telegram(f"❌ Voorstel `{proposal_id}` niet gevonden.")

    def _cmd_reject(self, proposal_id: str):
        try:
            with open("treasury_proposals.json") as f:
                proposals = json.load(f)
        except Exception as e:
            self._send_telegram(f"❌ Kan proposals niet laden: {e}")
            return
        for p in proposals:
            if p.get("id", "").upper() == proposal_id.upper():
                if p.get("status") not in {"PENDING", "APPROVED"}:
                    self._send_telegram(
                        f"⚠️ `{proposal_id}` heeft status `{p.get('status')}` — kan niet worden afgewezen."
                    )
                    return
                p["status"] = "REJECTED"
                p["rejected_at"] = datetime.utcnow().isoformat()
                p["rejected_via"] = "telegram"
                try:
                    with open("treasury_proposals.json", "w") as f:
                        json.dump(proposals, f, indent=2)
                    self._send_telegram(f"🚫 `{proposal_id}` afgewezen.")
                    logger.info(f"TelegramPoll: {proposal_id} rejected via Telegram")
                except Exception as e:
                    self._send_telegram(f"❌ Opslaan mislukt: {e}")
                return
        self._send_telegram(f"❌ Voorstel `{proposal_id}` niet gevonden.")

    def _cmd_proposals(self):
        try:
            with open("treasury_proposals.json") as f:
                proposals = json.load(f)
        except Exception as e:
            self._send_telegram(f"❌ Kan proposals niet laden: {e}")
            return
        terminal = {"DEPLOYED", "COMPLETED", "REJECTED", "FAILED"}
        active = [p for p in proposals if p.get("status") not in terminal]
        if not active:
            self._send_telegram("📋 Geen actieve treasury voorstellen.")
            return
        lines = ["📋 *Actieve treasury voorstellen*", ""]
        for p in active[-10:]:
            status = p.get("status", "?")
            pid    = p.get("id", "?")
            title  = (p.get("title") or "")[:60]
            icon   = "⏳" if status == "PENDING" else "▶️"
            lines.append(f"{icon} `{pid}` [{status}]")
            lines.append(f"   {title}")
            if status == "PENDING":
                lines.append(f"   → `/approve {pid}` of `/reject {pid}`")
            lines.append("")
        self._send_telegram("\n".join(lines))

    def _cmd_status(self):
        now = datetime.now(timezone.utc)
        self._send_telegram("\n".join(self._build_heartbeat_lines(now)))

    def _cmd_help(self):
        self._send_telegram(
            "*Swarm Commands*\n\n"
            "/proposals — toon actieve treasury voorstellen\n"
            "/approve `<ID>` — keur een PENDING voorstel goed\n"
            "/reject `<ID>` — wijs een PENDING/APPROVED voorstel af\n"
            "/status — stuur een health snapshot\n\n"
            "*Thematic Exposure Sleeve*\n"
            "/themelist — tickers die wachten op classificatie-review\n"
            "/themeapprove `<ticker>` — accepteer het voorgestelde thema\n"
            "/themeedit `<ticker> thema:gewicht[,thema:gewicht]` — corrigeer + accepteer\n"
            "/themeignore `<ticker>` — sluit ticker uit van scoring/executie\n\n"
            "/help — dit menu"
        )

    # ──────────────────────────────────────────
    # Alert state persistence (survive restarts)
    # ──────────────────────────────────────────

    def _load_alert_state(self):
        """Load persisted _sent_alerts from disk so cooldowns survive container restarts."""
        try:
            if not os.path.exists(self.ALERT_STATE_FILE):
                return
            with open(self.ALERT_STATE_FILE, "r") as f:
                raw = json.load(f)
            loaded = 0
            for k, v in raw.items():
                try:
                    dt = datetime.fromisoformat(v)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    self._sent_alerts[k] = dt
                    loaded += 1
                except Exception:
                    pass
            logger.info(f"SwarmMonitor: loaded {loaded} alert states from disk")
        except Exception as e:
            logger.warning(f"SwarmMonitor: could not load alert state: {e}")

    def _save_alert_state(self):
        """Persist _sent_alerts to disk so cooldowns survive container restarts."""
        try:
            serializable = {
                k: v.isoformat() if isinstance(v, datetime) else str(v)
                for k, v in self._sent_alerts.items()
            }
            with open(self.ALERT_STATE_FILE, "w") as f:
                json.dump(serializable, f, indent=2)
        except Exception as e:
            logger.warning(f"SwarmMonitor: could not save alert state: {e}")

    # ──────────────────────────────────────────
    # Supabase persistence
    # ──────────────────────────────────────────

    def _report_to_supabase(self, status: str, meta: Dict, error_summary: Optional[str]):
        """Write SwarmMonitor's own health record to Supabase."""
        if not self.db:
            return
        try:
            self.db.update_swarm_health(
                agent_name="SwarmMonitor",
                status=status,
                task=meta.get("current_task", "Monitoring"),
                reasoning=meta.get("last_activity", ""),
                meta=meta,
                cycle_count=self._check_count,
                last_error=error_summary,
            )
        except Exception as e:
            logger.warning(f"SwarmMonitor: failed to persist to Supabase: {e}")

    # ──────────────────────────────────────────
    # Telegram alerts (with deduplication)
    # ──────────────────────────────────────────

    def _maybe_send_telegram_alert(self, findings: List[Dict]):
        """Send a Telegram alert for new/recurring issues, respecting cooldown."""
        if not _telegram_token() or not _telegram_chat_id():
            return

        now = datetime.now(timezone.utc)

        # Build one message per unique alert_key
        new_findings = []
        for f in findings:
            key = f"{f['type']}:{f.get('agent', '')}"
            last_sent = self._sent_alerts.get(key)
            if last_sent is None or (now - last_sent).total_seconds() > ALERT_COOLDOWN_SEC:
                new_findings.append(f)
                self._sent_alerts[key] = now

        if not new_findings:
            return  # All already alerted recently

        # Build message
        lines = ["🚨 *Swarm Monitor Alert*", f"_Detected at {now.strftime('%H:%M UTC')}_", ""]
        for f in new_findings:
            sev_emoji = "🔴" if f["severity"] == "HIGH" else "🟡"
            # Escape the interpolated fields: none of them is meant as opmaak,
            # and one unpaired _ or * costs the entire batch (zie _send_telegram).
            agent = str(f.get("agent", "?")).replace("`", "")
            lines.append(f"{sev_emoji} *{_md_escape(f['type'])}* — `{agent}`")
            lines.append(f"   {_md_escape(str(f['message'])[:200])}")
            if "detail" in f:
                detail = str(f["detail"])[:1500].replace("`", "")
                lines.append(f"```\n{detail}\n```")
            lines.append("")

        message = "\n".join(lines)
        self._send_telegram(message)

    def _send_telegram(self, text: str):
        """Send message via Telegram Bot API.

        Telegram's legacy Markdown parser rejects the ENTIRE message with HTTP
        400 on one unpaired `_` or `*`. Alert types are SCREAMING_SNAKE
        (DB_ERROR, NO_OUTPUT, AGENT_STALE), so a single odd underscore silently
        binned the whole batch — including the healthy findings bundled with it.
        Measured 2026-08-25: 8 of 51 sends failed this way, going back to at
        least 22 August.

        A failed alarm is worse than no alarm, so a 400 is retried once without
        parse_mode. Formatting is cosmetic; delivery is not. The 48 call sites
        write their own Markdown, which is why the guarantee lives here rather
        than at each of them.
        """
        import urllib.error
        import urllib.parse
        import urllib.request

        url = f"https://api.telegram.org/bot{_telegram_token()}/sendMessage"
        payload = {"chat_id": _telegram_chat_id(), "text": text}

        def _post(extra: dict) -> int:
            params = urllib.parse.urlencode({**payload, **extra}).encode()
            req = urllib.request.Request(url, data=params, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status

        # Geeft True terug als de melding echt weg is. Een check die op grond daarvan een
        # cooldown stempelt, zweeg anders na een MISLUKTE melding (A1-audit 2026-09-16).
        try:
            status = _post({"parse_mode": "Markdown"})
            logger.info(f"✅ Telegram alert sent (status {status})")
            return True
        except urllib.error.HTTPError as e:
            if e.code != 400:
                logger.warning(f"Failed to send Telegram alert: {e}")
                return False
            logger.warning("Telegram weigerde de Markdown (400) — opnieuw als platte tekst")
        except Exception as e:
            logger.warning(f"Failed to send Telegram alert: {e}")
            return False

        try:
            status = _post({})
            logger.info(f"✅ Telegram alert sent as plain text (status {status})")
            return True
        except Exception as e:
            logger.warning(f"Failed to send Telegram alert (plain-text retry): {e}")
            return False


# ──────────────────────────────────────────────
# Standalone test runner
# ──────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    from dotenv import load_dotenv
    load_dotenv(".env.adk")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    from utils.db_client import DatabaseClient

    db = DatabaseClient()
    monitor = SwarmMonitor(db_client=db)

    if "--test" in sys.argv:
        print("\n=== SwarmMonitor Test Run ===\n")

        # Test Telegram
        if _telegram_token() and _telegram_chat_id():
            print("Sending Telegram test message...")
            monitor._send_telegram("🔧 SwarmMonitor test message — ignore this")
            print("✅ Telegram message sent (check your chat)")
        else:
            print("⚠️ Telegram not configured (set TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID)")

        # Test check
        print("\nRunning health check...")
        results = monitor.run_once()
        print(f"\nResult: {'✅ All OK' if results['ok'] else '⚠️ Issues detected'}")
        for iss in results.get("issues", []):
            sev = iss.get("severity", "?")
            icon = "🔴" if sev == "HIGH" else "🟡"
            print(f"  {icon} [{iss['type']}] {iss.get('agent','')} — {iss['message']}")

        if not results.get("issues"):
            print("  No issues found.")
    else:
        # Run continuously
        print("Starting SwarmMonitor (Ctrl+C to stop)...")
        monitor.start()
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            monitor.stop()
