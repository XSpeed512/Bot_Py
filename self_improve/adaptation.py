"""
self_improve/adaptation.py
==========================
Ciclo di vita delle modifiche automatiche ai parametri delle strategie.

  1. Proposta   Il tracker propone una variante dai trade già chiusi. Non viene applicata.
  2. Shadow     La variante aspetta dati successivi alla proposta: confrontarla sugli
                stessi trade che l'hanno generata non dimostrerebbe nulla.
  3. Confronto  Un processo separato (self_improve/shadow_review.py) riproduce il periodo
                con i parametri attivi e con quelli proposti. Il bot intanto continua a
                gestire le posizioni.
  4. Esito      Con SELF_IMPROVE_MODE = "active" una variante migliore viene applicata.
                Con "shadow" l'esito viene solo registrato e nulla cambia.
  5. Rollback   Se i trade dopo l'applicazione peggiorano, tornano i parametri precedenti.

config.py resta la base: i parametri adattati stanno nel file di stato e valgono solo
finché i valori di config.py su cui sono nati non cambiano.

Ogni passo finisce nel registro state/adaptation_log_<dataset>.jsonl, che si può solo
allungare. Il registro è per persone: il bot non lo rilegge.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
import sys
import tempfile
from typing import Callable, Optional

import config
from utils.logger import get_logger

logger = get_logger(__name__)

MODE_OFF    = "off"
MODE_SHADOW = "shadow"
MODE_ACTIVE = "active"

VERDICT_BETTER       = "better"
VERDICT_NOT_BETTER   = "not_better"
VERDICT_INSUFFICIENT = "insufficient"


def utc_now() -> datetime:
    return datetime.now(tz=timezone.utc)


def compare_shadow(active: dict, candidate: dict) -> str:
    """Decide tra le metriche di compute_metrics dei parametri attivi e di quelli proposti."""
    enough = config.SELF_IMPROVE_SHADOW_MIN_TRADES
    if active["trades"] < enough or candidate["trades"] < enough:
        return VERDICT_INSUFFICIENT

    gain = candidate["expectancy_r"] - active["expectancy_r"]
    if gain < config.SELF_IMPROVE_SHADOW_MIN_GAIN_R or candidate["expectancy_r"] <= 0:
        return VERDICT_NOT_BETTER

    allowed = max(active["max_drawdown_pct"], 1.0) * config.SELF_IMPROVE_SHADOW_MAX_DD_RATIO
    if candidate["max_drawdown_pct"] > allowed:
        return VERDICT_NOT_BETTER
    return VERDICT_BETTER


class AdaptationManager:

    def __init__(
        self,
        tracker,
        dataset: str,
        clock: Callable[[], datetime] = utc_now,
        mode: Optional[str] = None,
    ):
        self._tracker  = tracker
        self._dataset  = dataset
        self._clock    = clock
        self._mode     = mode if mode is not None else config.SELF_IMPROVE_MODE
        self._manager  = None
        self._state_path = config.SELF_IMPROVE_STATE_FILE.format(dataset=dataset)
        self._log_path   = config.SELF_IMPROVE_LOG_FILE.format(dataset=dataset)
        self._state: dict[str, dict] = self._load_state()
        self._review: Optional[dict] = None

        if mode_is_invalid(self._mode):
            raise ValueError(f"SELF_IMPROVE_MODE non valido: {self._mode}")
        tracker.on_multiplier_change = self._log_multiplier_change

    # ─── Avvio ────────────────────────────────────────────────────

    def effective_blocks(self) -> list[dict]:
        """Blocchi di config.py con i parametri adattati ancora validi. config.py non cambia."""
        blocks = []
        for block in config.get_all_strategies():
            block = copy.deepcopy(block)
            entry = self._state.get(block["name"])
            if entry and entry.get("active"):
                if all(block.get(k) == v for k, v in entry["baseline"].items()):
                    block.update(entry["active"])
                else:
                    self._record("overrides_discarded", block["name"], {
                        "reason": "config.py è cambiato",
                        "discarded": entry["active"],
                    })
                    self._state[block["name"]] = {}
                    self._save_state()
            blocks.append(block)
        return blocks

    def bind(self, strategy_manager) -> None:
        self._manager = strategy_manager

    # ─── Ciclo ────────────────────────────────────────────────────

    def tick(self, balance: float) -> None:
        """Da chiamare periodicamente. Un errore qui non deve fermare la gestione delle posizioni."""
        if self._mode == MODE_OFF or self._manager is None:
            return
        try:
            self._finish_review()
            for name in self._manager.get_strategy_names():
                self._check_rollback(name)
                self._maybe_propose(name)
                self._maybe_start_review(name, balance)
        except Exception:
            logger.exception("Errore nel ciclo di adattamento")

    # ─── Proposta ─────────────────────────────────────────────────

    def _maybe_propose(self, name: str) -> None:
        if not self._tracker.should_adapt(strategy_name=name):
            return
        self._tracker.mark_retuned(name)

        entry = self._state.setdefault(name, {})
        if entry.get("candidate") or entry.get("applied"):
            return

        block = self._current_block(name)
        if block is None:
            return
        proposal = self._tracker.propose_parameters(block, name)
        if not proposal["params"]:
            return

        entry["candidate"] = {
            "params":      proposal["params"],
            "created_at":  self._clock().isoformat(),
            "last_review": None,
        }
        self._save_state()
        self._record("proposed", name, {
            "from":    {k: block.get(k) for k in proposal["params"]},
            "to":      proposal["params"],
            "reasons": proposal["reasons"],
            "stats":   proposal["stats"],
        })

    def _current_block(self, name: str) -> Optional[dict]:
        return next((b for b in self._manager.get_strategy_blocks() if b["name"] == name), None)

    # ─── Confronto ────────────────────────────────────────────────

    def _maybe_start_review(self, name: str, balance: float) -> None:
        candidate = self._state.get(name, {}).get("candidate")
        if not candidate or self._review is not None:
            return

        now     = self._clock()
        created = datetime.fromisoformat(candidate["created_at"])
        if now - created < timedelta(days=config.SELF_IMPROVE_SHADOW_MIN_DAYS):
            return
        last = candidate.get("last_review")
        if last and now - datetime.fromisoformat(last) < timedelta(days=config.SELF_IMPROVE_REVIEW_EVERY_DAYS):
            return

        candidate["last_review"] = now.isoformat()
        self._save_state()
        self._review = self._launch_review(name, candidate, balance)

    def _launch_review(self, name: str, candidate: dict, balance: float) -> dict:
        block = self._current_block(name)
        handle, output = tempfile.mkstemp(prefix="shadow_review_", suffix=".json")
        os.close(handle)
        process = subprocess.Popen([
            sys.executable, "-m", "self_improve.shadow_review",
            "--strategy", name,
            "--from", candidate["created_at"],
            "--active", json.dumps(block),
            "--candidate", json.dumps({**block, **candidate["params"]}),
            "--balance", str(balance),
            "--output", output,
        ])
        return {"strategy": name, "process": process, "output": output}

    def _finish_review(self) -> None:
        review = self._review
        if review is None or review["process"].poll() is None:
            return
        self._review = None

        name = review["strategy"]
        try:
            with open(review["output"], encoding="utf-8") as fh:
                result = json.load(fh)
        except (OSError, ValueError) as exc:
            logger.error("%s: confronto shadow senza risultato: %s", name, exc)
            self._record("shadow_review_failed", name, {"error": str(exc)})
            return
        finally:
            try:
                os.remove(review["output"])
            except OSError:
                pass

        self.apply_review(name, result["active"], result["candidate"])

    def apply_review(self, name: str, active: dict, candidate_metrics: dict) -> None:
        entry = self._state.get(name, {})
        candidate = entry.get("candidate")
        if not candidate:
            return

        verdict = compare_shadow(active, candidate_metrics)
        self._record("shadow_compared", name, {
            "verdict":   verdict,
            "params":    candidate["params"],
            "active":    _key_metrics(active),
            "candidate": _key_metrics(candidate_metrics),
        })

        if verdict == VERDICT_INSUFFICIENT:
            age = self._clock() - datetime.fromisoformat(candidate["created_at"])
            if age >= timedelta(days=config.SELF_IMPROVE_SHADOW_MAX_DAYS):
                entry.pop("candidate")
                self._save_state()
                self._record("shadow_expired", name, {"params": candidate["params"]})
            return

        entry.pop("candidate")
        self._save_state()

        if verdict == VERDICT_BETTER:
            if self._mode == MODE_ACTIVE:
                self._apply(name, candidate["params"])
            else:
                self._record("not_applied_shadow_mode", name, {"params": candidate["params"]})

    # ─── Applicazione e rollback ──────────────────────────────────

    def _apply(self, name: str, params: dict) -> None:
        block = self._current_block(name)
        base  = next(b for b in config.get_all_strategies() if b["name"] == name)
        entry = self._state.setdefault(name, {})

        previous = entry.get("active", {})
        active   = {**previous, **params}
        trades   = self._tracker.strategy_trades(name)
        recent   = trades[-config.SELF_IMPROVE_RECENT_TRADES:]

        entry["baseline"] = {k: base.get(k) for k in active}
        entry["active"]   = active
        entry["applied"]  = {
            "at":       self._clock().isoformat(),
            "previous": previous,
            "params":   params,
            "prior_expectancy": sum(t.r_multiple for t in recent) / len(recent) if recent else 0.0,
        }
        self._save_state()
        self._manager.apply_block(name, {**block, **params})
        self._record("applied", name, {
            "from": {k: block.get(k) for k in params},
            "to":   params,
            "prior_expectancy": entry["applied"]["prior_expectancy"],
        })

    def _check_rollback(self, name: str) -> None:
        entry   = self._state.get(name, {})
        applied = entry.get("applied")
        if not applied:
            return

        since = [t for t in self._tracker.strategy_trades(name) if t.exit_time > applied["at"]]
        if len(since) < config.SELF_IMPROVE_ROLLBACK_MIN_TRADES:
            return

        expectancy = sum(t.r_multiple for t in since) / len(since)
        floor      = applied["prior_expectancy"] - config.SELF_IMPROVE_ROLLBACK_MARGIN_R
        details    = {"trades": len(since), "expectancy": expectancy, "floor": floor, "params": applied["params"]}

        if expectancy >= floor:
            entry.pop("applied")
            self._save_state()
            self._record("confirmed", name, details)
            return

        block = self._current_block(name)
        base  = next(b for b in config.get_all_strategies() if b["name"] == name)
        restored = {**block, **{k: base.get(k) for k in applied["params"]}, **applied["previous"]}

        entry["active"] = applied["previous"]
        entry.pop("applied")
        self._save_state()
        self._manager.apply_block(name, restored)
        self._record("rolled_back", name, details)

    # ─── Registro e stato ─────────────────────────────────────────

    def _log_multiplier_change(self, details: dict) -> None:
        self._record("confidence_multiplier_changed", details.pop("strategy"), details)

    def _record(self, event: str, strategy: str, details: dict) -> None:
        entry = {
            "time":     self._clock().isoformat(),
            "dataset":  self._dataset,
            "mode":     self._mode,
            "strategy": strategy,
            "event":    event,
            **details,
        }
        logger.info("Adattamento %s [%s]: %s", event, strategy, details)
        try:
            directory = os.path.dirname(self._log_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self._log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.error("Impossibile scrivere il registro di adattamento: %s", exc)

    def _save_state(self) -> None:
        tmp_path = f"{self._state_path}.tmp"
        try:
            directory = os.path.dirname(self._state_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(self._state, fh, indent=2)
            os.replace(tmp_path, self._state_path)
        except OSError as exc:
            logger.error("Impossibile salvare lo stato di adattamento: %s", exc)

    def _load_state(self) -> dict:
        if not os.path.exists(self._state_path):
            return {}
        try:
            with open(self._state_path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError) as exc:
            # Senza stato leggibile si riparte da config.py, che è la base verificata
            logger.critical("Stato di adattamento illeggibile (%s): uso i parametri di config.py", exc)
            return {}


def mode_is_invalid(mode: str) -> bool:
    return mode not in (MODE_OFF, MODE_SHADOW, MODE_ACTIVE)


def _key_metrics(metrics: dict) -> dict:
    keys = ("trades", "win_rate", "expectancy_r", "profit_factor", "net_pnl", "max_drawdown_pct")
    return {k: metrics.get(k) for k in keys}
