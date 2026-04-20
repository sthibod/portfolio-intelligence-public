"""
Run manifest — explicit per-holding status tracking for resume.

Replaces the previous file-existence inference (raw_responses/{id}.txt exists
=> "completed") with an explicit state machine persisted to run_manifest.json.

Each holding moves through a small set of states as the pipeline progresses.
Resume reads the manifest to decide which holdings to process, skip, or
reload, rather than guessing from which artifact files happen to be present.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from threading import Lock
from typing import Optional

log = logging.getLogger(__name__)

MANIFEST_FILENAME = "run_manifest.json"


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------
class HoldingStatus(str, Enum):
    """Lifecycle states for a single holding within one run.

    Values are strings so the manifest JSON is human-readable.
    """

    PENDING = "pending"                  # queued, not yet processed
    SCREENED_SKIP = "screened_skip"      # Haiku said no material developments
    SCREENED_MATERIAL = "screened_material"  # Haiku said material, awaiting triage
    TRIAGE_DONE = "triage_done"          # triage produced raw + parsed + selected
    AGENT_DONE = "agent_done"            # agent pass complete (supersedes triage)
    FAILED = "failed"                    # terminal failure for this run


# Valid forward transitions. Any transition from FAILED or a terminal state
# is permitted only via explicit reset.
_VALID_TRANSITIONS: dict[HoldingStatus, set[HoldingStatus]] = {
    HoldingStatus.PENDING: {
        HoldingStatus.SCREENED_SKIP,
        HoldingStatus.SCREENED_MATERIAL,
        HoldingStatus.TRIAGE_DONE,  # allowed when screening is disabled
        HoldingStatus.FAILED,
    },
    HoldingStatus.SCREENED_MATERIAL: {
        HoldingStatus.TRIAGE_DONE,
        HoldingStatus.FAILED,
    },
    HoldingStatus.TRIAGE_DONE: {
        HoldingStatus.AGENT_DONE,
        HoldingStatus.FAILED,
    },
    HoldingStatus.SCREENED_SKIP: set(),
    HoldingStatus.AGENT_DONE: set(),
    HoldingStatus.FAILED: {
        # Failure is not truly terminal: the retry queue may bring a holding
        # back and succeed on re-attempt. Allow forward motion from FAILED.
        HoldingStatus.TRIAGE_DONE,
        HoldingStatus.AGENT_DONE,
        HoldingStatus.SCREENED_MATERIAL,
    },
}


# Statuses from which no further processing is expected. Resume skips these.
TERMINAL_SUCCESS_STATUSES: frozenset[HoldingStatus] = frozenset({
    HoldingStatus.SCREENED_SKIP,
    HoldingStatus.TRIAGE_DONE,
    HoldingStatus.AGENT_DONE,
})


# ---------------------------------------------------------------------------
# Manifest model
# ---------------------------------------------------------------------------
@dataclass
class HoldingEntry:
    status: HoldingStatus = HoldingStatus.PENDING
    error: Optional[str] = None
    transitions: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "status": self.status.value,
            "error": self.error,
            "transitions": self.transitions,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "HoldingEntry":
        raw_status = d.get("status", HoldingStatus.PENDING.value)
        try:
            status = HoldingStatus(raw_status)
        except ValueError:
            log.warning("Unknown status %r in manifest; treating as PENDING", raw_status)
            status = HoldingStatus.PENDING
        return cls(
            status=status,
            error=d.get("error"),
            transitions=list(d.get("transitions", [])),
        )


@dataclass
class RunManifest:
    """Persistent per-holding status for one pipeline run.

    Use load_or_create() to open; call set_status() at each lifecycle
    transition. Saves are atomic (tempfile + os.replace) so a crash during
    write cannot leave a half-written manifest.
    """

    run_dir: str
    run_id: str
    started_at: str
    updated_at: str
    holdings: dict[str, HoldingEntry] = field(default_factory=dict)
    _lock: Lock = field(default_factory=Lock, repr=False, compare=False)

    # -- persistence --------------------------------------------------------
    def _path(self) -> str:
        return os.path.join(self.run_dir, MANIFEST_FILENAME)

    def save(self) -> None:
        """Atomic write to run_manifest.json."""
        payload = {
            "run_id": self.run_id,
            "started_at": self.started_at,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "holdings": {hid: entry.to_dict() for hid, entry in self.holdings.items()},
        }
        self.updated_at = payload["updated_at"]

        path = self._path()
        os.makedirs(self.run_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".run_manifest.", suffix=".tmp", dir=self.run_dir,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            os.replace(tmp_path, path)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    # -- queries ------------------------------------------------------------
    def get_status(self, holding_id: str) -> HoldingStatus:
        entry = self.holdings.get(holding_id)
        return entry.status if entry else HoldingStatus.PENDING

    def holdings_by_status(self, status: HoldingStatus) -> list[str]:
        return [hid for hid, e in self.holdings.items() if e.status == status]

    def terminal_success_ids(self) -> set[str]:
        """Holding ids that completed successfully (any non-FAILED, non-PENDING,
        non-SCREENED_MATERIAL state)."""
        return {
            hid for hid, e in self.holdings.items()
            if e.status in TERMINAL_SUCCESS_STATUSES
        }

    # -- mutations ----------------------------------------------------------
    def set_status(
        self,
        holding_id: str,
        new_status: HoldingStatus,
        error: Optional[str] = None,
        persist: bool = True,
    ) -> None:
        """Transition a holding to a new status and persist the manifest.

        Raises ValueError if the transition is not permitted by the state
        machine.
        """
        with self._lock:
            entry = self.holdings.get(holding_id)
            if entry is None:
                entry = HoldingEntry()
                self.holdings[holding_id] = entry

            if entry.status != new_status:
                allowed = _VALID_TRANSITIONS.get(entry.status, set())
                if new_status not in allowed:
                    raise ValueError(
                        f"Invalid transition for {holding_id}: "
                        f"{entry.status.value} -> {new_status.value}"
                    )

            entry.status = new_status
            entry.error = error
            entry.transitions.append({
                "to": new_status.value,
                "at": datetime.now().isoformat(timespec="seconds"),
                "error": error,
            })

            if persist:
                self.save()

    def ensure_pending(self, holding_ids: list[str], persist: bool = True) -> None:
        """Initialize any unknown holding_ids to PENDING. Idempotent."""
        added = False
        with self._lock:
            for hid in holding_ids:
                if hid not in self.holdings:
                    self.holdings[hid] = HoldingEntry(status=HoldingStatus.PENDING)
                    added = True
            if added and persist:
                self.save()


# ---------------------------------------------------------------------------
# Load / create entry points
# ---------------------------------------------------------------------------
def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _run_id_from_dir(run_dir: str) -> str:
    return os.path.basename(os.path.normpath(run_dir))


def load_or_create(run_dir: str) -> RunManifest:
    """Load an existing manifest from run_dir, or create a fresh one.

    Returns an in-memory manifest; the caller is responsible for calling
    ensure_pending() with the list of holdings this run will process.
    """
    path = os.path.join(run_dir, MANIFEST_FILENAME)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        manifest = RunManifest(
            run_dir=run_dir,
            run_id=data.get("run_id") or _run_id_from_dir(run_dir),
            started_at=data.get("started_at") or _now(),
            updated_at=data.get("updated_at") or _now(),
            holdings={
                hid: HoldingEntry.from_dict(entry)
                for hid, entry in data.get("holdings", {}).items()
            },
        )
        log.info(
            "Loaded manifest from %s: %d holdings tracked.",
            path, len(manifest.holdings),
        )
        return manifest

    now = _now()
    return RunManifest(
        run_dir=run_dir,
        run_id=_run_id_from_dir(run_dir),
        started_at=now,
        updated_at=now,
    )


def reconstruct_from_artifacts(run_dir: str) -> RunManifest:
    """Build a manifest from on-disk artifacts for a legacy resume directory
    that predates the manifest. Called when --resume points at a dir without
    a run_manifest.json.

    Heuristic (conservative):
    - raw_responses/{id}_agent.txt exists => AGENT_DONE
    - raw_responses/{id}.txt exists       => TRIAGE_DONE
    - everything else => PENDING

    The caller should still invoke ensure_pending() afterward for holdings
    in the run config that have no artifacts.
    """
    manifest = load_or_create(run_dir)
    raw_dir = os.path.join(run_dir, "raw_responses")
    if not os.path.isdir(raw_dir):
        return manifest

    triage_ids: set[str] = set()
    agent_ids: set[str] = set()
    for fname in os.listdir(raw_dir):
        if fname.endswith("_agent.txt"):
            agent_ids.add(fname[:-len("_agent.txt")])
        elif fname.endswith(".txt"):
            triage_ids.add(fname[:-len(".txt")])

    added = 0
    for hid in triage_ids:
        if hid in manifest.holdings:
            continue
        entry = HoldingEntry(status=HoldingStatus.TRIAGE_DONE)
        entry.transitions.append({
            "to": HoldingStatus.TRIAGE_DONE.value,
            "at": _now(),
            "error": None,
            "source": "reconstructed_from_artifacts",
        })
        manifest.holdings[hid] = entry
        added += 1

    for hid in agent_ids:
        entry = manifest.holdings.get(hid)
        if entry is None:
            entry = HoldingEntry(status=HoldingStatus.AGENT_DONE)
            manifest.holdings[hid] = entry
        else:
            entry.status = HoldingStatus.AGENT_DONE
        entry.transitions.append({
            "to": HoldingStatus.AGENT_DONE.value,
            "at": _now(),
            "error": None,
            "source": "reconstructed_from_artifacts",
        })
        added += 1

    if added:
        manifest.save()
        log.info(
            "Reconstructed manifest for %s from on-disk artifacts "
            "(%d triage, %d agent)",
            run_dir, len(triage_ids), len(agent_ids),
        )
    return manifest
