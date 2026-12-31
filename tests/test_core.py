"""Checks that need neither LIMS nor a real model."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "tools")]

import dm_infusion_optimizer as app  # noqa: E402
import make_sample_model  # noqa: E402


@pytest.fixture()
def model(tmp_path):
    path = tmp_path / "sample.dmp"
    path.write_text(make_sample_model.build(), encoding="cp1252", newline="")
    return app.DMPModel.load(path)


def test_sample_model_is_read(model):
    assert (len(model.nodes), len(model.elements)) == (1805, 1638)
    assert (len(model.preform_ids), len(model.dm_ids)) == (1296, 324)
    assert model.dm_thickness_m() == 0.001


def test_built_in_self_test(model):
    assert app.self_test(model) == 0


def test_candidate_only_removes_dm(model, tmp_path):
    keep, coverage, _ = app.layout_from_spec(model, "X", 30, 0, "CENTER")
    out = tmp_path / "candidate.dmp"
    count, removed = app.build_candidate_dmp(model, set(keep), out)
    candidate = app.DMPModel.load(out)
    assert removed == 324 - len(keep) and count == 1638 - removed
    assert len(candidate.preform_ids) == 1296 and len(candidate.dm_ids) == len(keep)
    assert abs(coverage - 100 * len(keep) / 324) < 1e-6


def test_race_tracking_permutations():
    scenarios = app.generate_rt_scenarios([1, 2, 3, 4], 1000)
    assert len(scenarios) == 16


def test_feed_line_is_refused_as_race_tracking_channel(model):
    with pytest.raises(app.InputValidationError):
        app.validate_rt_channels(model, [1621], 1000, [5])
