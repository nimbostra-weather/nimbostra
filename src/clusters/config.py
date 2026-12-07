"""Cluster parameters, read from ``config/clusters.yml`` and ``config/means.yml``.

``clusters.yml``: families, windows, distance, tubing (who is in which cluster).
``means.yml``: weights of the cluster means only, shared by every cluster
engine (see docs/clusters.md).
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "config" / "clusters.yml"
# Looked for next to the clusters file; absent: neutral means (boost 3, factors 1).
MEANS_NAME = "means.yml"
DEFAULT_FAMILY_WEIGHT = 1.0
# A deterministic model and its ensemble form one family (same model, same physics).
DEFAULT_FAMILIES: dict[str, tuple[float, tuple[str, ...]]] = {
    "arome": (1.0, ("arome", "arome-pe")),
    "arpege": (1.0, ("arpege", "pearp")),
    "ifs": (1.0, ("ifs", "ifs-ens")),
}
TRANSFORMS = ("sqrt", "log1p", "none")
CENTERINGS = ("none", "family")
# Parameters of the cluster means that can get a multiplier per model or
# family (``variable_weights`` of means.yml). ``wind`` covers u10/v10, so speed and direction
# are averaged with the same weights; ``precip`` the 3 h and hourly amounts.
AVERAGING_VARIABLES = ("t2m", "precip", "wind", "gust", "lcc", "tcc", "mslp")
# Series field of the engines -> averaging parameter.
FIELD_PARAMETER = {
    "t2m": "t2m",
    "precip3h": "precip",
    "precip": "precip",
    "u10": "wind",
    "v10": "wind",
    "gust": "gust",
    "lcc": "lcc",
    "tcc": "tcc",
    "mslp_point": "mslp",
}
# Keys accepted in clusters.yml ("") and means.yml ("means"), by section (anything else is an error: a typo
# must not be silently ignored).
_KEYS = {
    "": {
        "families",
        "range_decay",
        "step_hours",
        "window_hours",
        "windows",
        "hourly",
        "distance",
        "tubing",
        "duplicates",
        "previous_run",
        "synoptic",
    },
    "families.*": {"weight", "models"},
    "means": {"deterministic_boost", "interpolated_weight", "family_weights", "variable_weights"},
    "range_decay": {"start", "floor"},
    "windows": {"first_until_day", "until_day", "min_coverage", "steps"},
    "hourly": {"until_day", "timezone"},
    "distance": {"centering", "precip_transform", "dry_threshold", "variables"},
    "distance.variables.*": {"weight", "scale"},
    "tubing": {"central_radius", "central_std", "central_variance_fraction", "min_probability"},
    "duplicates.*": {"member", "when"},
    "previous_run": {"half_life_hours"},
    "synoptic": {"windows", "box", "tubing", "spread", "single_when_empty"},
    "synoptic.windows.*": {"from_day", "to_day", "distance"},
    "synoptic.distance.*": {"weight", "scale", "box"},
    "synoptic.box": {"half_lat", "half_lon", "grid"},
    "synoptic.tubing": {
        "central_radius",
        "radius_per_weight",
        "min_probability",
        "others_min_tubes",
    },
}
# "surface": the fixed vector (t2m, rain, wind, low cloud) in every window;
# "synoptic": distance variables chosen per day window (``synoptic`` section).
ENGINES = ("surface", "synoptic")


@dataclass(frozen=True)
class DistanceVariable:
    weight: float
    scale: float
    # Read on a box of grid points around the point (``BoxSpec``), not at the point.
    box: bool = False


@dataclass(frozen=True)
class DayVariables:
    """Distance variables of the windows whose first day is in [from_day, to_day]."""

    from_day: int
    to_day: int
    variables: dict[str, DistanceVariable]


@dataclass(frozen=True)
class BoxSpec:
    """Box of the box variables: centred on the 1 degree tile of the point,
    +/- ``half_lat`` and ``half_lon`` degrees, sampled every ``grid`` degrees."""

    half_lat: float = 2.5
    half_lon: float = 3.5
    grid: float = 0.5


@dataclass(frozen=True)
class ClusterConfig:
    # family -> (weight, models)
    families: dict[str, tuple[float, tuple[str, ...]]] = field(
        default_factory=lambda: dict(DEFAULT_FAMILIES)
    )
    # Cluster means only (means.yml): weight of a deterministic run relative
    # to one member of its family.
    deterministic_boost: float = 3.0
    # means.yml family_weights: share of each family in the means (default 1).
    mean_family_weights: dict[str, float] = field(default_factory=dict)
    # means.yml variable_weights: parameter (AVERAGING_VARIABLES) -> model or
    # family -> multiplier in the means (a model's own value wins over its family's).
    mean_variable_weights: dict[str, dict[str, float]] = field(default_factory=dict)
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
    # Previous run of every model (lagged ensemble): None, latest runs only;
    # else its members join the window with an age factor 0.5 ** (age /
    # half-life), age = hours between the model's latest run and this one.
    # The family weight is unchanged: it is shared by every member of the
    # family in proportion to these factors (tubing and means alike).
    previous_half_life: float | None = None
    engine: str = "surface"
    # Synoptic engine: distance variables per day window (empty: ``variables``
    # everywhere), box of the box variables, spread and bimodality in the
    # cluster series, one cluster when no distance variable is left (dry window).
    day_variables: tuple[DayVariables, ...] = ()
    box: BoxSpec = field(default_factory=BoxSpec)
    spread: bool = False
    single_when_empty: bool = False
    # Synoptic engine: the central radius grows with the distance's weights,
    # radius_per_weight * sqrt(sum of the weights of the variables left in the
    # window's distance) instead of ``central_radius`` (None: fixed radius).
    # The distance is a sum over variables, so one variable of weight 1 spreads
    # members about sqrt(7) times less than the surface vector (weights 7).
    radius_per_weight: float | None = None
    # Tubes below min_probability go to "others" when there are at least this
    # many of them (surface: 2, a lone small tube stays; synoptic: 1).
    others_min_tubes: int = 2
    fingerprint: str = ""

    def __post_init__(self) -> None:
        if self.centering not in CENTERINGS:
            raise ValueError(f"centering must be one of {CENTERINGS}")
        if self.precip_transform not in TRANSFORMS:
            raise ValueError(f"precip_transform must be one of {TRANSFORMS}")
        if not 0 <= self.min_probability < 1:
            raise ValueError("min_probability must be in [0, 1)")
        if self.others_min_tubes < 1:
            raise ValueError("others_min_tubes must be >= 1")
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
        if self.engine not in ENGINES:
            raise ValueError(f"engine must be one of {ENGINES}")
        groups = [("distance", self.variables)]
        for d in self.day_variables:
            if not 0 <= d.from_day <= d.to_day:
                raise ValueError("synoptic windows: 0 <= from_day <= to_day")
            groups.append((f"synoptic days {d.from_day}-{d.to_day}", d.variables))
        for where, variables in groups:
            for name, v in variables.items():
                if v.weight < 0 or v.scale <= 0:
                    raise ValueError(f"{where} variable {name}: weight >= 0 and scale > 0")
        b = self.box
        if b.half_lat <= 0 or b.half_lon <= 0 or b.grid <= 0:
            raise ValueError("box: half_lat, half_lon and grid must be positive")
        seen: set[str] = set()
        for name, (weight, models) in self.families.items():
            if weight < 0 or not models or seen & set(models):
                raise ValueError(f"family {name}: weight >= 0, models listed once")
            seen |= set(models)
        self._check_averaging()
        for name in ("central_std", "central_radius", "radius_per_weight", "previous_half_life"):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise ValueError(f"{name} must be positive")
        if not self.fingerprint:
            object.__setattr__(self, "fingerprint", _fingerprint(self))

    def _check_averaging(self) -> None:
        models = {m for _, ms in self.families.values() for m in ms}

        def check(where: str, key: str, value: float, allow_models: bool) -> None:
            known = key in self.families or (allow_models and key in models)
            if not known:
                kind = "family or model" if allow_models else "family"
                raise ValueError(
                    f"means.yml {where}: unknown {kind} {key!r} "
                    f"(families: {', '.join(self.families)})"
                )
            if not value > 0:
                raise ValueError(f"means.yml {where}.{key} must be > 0")

        if not self.deterministic_boost > 0:
            raise ValueError("means.yml deterministic_boost must be > 0")
        for f, v in self.mean_family_weights.items():
            check("family_weights", f, v, allow_models=False)
        for var, by_key in self.mean_variable_weights.items():
            if var not in AVERAGING_VARIABLES:
                raise ValueError(
                    f"means.yml variable_weights: unknown parameter {var!r} "
                    f"(one of {', '.join(AVERAGING_VARIABLES)})"
                )
            for k, v in by_key.items():
                check(f"variable_weights.{var}", k, v, allow_models=True)

    def mean_factor(self, model: str, deterministic: bool, field_name: str | None = None) -> float:
        """Factor on a member's weight in the cluster means (never in the tubing).

        family_weights x deterministic boost (deterministic runs only) x the
        multiplier of the model (else of its family) for the parameter of
        ``field_name`` (a series field such as ``lcc`` or ``precip3h``; None:
        no parameter). ``interpolated_weight`` is applied by the hourly means.
        """
        family = self.family(model)
        factor = self.mean_family_weights.get(family, 1.0)
        if deterministic:
            factor *= self.deterministic_boost
        if field_name is not None:
            parameter = FIELD_PARAMETER.get(field_name, field_name)
            by_key = self.mean_variable_weights.get(parameter, {})
            factor *= by_key.get(model, by_key.get(family, 1.0))
        return factor

    @property
    def averaging_is_default(self) -> bool:
        """True when the means use no family or variable factor (all 1)."""
        return not _averaging_payload(self)

    def variables_for(self, days: list[int]) -> dict[str, DistanceVariable]:
        """Distance variables of a window starting on local day ``days[0]`` (0 = J)."""
        for d in self.day_variables:
            if d.from_day <= days[0] <= d.to_day:
                return d.variables
        return self.variables

    def window_radius(
        self, used: list[str], variables: dict[str, DistanceVariable] | None = None
    ) -> float | None:
        """Central radius of a window whose distance kept the variables ``used``
        (of ``variables``, default ``self.variables``): ``central_radius``, or
        ``radius_per_weight * sqrt(sum of their weights)`` when that is set."""
        if self.radius_per_weight is None or self.central_radius is None or not used:
            return self.central_radius
        variables = self.variables if variables is None else variables
        return self.radius_per_weight * math.sqrt(sum(variables[n].weight for n in used))

    @property
    def box_variables(self) -> frozenset[str]:
        """Every variable read on a box, in any window."""
        groups = [self.variables, *(d.variables for d in self.day_variables)]
        return frozenset(n for g in groups for n, v in g.items() if v.box and v.weight > 0)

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

    @property
    def previous_run(self) -> bool:
        """True when the previous run of each model joins the clusters."""
        return self.previous_half_life is not None

    def age_factor(self, age_hours: float) -> float:
        """Weight factor of a run ``age_hours`` older than its model's latest run."""
        if self.previous_half_life is None or age_hours <= 0:
            return 1.0
        return 0.5 ** (age_hours / self.previous_half_life)

    def range_factor(self, share: float) -> float:
        """Weight factor when the window ends at ``share`` of the model's range."""
        if share <= self.decay_start:
            return 1.0
        x = min((share - self.decay_start) / (1 - self.decay_start), 1.0)
        return 1.0 - (1.0 - self.decay_floor) * x


def _averaging_payload(cfg: ClusterConfig) -> dict:
    """means.yml factors that change something: factors of 1 are left out,
    so that declaring them keeps the fingerprint, hence the cache, unchanged.
    (deterministic_boost and interpolated_weight are in the payload already.)"""
    out: dict = {}
    families = {f: v for f, v in sorted(cfg.mean_family_weights.items()) if v != 1.0}
    if families:
        out["families"] = families
    variables = {}
    for var, by_family in sorted(cfg.mean_variable_weights.items()):
        kept = {f: v for f, v in sorted(by_family.items()) if v != 1.0}
        if kept:
            variables[var] = kept
    if variables:
        out["variables"] = variables
    return out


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
    if cfg.previous_half_life is not None:  # only when set: fingerprint unchanged without
        payload["previous_half_life"] = cfg.previous_half_life
    averaging = _averaging_payload(cfg)
    if averaging:
        # Only when set: the fingerprint of a file without (or with neutral)
        # averaging factors is the one it had before they existed.
        payload["averaging"] = averaging
    if cfg.engine != "surface":  # the surface fingerprint stays what it was
        payload["engine"] = cfg.engine
        payload["days"] = [
            [d.from_day, d.to_day, {k: [v.weight, v.scale, v.box] for k, v in d.variables.items()}]
            for d in cfg.day_variables
        ]
        payload["box"] = [cfg.box.half_lat, cfg.box.half_lon, cfg.box.grid]
        payload["spread"] = [cfg.spread, cfg.single_when_empty]
        if cfg.radius_per_weight is not None:
            payload["radius_per_weight"] = cfg.radius_per_weight
        payload["others_min_tubes"] = cfg.others_min_tubes
    raw = json.dumps(payload, sort_keys=True).encode()
    return hashlib.sha1(raw).hexdigest()[:12]


def _opt_float(value) -> float | None:
    return None if value is None else float(value)


def _opt_int(value) -> int | None:
    return None if value is None else int(value)


def _check_keys(data, section: str, where: str | None = None) -> dict:
    """``data`` as a mapping whose keys are all allowed for ``section``."""
    where = where or section or "clusters.yml"
    data = _check_keys_any(data, where)
    unknown = set(data) - _KEYS[section]
    if unknown:
        hint = ""
        moved = {"deterministic_boost", "interpolated_weight", "averaging"} & unknown
        if section in ("", "hourly") and moved:
            hint = f" ({', '.join(sorted(moved))}: cluster means, now in means.yml)"
        raise ValueError(
            f"{where}: unknown key(s) {', '.join(sorted(map(str, unknown)))}{hint}; "
            f"allowed: {', '.join(sorted(_KEYS[section]))}"
        )
    return data


def _check_keys_any(data, where: str) -> dict:
    """A mapping with free keys (names of families, variables, models)."""
    if data is None:
        return {}
    if not isinstance(data, dict):
        # ValueError like every other error of the files (callers catch it).
        raise ValueError(f"{where}: expected a mapping, got {type(data).__name__}")  # noqa: TRY004
    return data


def _means_kwargs(data) -> dict:
    means = _check_keys(data, "means", "means.yml")
    variables = {
        var: {k: float(v) for k, v in _check_keys_any(by_key, f"variable_weights.{var}").items()}
        for var, by_key in _check_keys_any(
            means.get("variable_weights"), "variable_weights"
        ).items()
    }
    return {
        "deterministic_boost": float(means.get("deterministic_boost", 3.0)),
        "interpolated_weight": float(means.get("interpolated_weight", 0.5)),
        "mean_family_weights": {
            f: float(v)
            for f, v in _check_keys_any(means.get("family_weights"), "family_weights").items()
        },
        "mean_variable_weights": variables,
    }


def from_dict(data: dict, means: dict | None = None) -> ClusterConfig:
    """Config from the contents of clusters.yml (``data``) and means.yml (``means``)."""
    data = _check_keys(data, "")
    decay = _check_keys(data.get("range_decay"), "range_decay")
    distance = _check_keys(data.get("distance"), "distance")
    tubing = _check_keys(data.get("tubing"), "tubing")
    hourly = _check_keys(data.get("hourly"), "hourly")
    windows = _check_keys(data.get("windows"), "windows")
    previous = _check_keys(data.get("previous_run"), "previous_run")
    kwargs: dict = {
        "previous_half_life": _opt_float(previous.get("half_life_hours")),
        "decay_start": float(decay.get("start", 0.75)),
        "decay_floor": float(decay.get("floor", 0.5)),
        "step_hours": int(data.get("step_hours", 3)),
        "window_hours": int(data.get("window_hours", 48)),
        "first_until_day": int(windows.get("first_until_day", 1)),
        "until_day": int(windows.get("until_day", 7)),
        "min_coverage": float(windows.get("min_coverage", 0.75)),
        "window_steps": tuple(int(x) for x in windows.get("steps", (3, 6))),
        "hourly_until_day": _opt_int(hourly.get("until_day", 1)),
        "timezone": str(hourly.get("timezone", "UTC")),
        "precip_transform": str(distance.get("precip_transform", "sqrt")),
        "centering": str(distance.get("centering", "none")),
        "dry_threshold": float(distance.get("dry_threshold", 0.1)),
        "central_variance_fraction": float(tubing.get("central_variance_fraction", 0.5)),
        "central_std": _opt_float(tubing.get("central_std")),
        "central_radius": _opt_float(tubing.get("central_radius", 2.0)),
        "min_probability": float(tubing.get("min_probability", 0.05)),
    } | _means_kwargs(means)
    if data.get("families"):
        kwargs["families"] = {
            name: (float(v.get("weight", 1.0)), tuple(v["models"]))
            for name, v in (
                (n, _check_keys(e, "families.*", f"families.{n}"))
                for n, e in _check_keys_any(data["families"], "families").items()
            )
        }
    variables = _check_keys_any(distance.get("variables"), "distance.variables")
    if variables:
        kwargs["variables"] = {
            name: DistanceVariable(float(v.get("weight", 1.0)), float(v["scale"]))
            for name, v in (
                (n, _check_keys(e, "distance.variables.*", f"distance.variables.{n}"))
                for n, e in variables.items()
            )
        }
    if "duplicates" in data:
        kwargs["duplicates"] = {
            model: (int(v["member"]), str(v["when"]))
            for model, v in (
                (m, _check_keys(e, "duplicates.*", f"duplicates.{m}"))
                for m, e in _check_keys_any(data["duplicates"], "duplicates").items()
            )
        }
    return ClusterConfig(**kwargs)


def _distance_variables(data, where: str) -> dict[str, DistanceVariable]:
    out = {}
    for name, v in _check_keys_any(data, where).items():
        v = _check_keys(v, "synoptic.distance.*", f"{where}.{name}")
        out[name] = DistanceVariable(
            float(v.get("weight", 1.0)), float(v["scale"]), bool(v.get("box", False))
        )
    return out


def synoptic(base: ClusterConfig, data: dict) -> ClusterConfig:
    """The synoptic engine: ``base`` (families, windows, weights) with the
    ``synoptic`` section's distance variables per day window, box and tubing."""
    from dataclasses import replace

    data = _check_keys(data, "synoptic")
    windows = data.get("windows") or []
    if not isinstance(windows, list) or not windows:
        raise ValueError("synoptic.windows: a list of at least one window")
    days = []
    for k, w in enumerate(windows):
        w = _check_keys(w, "synoptic.windows.*", f"synoptic.windows[{k}]")
        variables = _distance_variables(w.get("distance"), f"synoptic.windows[{k}].distance")
        days.append(DayVariables(int(w["from_day"]), int(w["to_day"]), variables))
    box = _check_keys(data.get("box"), "synoptic.box")
    tubing = _check_keys(data.get("tubing"), "synoptic.tubing")
    return replace(
        base,
        engine="synoptic",
        day_variables=tuple(days),
        box=BoxSpec(
            float(box.get("half_lat", 2.5)),
            float(box.get("half_lon", 3.5)),
            float(box.get("grid", 0.5)),
        ),
        central_radius=_opt_float(tubing.get("central_radius", base.central_radius)),
        radius_per_weight=_opt_float(tubing.get("radius_per_weight")),
        others_min_tubes=int(tubing.get("others_min_tubes", base.others_min_tubes)),
        min_probability=float(tubing.get("min_probability", base.min_probability)),
        spread=bool(data.get("spread", True)),
        single_when_empty=bool(data.get("single_when_empty", True)),
        fingerprint="",
    )


def _read_yaml(p: Path) -> dict:
    return yaml.safe_load(p.read_text()) or {}


def load(
    path: Path | str | None = None, means: Path | str | None = None, engine: str = "surface"
) -> ClusterConfig:
    """Parameters from ``path`` (default ``config/clusters.yml``) and ``means``.

    ``means`` defaults to ``means.yml`` next to ``path``; absent, the means
    are neutral (boost 3, smoothed hourly values 0.5, every factor 1).
    Without any file, the defaults of ``ClusterConfig``. ``engine="synoptic"``
    applies the clusters file's ``synoptic`` section (``synoptic``).
    """
    if engine not in ENGINES:
        raise ValueError(f"engine must be one of {ENGINES}")
    p = Path(path) if path is not None else DEFAULT_PATH
    if not p.exists():
        if path is not None:
            raise FileNotFoundError(p)
        return ClusterConfig()
    m = Path(means) if means is not None else p.with_name(MEANS_NAME)
    if means is not None and not m.exists():
        raise FileNotFoundError(m)
    data = _read_yaml(p)
    base = from_dict(data, _read_yaml(m) if m.exists() else None)
    if engine == "synoptic":
        if not data.get("synoptic"):
            raise ValueError(f"{p}: no synoptic section")
        return synoptic(base, data["synoptic"])
    return base
