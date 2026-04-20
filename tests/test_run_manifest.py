"""Tests for run_manifest: state machine transitions, persistence, resume."""

import json
import os

import pytest

import run_manifest as rm


# ---------------------------------------------------------------------------
# Basic lifecycle
# ---------------------------------------------------------------------------
def test_load_or_create_fresh(tmp_path):
    manifest = rm.load_or_create(str(tmp_path))
    assert manifest.holdings == {}
    assert manifest.run_id  # derived from dir name


def test_ensure_pending_initializes_holdings(tmp_path):
    manifest = rm.load_or_create(str(tmp_path))
    manifest.ensure_pending(["A", "B", "C"])
    assert manifest.get_status("A") == rm.HoldingStatus.PENDING
    assert manifest.get_status("B") == rm.HoldingStatus.PENDING
    assert manifest.get_status("C") == rm.HoldingStatus.PENDING


def test_ensure_pending_is_idempotent(tmp_path):
    manifest = rm.load_or_create(str(tmp_path))
    manifest.ensure_pending(["A"])
    manifest.set_status("A", rm.HoldingStatus.SCREENED_MATERIAL)
    manifest.ensure_pending(["A", "B"])  # should not overwrite A
    assert manifest.get_status("A") == rm.HoldingStatus.SCREENED_MATERIAL
    assert manifest.get_status("B") == rm.HoldingStatus.PENDING


# ---------------------------------------------------------------------------
# State machine transitions
# ---------------------------------------------------------------------------
def test_pending_to_screened_material_is_valid(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A"])
    m.set_status("A", rm.HoldingStatus.SCREENED_MATERIAL)
    assert m.get_status("A") == rm.HoldingStatus.SCREENED_MATERIAL


def test_pending_to_screened_skip_is_valid(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A"])
    m.set_status("A", rm.HoldingStatus.SCREENED_SKIP)
    assert m.get_status("A") == rm.HoldingStatus.SCREENED_SKIP


def test_full_path_pending_to_agent_done(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A"])
    m.set_status("A", rm.HoldingStatus.SCREENED_MATERIAL)
    m.set_status("A", rm.HoldingStatus.TRIAGE_DONE)
    m.set_status("A", rm.HoldingStatus.AGENT_DONE)
    assert m.get_status("A") == rm.HoldingStatus.AGENT_DONE


def test_pending_to_triage_done_when_screening_disabled(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A"])
    m.set_status("A", rm.HoldingStatus.TRIAGE_DONE)
    assert m.get_status("A") == rm.HoldingStatus.TRIAGE_DONE


def test_screened_skip_is_terminal(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A"])
    m.set_status("A", rm.HoldingStatus.SCREENED_SKIP)
    with pytest.raises(ValueError, match="Invalid transition"):
        m.set_status("A", rm.HoldingStatus.TRIAGE_DONE)


def test_agent_done_is_terminal(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A"])
    m.set_status("A", rm.HoldingStatus.SCREENED_MATERIAL)
    m.set_status("A", rm.HoldingStatus.TRIAGE_DONE)
    m.set_status("A", rm.HoldingStatus.AGENT_DONE)
    with pytest.raises(ValueError, match="Invalid transition"):
        m.set_status("A", rm.HoldingStatus.TRIAGE_DONE)


def test_invalid_transition_raises(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A"])
    # PENDING -> AGENT_DONE is not allowed (must go through TRIAGE_DONE)
    with pytest.raises(ValueError, match="Invalid transition"):
        m.set_status("A", rm.HoldingStatus.AGENT_DONE)


def test_failed_can_recover_to_triage_done(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A"])
    m.set_status("A", rm.HoldingStatus.FAILED, error="boom")
    m.set_status("A", rm.HoldingStatus.TRIAGE_DONE)
    assert m.get_status("A") == rm.HoldingStatus.TRIAGE_DONE


def test_same_state_update_records_transition(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A"])
    m.set_status("A", rm.HoldingStatus.FAILED, error="first")
    m.set_status("A", rm.HoldingStatus.FAILED, error="second")
    entry = m.holdings["A"]
    assert entry.status == rm.HoldingStatus.FAILED
    assert entry.error == "second"
    assert len(entry.transitions) == 2


# ---------------------------------------------------------------------------
# Persistence / round-trip
# ---------------------------------------------------------------------------
def test_manifest_persists_to_disk(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A", "B"])
    m.set_status("A", rm.HoldingStatus.SCREENED_MATERIAL)
    m.set_status("A", rm.HoldingStatus.TRIAGE_DONE)

    path = os.path.join(str(tmp_path), rm.MANIFEST_FILENAME)
    assert os.path.exists(path)

    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    assert data["holdings"]["A"]["status"] == "triage_done"
    assert data["holdings"]["B"]["status"] == "pending"


def test_reload_preserves_state(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A"])
    m.set_status("A", rm.HoldingStatus.SCREENED_MATERIAL)
    m.set_status("A", rm.HoldingStatus.TRIAGE_DONE)

    m2 = rm.load_or_create(str(tmp_path))
    assert m2.get_status("A") == rm.HoldingStatus.TRIAGE_DONE
    # Transitions are preserved
    assert len(m2.holdings["A"].transitions) >= 2


def test_save_is_atomic_no_leftover_tmp(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A"])
    m.set_status("A", rm.HoldingStatus.SCREENED_MATERIAL)

    leftover_tmp = [f for f in os.listdir(str(tmp_path))
                    if f.startswith(".run_manifest.") and f.endswith(".tmp")]
    assert leftover_tmp == []


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------
def test_terminal_success_ids(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A", "B", "C", "D", "E"])
    m.set_status("A", rm.HoldingStatus.SCREENED_SKIP)
    m.set_status("B", rm.HoldingStatus.SCREENED_MATERIAL)
    m.set_status("B", rm.HoldingStatus.TRIAGE_DONE)
    m.set_status("C", rm.HoldingStatus.SCREENED_MATERIAL)
    m.set_status("C", rm.HoldingStatus.TRIAGE_DONE)
    m.set_status("C", rm.HoldingStatus.AGENT_DONE)
    m.set_status("D", rm.HoldingStatus.FAILED, error="boom")
    # E stays PENDING

    assert m.terminal_success_ids() == {"A", "B", "C"}


def test_holdings_by_status(tmp_path):
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A", "B", "C"])
    m.set_status("A", rm.HoldingStatus.SCREENED_SKIP)
    m.set_status("B", rm.HoldingStatus.SCREENED_SKIP)
    assert set(m.holdings_by_status(rm.HoldingStatus.SCREENED_SKIP)) == {"A", "B"}
    assert m.holdings_by_status(rm.HoldingStatus.PENDING) == ["C"]


# ---------------------------------------------------------------------------
# Reconstruction from legacy artifacts
# ---------------------------------------------------------------------------
def test_reconstruct_from_artifacts(tmp_path):
    raw_dir = tmp_path / "raw_responses"
    raw_dir.mkdir()
    (raw_dir / "A.txt").write_text("triage raw")
    (raw_dir / "B.txt").write_text("triage raw")
    (raw_dir / "B_agent.txt").write_text("agent raw")
    # C has no artifacts

    m = rm.reconstruct_from_artifacts(str(tmp_path))
    assert m.get_status("A") == rm.HoldingStatus.TRIAGE_DONE
    assert m.get_status("B") == rm.HoldingStatus.AGENT_DONE
    assert m.get_status("C") == rm.HoldingStatus.PENDING

    # Manifest was persisted
    assert os.path.exists(os.path.join(str(tmp_path), rm.MANIFEST_FILENAME))


def test_reconstruct_ignores_when_manifest_already_exists(tmp_path):
    # Pre-populate a manifest with a specific state
    m = rm.load_or_create(str(tmp_path))
    m.ensure_pending(["A"])
    m.set_status("A", rm.HoldingStatus.FAILED, error="explicit")

    # Reconstructor finds an artifact for A but should not clobber existing
    raw_dir = tmp_path / "raw_responses"
    raw_dir.mkdir()
    (raw_dir / "A.txt").write_text("triage raw")

    m2 = rm.reconstruct_from_artifacts(str(tmp_path))
    assert m2.get_status("A") == rm.HoldingStatus.FAILED
