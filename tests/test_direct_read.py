"""Direct chunk reads (point.reader.fetch) against Zarr's own reads."""

import numpy as np
import pytest
import zarr
from zarr.codecs import ZstdCodec

from point import reader


def _array(tmp_path, name, shape, chunks, **kw):
    g = zarr.open_group(str(tmp_path / "s.zarr"), mode="a", zarr_format=3)
    a = g.create_array(name, shape=shape, dtype="float32", chunks=chunks, fill_value=np.nan, **kw)
    return a


SELECTIONS = [
    (slice(None), slice(None), slice(30, 32), slice(7, 9)),  # 2x2 stencil across chunks
    (0, slice(None), slice(36, 38), slice(0, 2)),  # one member, last (partial) chunk
    (slice(None), slice(2, 5), slice(None), slice(None)),  # every chunk
    (slice(None), slice(None), np.array([1, 9, 33]), np.array([4, 5])),  # orthogonal
]


@pytest.mark.parametrize("sel", SELECTIONS)
def test_direct_read_matches_zarr(tmp_path, sel):
    # 38 x 21 points in chunks of 8: partial chunks at the north and east edges.
    a = _array(tmp_path, "t2m", (3, 6, 38, 21), (3, 6, 8, 8), compressors=ZstdCodec(level=3))
    values = np.random.default_rng(0).normal(size=a.shape).astype("float32")
    values[:, :, 16:24, 8:16] = np.nan  # an all-NaN chunk is not written: fill value
    a[...] = values
    assert reader._direct_plan(a, sel) is not None
    (got,) = reader.fetch([(a, sel)])
    want = a.get_orthogonal_selection(sel) if isinstance(sel[2], np.ndarray) else a[sel]
    assert got.shape == want.shape and got.dtype == want.dtype
    np.testing.assert_array_equal(got, want)


def test_uncompressed_and_default_codecs(tmp_path):
    raw = _array(tmp_path, "raw", (2, 10), (2, 4), compressors=None)
    default = _array(tmp_path, "default", (2, 10), (2, 4))
    for a in (raw, default):
        a[...] = np.arange(20, dtype="float32").reshape(2, 10)
    got = reader.fetch([(raw, (slice(None), slice(3, 9))), (default, (1,))])
    np.testing.assert_array_equal(got[0], raw[:, 3:9])
    np.testing.assert_array_equal(got[1], default[1])


def test_sharded_array_goes_through_zarr(tmp_path):
    a = _array(tmp_path, "sharded", (4, 16), (4, 2), shards=(4, 8))
    a[...] = np.arange(64, dtype="float32").reshape(4, 16)
    assert reader._direct_plan(a, (slice(None), slice(3, 5))) is None
    plain = _array(tmp_path, "plain", (4, 16), (4, 8))
    plain[...] = 1.0
    got = reader.fetch([(a, (slice(None), slice(3, 5))), (plain, (slice(None), 0))])
    np.testing.assert_array_equal(got[0], a[:, 3:5])
    np.testing.assert_array_equal(got[1], np.ones(4))


def test_zarr_read_switch(tmp_path, monkeypatch):
    a = _array(tmp_path, "t", (2, 8), (2, 4))
    a[...] = 2.0
    monkeypatch.setenv("NIMBOSTRA_ZARR_READ", "1")
    calls = []
    real = reader._zarr_fetch
    monkeypatch.setattr(reader, "_zarr_fetch", lambda items: calls.append(1) or real(items))
    np.testing.assert_array_equal(reader.fetch([(a, (0,))])[0], np.full(8, 2.0))
    assert calls
