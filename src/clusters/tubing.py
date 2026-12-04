"""Weighted tubing (Atger 1998, ECMWF Newsletter 79), on member vectors.

- The centre is the weighted ensemble mean.
- Central cluster: members sorted by distance to the mean are added while the
  weighted variance of the cluster (about its own mean) stays at most
  ``fraction`` of the total weighted variance, or, with ``max_std``, while its
  standard deviation stays at most ``max_std``; or, with ``radius``, every
  member within that distance of the mean. At least one member. Its radius
  ``R`` is the distance of its farthest member to the ensemble mean (or the
  given ``radius``).

Variance criteria and unequal weights: a few light members of another mode
(ensemble members weigh 1/n of a deterministic run) barely change the weighted
variance, so they can enter the central cluster; tests/test_clusters.py shows
it. The radius criterion has no such effect.
- Tubes: the unclassified member farthest from the mean becomes an extreme;
  the tube holds every non-central member inside the cylinder of radius ``R``
  whose axis goes from the mean towards the extreme (positive side only).
  Repeat until every member is classified. A member already in a tube cannot
  become an extreme but can join another tube (Atger's rule), so tubes overlap.

Input vectors are already normalised: plain Euclidean distance.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


@dataclass
class Tube:
    extreme: int
    members: np.ndarray  # indices, extreme included


@dataclass
class TubingResult:
    mean: np.ndarray
    distances: np.ndarray  # to the ensemble mean
    total_variance: float
    radius: float
    central: np.ndarray  # indices
    tubes: list[Tube] = field(default_factory=list)

    def shares(self, weights: np.ndarray) -> tuple[float, list[float]]:
        """Probability of the central cluster and of each tube, summing to 1.

        A member in several tubes splits its weight equally among them.
        """
        w = np.asarray(weights, dtype=float) / np.sum(weights)
        count = np.zeros(w.size)
        for tube in self.tubes:
            count[tube.members] += 1
        central = float(w[self.central].sum())
        tubes = [float(np.sum(w[t.members] / count[t.members])) for t in self.tubes]
        return central, tubes


def _weighted_mean(x: np.ndarray, w: np.ndarray) -> np.ndarray:
    return (w[:, None] * x).sum(axis=0) / w.sum()


def central_size(x_sorted: np.ndarray, w_sorted: np.ndarray, limit: float, *, as_std: bool) -> int:
    """Largest prefix whose weighted variance (or std) stays within ``limit``."""
    cw = np.cumsum(w_sorted)
    cx = np.cumsum(w_sorted[:, None] * x_sorted, axis=0)
    cxx = np.cumsum(w_sorted * np.einsum("ij,ij->i", x_sorted, x_sorted))
    var = cxx / cw - np.einsum("ij,ij->i", cx, cx) / cw**2
    var = np.maximum(var, 0.0)
    spread = np.sqrt(var) if as_std else var
    over = np.nonzero(spread > limit * (1 + 1e-9))[0]
    k = int(over[0]) if over.size else x_sorted.shape[0]
    return max(k, 1)


def tubing(
    x: np.ndarray,
    weights: np.ndarray,
    *,
    fraction: float = 0.5,
    max_std: float | None = None,
    radius: float | None = None,
) -> TubingResult:
    """Classify ``x`` (members x features) with member ``weights``."""
    x = np.asarray(x, dtype=float)
    w = np.asarray(weights, dtype=float)
    if x.ndim != 2 or x.shape[0] != w.size or x.shape[0] == 0:
        raise ValueError("x must be (members, features) with one weight per member")
    if np.any(w <= 0):
        raise ValueError("weights must be positive")
    mean = _weighted_mean(x, w)
    dev = x - mean
    d = np.sqrt(np.einsum("ij,ij->i", dev, dev))
    total_var = float((w * d**2).sum() / w.sum())
    order = np.argsort(d, kind="stable")
    if radius is not None:
        if radius <= 0:
            raise ValueError("radius must be positive")
        k = max(int(np.sum(d <= radius * (1 + 1e-9))), 1)
    elif max_std is not None:
        k = central_size(x[order], w[order], max_std, as_std=True)
    else:
        k = central_size(x[order], w[order], fraction * total_var, as_std=False)
    central = np.sort(order[:k])
    if radius is None:
        radius = float(d[order[k - 1]])
    result = TubingResult(mean, d, total_var, float(radius), central)

    in_central = np.zeros(d.size, dtype=bool)
    in_central[central] = True
    classified = in_central.copy()
    candidates = np.nonzero(~in_central)[0]
    while not classified.all():
        free = np.nonzero(~classified)[0]
        e = int(free[np.argmax(d[free])])
        axis = dev[e]
        norm2 = float(axis @ axis)
        proj = dev[candidates] @ axis / norm2 if norm2 > 0 else np.zeros(candidates.size)
        perp = dev[candidates] - proj[:, None] * axis
        dist_axis = np.sqrt(np.einsum("ij,ij->i", perp, perp))
        inside = (proj > 0) & (dist_axis <= radius * (1 + 1e-9))
        members = np.union1d(candidates[inside], [e]).astype(int)
        result.tubes.append(Tube(e, members))
        classified[members] = True
    return result
