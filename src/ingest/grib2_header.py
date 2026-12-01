"""Minimal GRIB2 header reader: identify a message from its first bytes, without eccodes.

Used to walk a big multi-message file over HTTP ``Range`` requests: the first
bytes of a message (sections 0, 1, 3 and 4) give its total length, so the next
message, and the product (parameter, level, member, time range), so we know
whether to download it. Only regular sections are read; the data section is
never touched.

Layout (WMO FM 92 GRIB edition 2, octets numbered from 1 inside each section):
- section 0, 16 octets: ``GRIB``, 2 reserved, discipline (7), edition (8),
  total length (9-16);
- then sections ``length (4) + number (1) + ...``: 1 identification (centre 6-7,
  reference time 13-19), 2 optional local use, 3 grid, 4 product definition;
- section 4, templates 4.0, 4.1, 4.8 and 4.11 share octets 10-34: category
  (10), number (11), unit of time (18), forecast time (19-22), type of first
  fixed surface (23), scale factor (24), scaled value (25-28); 4.1 and 4.11 add
  the ensemble member (perturbation number, 36); 4.8 and 4.11 add the
  statistical processing (4.8: 47, 4.11: 50) and its time range (unit 49/52,
  length 50-53/53-56).
Signed integers use the GRIB sign-and-magnitude convention.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

GRIB_MAGIC = b"GRIB"
# Enough for sections 0-4 of every message seen so far (no local section).
HEAD_BYTES = 1024

# Hours per unit of time range (code table 4.4).
_UNIT_HOURS = {0: 1 / 60, 1: 1, 2: 24, 10: 3, 11: 6, 12: 12, 13: 1 / 3600}
# Templates with the ensemble member, and offset of the statistical processing.
_ENSEMBLE_TEMPLATES = {1, 11}
_STAT_OFFSET = {8: 47, 11: 50}


class NotGrib2(ValueError):
    """The bytes do not start a GRIB edition 2 message."""


class NeedMore(ValueError):
    """The header is longer than the bytes given: read at least ``size`` bytes."""

    def __init__(self, size: int) -> None:
        super().__init__(f"need {size} bytes")
        self.size = size


@dataclass(frozen=True)
class Header:
    offset: int
    length: int
    discipline: int
    centre: int
    reference_time: datetime
    template: int
    category: int
    number: int
    surface: int
    level: float | None
    member: int | None  # perturbation number, None for a deterministic template
    stat: int | None  # type of statistical processing (code table 4.10), None if instant
    start_hours: float
    end_hours: float

    @property
    def end(self) -> int:
        return self.offset + self.length

    @property
    def signature(self) -> str:
        """Product without member and lead time, e.g. ``0.0.0/103/2`` or ``0.1.76/1/0/acc1``.

        The statistical part holds the type of processing and the length of
        its time range in hours (``max1`` = maximum over 1 h, ``acc6``).
        """
        level = "-" if self.level is None else f"{self.level:g}"
        base = f"{self.discipline}.{self.category}.{self.number}/{self.surface}/{level}"
        if self.stat is None:
            return base
        names = {0: "avg", 1: "acc", 2: "max", 3: "min"}
        span = self.end_hours - self.start_hours
        return f"{base}/{names.get(self.stat, f's{self.stat}')}{span:g}"


def _uint(b: bytes) -> int:
    return int.from_bytes(b, "big")


def _sint(b: bytes) -> int:
    """Sign-and-magnitude integer (the first bit is the sign)."""
    value = _uint(b)
    top = 1 << (8 * len(b) - 1)
    return -(value & (top - 1)) if value & top else value


def total_length(head: bytes) -> int:
    """Total message length from section 0 (16 bytes)."""
    if len(head) < 16:
        raise NeedMore(16)
    if head[:4] != GRIB_MAGIC:
        raise NotGrib2(f"bytes start with {head[:4]!r}, not GRIB")
    if head[7] != 2:
        raise NotGrib2(f"GRIB edition {head[7]}, not 2")
    return _uint(head[8:16])


def parse_header(head: bytes, offset: int = 0) -> Header:
    """Identify the message starting at ``head[0]`` (located at ``offset`` in its file)."""
    length = total_length(head)
    discipline = head[6]
    pos = 16
    sections: dict[int, tuple[int, int]] = {}
    while 4 not in sections:
        if pos + 5 > len(head):
            raise NeedMore(pos + 5)
        size, num = _uint(head[pos : pos + 4]), head[pos + 4]
        if num in (5, 6, 7) or size < 5 or pos + size > length:
            raise NotGrib2(f"unexpected section {num} (size {size}) before section 4")
        if pos + size > len(head):
            raise NeedMore(pos + size)
        sections[num] = (pos, size)
        pos += size
    if 1 not in sections:
        raise NotGrib2("no identification section")

    s1, _ = sections[1]
    sec1 = head[s1 - 1 :]  # 1-based octets: sec1[n] is octet n
    centre = _uint(sec1[6:8])
    ref = datetime(_uint(sec1[13:15]), sec1[15], sec1[16], sec1[17], sec1[18], sec1[19], tzinfo=UTC)

    s4, size4 = sections[4]
    sec4 = head[s4 - 1 : s4 + size4]
    template = _uint(sec4[8:10])
    if template not in (0, 1, 8, 11):
        raise NotGrib2(f"product template 4.{template} not supported")
    category, number = sec4[10], sec4[11]
    unit = _UNIT_HOURS.get(sec4[18])
    if unit is None:
        raise NotGrib2(f"unit of time {sec4[18]} not supported")
    forecast = _sint(sec4[19:23]) * unit
    surface = sec4[23]
    raw_scale, raw_value = sec4[24], _uint(sec4[25:29])
    if raw_scale == 0xFF or raw_value == 0xFFFFFFFF:
        level = None
    else:
        level = _sint(sec4[25:29]) / 10 ** _sint(bytes([raw_scale]))
    member = sec4[36] if template in _ENSEMBLE_TEMPLATES else None
    stat = None
    start, end = forecast, forecast
    if template in _STAT_OFFSET:
        o = _STAT_OFFSET[template]
        stat = sec4[o]
        range_unit = _UNIT_HOURS.get(sec4[o + 2])
        if range_unit is None:
            raise NotGrib2(f"unit of time range {sec4[o + 2]} not supported")
        end = forecast + _uint(sec4[o + 3 : o + 7]) * range_unit
    return Header(
        offset=offset,
        length=length,
        discipline=discipline,
        centre=centre,
        reference_time=ref,
        template=template,
        category=category,
        number=number,
        surface=surface,
        level=level,
        member=member,
        stat=stat,
        start_hours=start,
        end_hours=end,
    )


def iter_headers(path, head_bytes: int = HEAD_BYTES):
    """Headers of every message of a local file (for calibration and tests)."""
    with open(path, "rb") as fh:
        offset = 0
        while True:
            fh.seek(offset)
            head = fh.read(head_bytes)
            if not head:
                return
            try:
                h = parse_header(head, offset)
            except NeedMore as exc:
                fh.seek(offset)
                h = parse_header(fh.read(exc.size), offset)
            yield h
            offset = h.end
