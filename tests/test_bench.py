"""Bench helpers used to tell a model bias from a real disagreement."""

from __future__ import annotations

import numpy as np
import pytest
from test_clusters import RUN, H, _read

from clusters import bench, config
from clusters.engine import cluster_point


def test_point_parsing_and_presets():
    p = bench._point("annecy=45.9,6.1")
    assert (p.name, p.kind, p.lat, p.lon) == ("annecy", "named", 45.9, 6.1)
    assert bench._point("semnoz=45.8,6.1,mountain").kind == "mountain"
    assert bench._point("45.9,6.1").name == "45.900,6.100"
    kinds = {p.kind for p in bench.PRESETS["diag"]}
    assert kinds == {"plain", "valley", "mountain"}


def _family_reads(icon_offset: float):
    # AROME, ARPEGE and IFS families agree at 5 degC; the ICON family is offset.
    rng = np.random.default_rng(0)
    return [
        _read("arome", [0], t2m=5.0, orog=500.0),
        _read("arome-pe", range(1, 26), t2m=5.0 + rng.normal(0, 0.3, 25), orog=500.0),
        _read("pearp", range(35), t2m=5.0 + rng.normal(0, 0.3, 35), orog=500.0),
        _read("ifs-ens", range(1, 51), step=3, last=144, t2m=5.0 + rng.normal(0, 0.3, 50)),
        _read("icon-d2", [0], t2m=5.0 + icon_offset, orog=700.0),
        _read(
            "icon-d2-eps",
            range(1, 21),
            t2m=5.0 + icon_offset + rng.normal(0, 0.3, 20),
            orog=700.0,
        ),
    ]


def test_family_offsets_find_the_offset_family_and_altitude_part():
    cfg = config.load()
    reads = _family_reads(1.0)
    res = cluster_point(reads, 45.9, 6.1, cfg, elevation=500.0, start=RUN + 3 * H, end=RUN + 36 * H)
    fam = bench.family_offsets(res, reads, cfg)
    assert set(fam) == {"arome", "arpege", "ifs", "icon"}
    icon = fam["icon"]["offset"]
    # Raw ICON is 1 degC warmer at 200 m above the others: corrected, 1 + 1.3 degC.
    assert icon["t2m_raw"] == pytest.approx(1.0, abs=0.15)
    assert icon["t2m"] == pytest.approx(1.0 + 0.0065 * 200, abs=0.15)
    assert icon["orog"] == pytest.approx(200.0)
    assert icon["z"] > 3
    assert abs(fam["arome"]["offset"]["t2m"]) < 1.0
    agg = bench.FamilyBias()
    point = bench.Point("annecy", "valley", 45.9, 6.1)
    agg.add(point, (0, 36), fam)
    text = str(agg)
    assert "valley:" in text and "icon" in text


def test_quality_counts_single_family_clusters():
    cfg = config.load().with_criterion("radius=1")
    reads = _family_reads(4.0)
    res = cluster_point(reads, 45.9, 6.1, cfg, elevation=500.0, start=RUN + 3 * H, end=RUN + 36 * H)
    q = bench.Quality()
    q.add(res.body, cfg)
    assert q.alone["icon"] == 1
    assert "single-family clusters: icon 1" in str(q)


def test_bench_main_with_named_points(tmp_path, monkeypatch, capsys):
    from test_clusters import _store

    rng = np.random.default_rng(2)
    _store(tmp_path, "pearp", 35, list(range(55)), t2m_by_member=rng.normal(3, 0.5, 35))
    leads = list(range(0, 145, 3))
    _store(tmp_path, "ifs-ens", 51, leads, t2m_by_member=rng.normal(5, 0.5, 51))
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(bench, "load_dotenv", lambda: None)
    argv = ["--models", "pearp,ifs-ens", "--point", "a=45.9,6.1,valley", "--point", "b=45.5,6.5"]
    assert bench.main([*argv, "--repeat", "0", "--window", "0:36", "--bias"]) == 0
    out = capsys.readouterr().out
    assert "bias a (valley)" in out and "bias b (named)" in out
    assert "family offsets from the other families" in out
    assert "random" not in out
    assert "tcc     -" in out  # absent from both models: no NaN printed
