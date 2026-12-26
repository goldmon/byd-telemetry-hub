"""Export head-unit GPS tracks to standard GPX files (gpxpy).

Files are stored per vehicle: ``{gpx_dir}/{vin}/{trip_id}.gpx`` — the two
BYD vehicles' exports never share a directory. VIN / trip_id are validated
against a strict whitelist before being used in paths (no traversal).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger(__name__)

NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def _parse_time(value: Any) -> datetime | None:
    """Accept ISO-8601 strings or epoch seconds/milliseconds."""
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            ts = float(value)
            if ts > 1e12:  # milliseconds
                ts /= 1000.0
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        text = str(value).strip()
        if not text:
            return None
        if re.match(r"^\d+(\.\d+)?$", text):
            return _parse_time(float(text))
        iso = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def export_trip(
    gpx_dir: str | Path, vin: str, trip_id: str, track: list[dict[str, Any]] | None
) -> Path | None:
    """Write ``track`` to ``{gpx_dir}/{vin}/{trip_id}.gpx``.

    Returns the written path, or ``None`` when there are no usable points
    (the trip row is still stored in SQLite; only the GPX file is skipped).
    Raises ValueError on unsafe vin/trip_id.
    """
    if not NAME_RE.match(vin):
        raise ValueError(f"unsafe vin for path: {vin!r}")
    if not NAME_RE.match(trip_id):
        raise ValueError(f"unsafe trip_id for path: {trip_id!r}")

    points = []
    for p in track or []:
        try:
            lat, lon = float(p["lat"]), float(p["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            continue
        ele = p.get("ele")
        try:
            ele = float(ele) if ele is not None else None
        except (TypeError, ValueError):
            ele = None
        points.append((lat, lon, ele, _parse_time(p.get("time"))))

    if not points:
        return None

    try:  # gpxpy >= 1.6 layout
        from gpxpy.gpx import GPX, GPXTrack, GPXTrackSegment, GPXTrackPoint
    except ImportError:  # pragma: no cover - older gpxpy layout
        from gpxpy import GPX, GPXTrack, GPXTrackSegment, GPXTrackPoint

    gpx = GPX()
    pts = [
        GPXTrackPoint(latitude=lat, longitude=lon, elevation=ele, time=ts)
        for lat, lon, ele, ts in points
    ]
    segment = GPXTrackSegment(points=pts)  # works on gpxpy >=1.6 and older layouts
    track_obj = GPXTrack(name=trip_id)
    track_obj.segments.append(segment)
    gpx.tracks.append(track_obj)

    out_dir = Path(gpx_dir) / vin
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{trip_id}.gpx"
    xml = gpx.to_xml()  # str or bytes depending on gpxpy version
    if isinstance(xml, bytes):
        path.write_bytes(xml)
    else:
        path.write_text(xml, encoding="utf-8")
    _LOGGER.info("GPX exported: %s (%d points)", path, len(points))
    return path
