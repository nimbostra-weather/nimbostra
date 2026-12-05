"""Cluster parameters, read from ``config/weights.yml`` (see docs/clusters.md)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "config" / "weights.yml"
DEFAULT_FAMILY_WEIGHT = 1.0
# A deterministic model and its ensemble form one family (same model, same physics).
DEFAULT_FAMILIES: dict[str, tuple[float, tuple[str, ...]]] = {
    "arome": (1.0, ("arome", "arome-pe")),
    "arpege": (1.0, ("arpege", "pearp")),
    "ifs": (1.0, ("ifs", "ifs-ens")),
}
TRANSFORMS = ("sqrt", "log1p", "none")
CENTERINGS = ("none", "family")


@dataclass(frozen=True)
class DistanceVariable:
    weight: float
    scale: float


@dataclass(frozen=True)
class ClusterConfig:
    # family -> (weight, models)
    families: dict[str, tuple[float, tuple[str, ...]]] = field(
        default_factory=lambda: dict(DEFAULT_FAMILIES)
    )
    deterministic_boost: float = 3.0
    decay_start: float = 0.75
    decay_floor: float = 0.5
    step_hours: int = 3
    window_hours: int = 48
    # Windows of the API (one tubing each): the first from the latest run to
    # midnight (local) at the end of day J + ``first_until_day``, then one per
    # local day up to J + ``until_day``. A model enters a window when it has
    # at least ``min_coverage`` of its time steps; a day window uses the
    # finest of ``window_steps`` that admits the same models as the coarsest
    # (IFS and IFS-ENS are 6-hourly after +144 h).
    first_until_day: int = 1
    until_day: int = 7
    min_coverage: float = 0.75
    window_steps: tuple[int, ...] = (3, 6)
    # Hourly series per cluster: from the request time to midnight (local) at
    # the end of day J + ``hourly_until_day`` (0 = today only, None = none),
    # 3-hourly after. Values smoothed from a coarser step weigh
    # ``interpolated_weight`` times a native hourly value in the means.
    hourly_until_day: int | None = 1
    interpolated_weight: float = 0.5
    # Zone of "midnight" for the hourly limit; the API may pass the caller's zone.
    timezone: str = "UTC"
    precip_transform: str = "sqrt"
    # "family": distance on anomalies from each family's mean (removes a model
    # family's systematic offset); "none": raw values.
    centering: str = "none"
    # 3 h steps where every member has less than this (mm) leave the distance.
    dry_threshold: float = 0.1
    variables: dict[str, DistanceVariable] = field(
        default_factory=lambda: {
            "t2m": DistanceVariable(1.0, 2.0),
            "precip3h": DistanceVariable(3.0, 1.0),
            "u10": DistanceVariable(0.5, 3.0),
            "v10": DistanceVariable(0.5, 3.0),
            "lcc": DistanceVariable(2.0, 30.0),
        }
    )
    central_variance_fraction: float = 0.5
    central_std: float | None = None
    central_radius: float | None = 2.0
    # Tubes below this probability are grouped in one "others" entry (0: never).
    min_probability: float = 0.05
    # model -> (member number, model whose presence makes it a duplicate)
    duplicates: dict[str, tuple[int, str]] = field(default_factory=lambda: {"ifs-ens": (0, "ifs")})
    fingerprint: str = ""

    def __post_init__(self) -> None:
        if self.centering not in CENTERINGS:
            raise ValueError(f"centering must be one of {CENTERINGS}")
        if self.precip_transform not in TRANSFORMS:
            raise ValueError(f"precip_transform must be one of {TRANSFORMS}")
        if not 0 <= self.min_probability < 1:
            raise ValueError("min_probability must be in [0, 1)")
        if not 0 < self.central_variance_fraction <= 1:
            raise ValueError("central_variance_fraction must be in (0, 1]")
        if not 0 <= self.decay_start < 1 or not 0 < self.decay_floor <= 1:
            raise ValueError("range_decay: start in [0, 1), floor in (0, 1]")
        if self.hourly_until_day is not None and self.hourly_until_day < 0:
            raise ValueError("hourly_until_day must be >= 0 or null")
        if not 0 < self.interpolated_weight <= 1:
            raise ValueError("interpolated_weight must be in (0, 1]")
        if self.step_hours <= 0 or self.window_hours < self.step_hours:
            raise ValueError("step_hours > 0 and window_hours >= step_hours")
        if not 0 <= self.first_until_day <= self.until_day:
            raise ValueError("windows: 0 <= first_until_day <= until_day")
        if not 0 < self.min_coverage <= 1:
            raise ValueError("windows: min_coverage in (0, 1]")
        if not self.window_steps or any(s <= 0 or 24 % s for s in self.window_steps):
            raise ValueError("windows: steps must divide 24 h")
        for name, v in self.variables.items():
            if v.weight < 0 or v.scale <= 0:
                raise ValueError(f"distance variable {name}: weight >= 0 and scale > 0")
        seen: set[str] = set()
        for name, (weight, models) in self.families.items():
            if weight < 0 or not models or seen & set(models):
                raise ValueError(f"family {name}: weight >= 0, models listed once")
            seen |= set(models)
        for name in ("central_std", "central_radius"):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise ValueError(f"{name} must be positive")
        if not self.fingerprint:
            object.__setattr__(self, "fingerprint", _fingerprint(self))

    @property
    def criterion(self) -> str:
        """Central cluster criterion in use: radius, then std, then variance fraction."""
        if self.central_radius is not None:
            return f"radius={self.central_radius:g}"
        if self.central_std is not None:
            return f"std={self.central_std:g}"
        return f"fraction={self.central_variance_fraction:g}"

    def with_weights(self, text: str) -> ClusterConfig:
        """Copy with distance weights changed, e.g. ``precip3h=1,lcc=1``."""
        from dataclasses import replace

        variables = dict(self.variables)
        for item in filter(None, text.split(",")):
            name, _, value = item.partition("=")
            if name not in variables:
                raise ValueError(f"unknown distance variable {name!r}")
            variables[name] = DistanceVariable(float(value), variables[name].scale)
        return replace(self, variables=variables, fingerprint="")

    def with_centering(self, centering: str) -> ClusterConfig:
        from dataclasses import replace

        return replace(self, centering=centering, fingerprint="")

    def with_criterion(self, text: str) -> ClusterConfig:
        """Copy using ``fraction=0.5``, ``std=0.5`` or ``radius=1``."""
        from dataclasses import replace

        kind, _, value = text.partition("=")
        v = float(value)
        none = {"central_std": None, "central_radius": None, "fingerprint": ""}
        if kind == "fraction":
            return replace(self, **none, central_variance_fraction=v)
        if kind == "std":
            return replace(self, **none | {"central_std": v})
        if kind == "radius":
            return replace(self, **none | {"central_radius": v})
        raise ValueError(f"unknown criterion {text!r} (fraction=, std=, radius=)")

    def family(self, model: str) -> str:
        """Family of a model; a model in no family is a family of its own."""
        for name, (_, models) in self.families.items():
            if model in models:
                return name
        return model

    def family_weight(self, family: str) -> float:
        entry = self.families.get(family)
        return DEFAULT_FAMILY_WEIGHT if entry is None else float(entry[0])

    def range_factor(self, share: float) -> float:
        """Weight factor when the window ends at ``share`` of the model's range."""
        if share <= self.decay_start:
            return 1.0
        x = min((share - self.decay_start) / (1 - self.decay_start), 1.0)
        return 1.0 - (1.0 - self.decay_floor) * x


def _fingerprint(cfg: ClusterConfig) -> str:
    payload = {
        "families": {k: [w, sorted(m)] for k, (w, m) in sorted(cfg.families.items())},
        "boost": cfg.deterministic_boost,
        "decay": [cfg.decay_start, cfg.decay_floor],
        "step": cfg.step_hours,
        "window": cfg.window_hours,
        "windows": [
            cfg.first_until_day,
            cfg.until_day,
            cfg.min_coverage,
            sorted(cfg.window_steps),
        ],
        "hourly": [
            cfg.hourly_until_day,
            cfg.interpolated_weight,
            cfg.timezone,
        ],
        "transform": cfg.precip_transform,
        "centering": cfg.centering,
        "dry": cfg.dry_threshold,
        "variables": {k: [v.weight, v.scale] for k, v in sorted(cfg.variables.items())},
        "tubing": [cfg.central_variance_fraction, cfg.central_std, cfg.central_radius],
        "min_probability": cfg.min_probability,
        "duplicates": {k: list(v) for k, v in sorted(cfg.duplicates.items())},
    }
    raw = json.dumps(payload, sort_keys=True).encode()
    return hashlib.sha1(raw).hexdigest()[:12]


def _opt_float(value) -> float | None:
    return None if value is None else float(value)


def _opt_int(value) -> int | None:
    return None if value is None else int(value)


def from_dict(data: dict) -> ClusterConfig:
    decay = data.get("range_decay") or {}
    distance = data.get("distance") or {}
    tubing = data.get("tubing") or {}
    hourly = data.get("hourly") or {}
    windows = data.get("windows") or {}
    kwargs: dict = {
        "deterministic_boost": float(data.get("deterministic_boost", 3.0)),
        "decay_start": float(decay.get("start", 0.75)),
        "decay_floor": float(decay.get("floor", 0.5)),
        "step_hours": int(data.get("step_hours", 3)),
        "window_hours": int(data.get("window_hours", 48)),
        "first_until_day": int(windows.get("first_until_day", 1)),
        "until_day": int(windows.get("until_day", 7)),
        "min_coverage": float(windows.get("min_coverage", 0.75)),
        "window_steps": tuple(int(x) for x in windows.get("steps", (3, 6))),
        "hourly_until_day": _opt_int(hourly.get("until_day", 1)),
        "interpolated_weight": float(hourly.get("interpolated_weight", 0.5)),
        "timezone": str(hourly.get("timezone", "UTC")),
        "precip_transform": str(distance.get("precip_transform", "sqrt")),
        "centering": str(distance.get("centering", "none")),
        "dry_threshold": float(distance.get("dry_threshold", 0.1)),
        "central_variance_fraction": float(tubing.get("central_variance_fraction", 0.5)),
        "central_std": _opt_float(tubing.get("central_std")),
        "central_radius": _opt_float(tubing.get("central_radius", 2.0)),
        "min_probability": float(tubing.get("min_probability", 0.05)),
    }
    if data.get("families"):
        kwargs["families"] = {
            name: (float(v.get("weight", 1.0)), tuple(v["models"]))
            for name, v in data["families"].items()
        }
    if distance.get("variables"):
        kwargs["variables"] = {
            name: DistanceVariable(float(v.get("weight", 1.0)), float(v["scale"]))
            for name, v in distance["variables"].items()
        }
    if "duplicates" in data:
        kwargs["duplicates"] = {
            model: (int(v["member"]), str(v["when"]))
            for model, v in (data["duplicates"] or {}).items()
        }
    return ClusterConfig(**kwargs)


def load(path: Path | str | None = None) -> ClusterConfig:
    """Parameters from ``path`` (default ``config/weights.yml``), defaults if absent."""
    p = Path(path) if path is not None else DEFAULT_PATH
    if not p.exists():
        if path is not None:
            raise FileNotFoundError(p)
        return ClusterConfig()
    return from_dict(yaml.safe_load(p.read_text()) or {})
