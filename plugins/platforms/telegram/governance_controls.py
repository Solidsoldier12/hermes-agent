"""Skills-governance button decisions (Telegram inline keyboard callbacks).

Thin, dependency-free recorder. The adapter's ``gov:`` callback handler calls
``record_decision``; the applier cron consumes ``decisions.jsonl``. Never mutates
skills, the ledger, or any Hermes state — this file only appends decisions.

State layout under ``~/.hermes/logs/skill-governance/``:
  decisions.jsonl  — append-only {ts, action, entry_id, source, text?}
  applied.json     — {"applied": ["<sha1 of decision>", ...]} idempotency set
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_ACTIONS = {"keep", "revert", "custom"}


def _gov_dir() -> Path:
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    d = Path(home) / "logs" / "skill-governance"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _decisions_path() -> Path:
    return _gov_dir() / "decisions.jsonl"


def _applied_path() -> Path:
    return _gov_dir() / "applied.json"


def _decision_hash(rec: Dict[str, Any]) -> str:
    key = f"{rec.get('action')}|{rec.get('entry_id', '')}|{rec.get('ts')}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def record_decision(action: str, entry_id: str, *, source: str, text: str = "") -> str:
    """Append one decision. Returns 'recorded', 'duplicate', or 'invalid'.

    Idempotent: an identical unapplied decision (same action + entry) is not
    appended twice — a double tap is the common case on phones.
    """
    action = (action or "").strip().lower()
    if action not in _ACTIONS:
        return "invalid"
    if action != "custom" and not entry_id:
        return "invalid"
    rec = {
        "ts": time.time(),
        "action": action,
        "entry_id": entry_id or "",
        "source": source or "unknown",
    }
    if text:
        rec["text"] = text
    for existing in list_decisions(unapplied_only=True):
        if existing.get("action") == action and existing.get("entry_id", "") == (entry_id or ""):
            return "duplicate"
    with _decisions_path().open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return "recorded"


def _load_applied() -> set:
    try:
        return set(json.loads(_applied_path().read_text(encoding="utf-8")).get("applied", []))
    except Exception:
        return set()


def list_decisions(unapplied_only: bool = False) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    applied = _load_applied() if unapplied_only else set()
    try:
        lines = _decisions_path().read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return out
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            logger.warning("skipping unreadable decision line")
            continue
        if _decision_hash(rec) in applied:
            continue
        out.append(rec)
    return out


def mark_applied(decisions: List[Dict[str, Any]]) -> None:
    applied = _load_applied()
    for rec in decisions:
        applied.add(_decision_hash(rec))
    tmp = _applied_path().with_suffix(".tmp")
    tmp.write_text(json.dumps({"applied": sorted(applied)}), encoding="utf-8")
    os.replace(tmp, _applied_path())