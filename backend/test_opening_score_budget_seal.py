"""What source drift may and may not do to the budget tools.

Nothing here asserts whether a real source has drifted: that changes with
ordinary work, and the approved report must stay usable either way.
"""

import copy
import hashlib
import json

import pytest

from scripts import opening_score_budget_seal as seal
from scripts import remeasure_opening_score_budgets as remeasure
from scripts import summarize_opening_score_budgets as summarize

ANALYSIS = seal.ROOT / "docs/analysis"
APPROVED = ANALYSIS / "opening-score-storage-budgets-2026-09-19.json"
ORIGINAL = ANALYSIS / "opening-score-storage-spike-2026-09-19.json"

WRITER = "backend/app/opening_cache.py"
SCORER = "backend/app/opening_rootcalc.py"
PROBE = "backend/scripts/probe_opening_score_storage_sql.py"


def tree(tmp_path, *paths):
    recorded = {}
    for path in paths:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("recorded")
        recorded[path] = hashlib.sha256(b"recorded").hexdigest()
    return recorded


def summarize_to(tmp_path, source):
    output = tmp_path / "out.json"
    summarize.main(
        ["--input", str(source), "--original", str(ORIGINAL), "--output", str(output)]
    )
    return json.loads(output.read_text())


def test_unchanged_sources_do_not_drift(tmp_path):
    drift = seal.source_drift(tree(tmp_path, WRITER, SCORER, PROBE), tmp_path)
    assert drift == {}
    seal.require_measured_sources(drift)


def test_a_changed_measured_source_refuses_and_says_which_and_why(tmp_path):
    recorded = tree(tmp_path, WRITER, SCORER, PROBE)
    for path in (WRITER, SCORER):
        (tmp_path / path).write_text("changed")
    with pytest.raises(ValueError) as error:
        seal.require_measured_sources(seal.source_drift(recorded, tmp_path))
    refused, others = str(error.value).split("also changed")
    assert WRITER in refused and seal.SOURCE_ROLES[WRITER][1] in refused
    assert SCORER not in refused and SCORER in others
    assert PROBE not in str(error.value)


def test_fixture_and_reporting_sources_do_not_refuse_by_digest(tmp_path):
    recorded = tree(tmp_path, SCORER, PROBE)
    for path in recorded:
        (tmp_path / path).write_text("changed")
    drift = seal.source_drift(recorded, tmp_path)
    assert set(drift) == {SCORER, PROBE}
    seal.require_measured_sources(drift)


@pytest.mark.parametrize("state", ["missing", "unclassified"])
def test_a_source_that_cannot_be_vouched_for_refuses(tmp_path, state):
    path = WRITER if state == "missing" else "backend/app/brand_new.py"
    recorded = tree(tmp_path, path)
    if state == "missing":
        (tmp_path / path).unlink()
    else:
        (tmp_path / path).write_text("changed")
    with pytest.raises(ValueError, match=path):
        seal.require_measured_sources(seal.source_drift(recorded, tmp_path))


def test_paths_the_selection_benchmark_records_resolve_to_the_same_source(tmp_path):
    digest = tree(tmp_path, WRITER)[WRITER]
    for path in ("app/opening_cache.py", str(tmp_path / WRITER)):
        assert seal.source_drift({path: digest}, tmp_path) == {}
        assert list(seal.source_drift({path: "other"}, tmp_path)) == [WRITER]


def test_a_different_fixture_refuses_and_names_the_sources_that_build_it(tmp_path):
    timeline = {field: 1 for field in seal.TIMELINE_FIELDS}
    recorded = tree(tmp_path, SCORER, PROBE)
    for path in recorded:
        (tmp_path / path).write_text("changed")
    drift = seal.source_drift(recorded, tmp_path)
    seal.require_same_timeline(timeline, dict(timeline), drift)
    with pytest.raises(ValueError) as error:
        seal.require_same_timeline({**timeline, "events": 2}, timeline, drift)
    assert "changed: events" in str(error.value)
    assert SCORER in str(error.value) and PROBE not in str(error.value)


def test_remeasure_refuses_before_it_needs_a_database(tmp_path, monkeypatch):
    monkeypatch.delenv(remeasure.DATABASE_ENV, raising=False)
    original = json.loads(ORIGINAL.read_text())
    original["source_sha256"][WRITER] = "0" * 64
    path = tmp_path / "original.json"
    path.write_text(json.dumps(original))
    output = tmp_path / "out.json"
    with pytest.raises(ValueError, match=WRITER):
        remeasure.main(["--original", str(path), "--output", str(output)])
    assert not output.exists()


def test_the_approved_report_still_summarizes_to_its_recorded_verdict(tmp_path):
    approved = json.loads(APPROVED.read_text())
    result = summarize_to(tmp_path, APPROVED)
    for field in (
        "review_analysis",
        "proposed_release_budgets",
        "source_sha256",
        "raw_rerun_sha256",
    ):
        assert result[field] == approved[field], field
    assert (
        result["reviewed_input_sha256"]
        == hashlib.sha256(APPROVED.read_bytes()).hexdigest()
    )


def test_drift_is_recorded_in_the_summary_of_a_fresh_rerun(tmp_path, capsys):
    raw = json.loads(APPROVED.read_text())
    del raw["review_analysis"]
    raw["source_sha256"][WRITER] = "0" * 64
    path = tmp_path / "raw.json"
    path.write_text(json.dumps(raw))
    result = summarize_to(tmp_path, path)
    assert result["source_drift_at_summary"][WRITER]["role"] == seal.MEASURED
    assert result["source_sha256"][WRITER] == "0" * 64
    assert result["raw_rerun_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert WRITER in capsys.readouterr().err


def test_summarizing_again_cannot_change_reviewed_ceilings(tmp_path):
    report = copy.deepcopy(json.loads(APPROVED.read_text()))
    ceilings = report["proposed_release_budgets"]["selected_design_ceilings"]
    ceilings["fixed_working_set_wal"]["warm_publication_wal_bytes"] += 1
    path = tmp_path / "edited.json"
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="reviewed budgets"):
        summarize_to(tmp_path, path)
