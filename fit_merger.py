#!/usr/bin/env python3
"""
FIT file downloader and merger for combining Garmin sensor data with Zwift route data.

Strategy:
- Base file: Garmin activity .FIT (keeps all Garmin sensor data, device attribution,
  Firstbeat/training metrics, developer fields, and undocumented Garmin messages).
- Route overlay: Zwift activity .FIT (injects GPS lat/lon, distance, elevation/altitude,
  speed, and grade onto timestamp-matched records, laps, and session summary).
"""

from __future__ import annotations

import argparse
import bisect
import io
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fit_tool import FitCRCError, FitEncodingError, FitFile, FitFileBuilder
from fit_tool.data_message import DataMessage
from fit_tool.definition_message import DefinitionMessage
from fit_tool.field import Field
from fit_tool.profile.messages.lap_message import LapMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.messages.session_message import SessionMessage
from fit_tool.profile.messages.sport_message import SportMessage
from fit_tool.profile.profile_type import SubSport


@dataclass
class MergeReport:
    """Summary of a completed FIT file merge."""

    output_path: Path
    garmin_record_count: int
    zwift_record_count: int
    matched_record_count: int
    alignment_mode: str
    gps_points_added: int
    total_distance_m: float | None
    total_ascent_m: int | None
    total_descent_m: int | None
    timestamp_shift_seconds: int
    sub_sport_updated: bool


def extract_fit_bytes(raw_bytes: bytes) -> bytes:
    """Extract raw .FIT bytes from either a Garmin Connect .zip archive or a raw .fit payload."""
    if not raw_bytes:
        raise ValueError("Empty activity payload received.")

    # Garmin Connect ORIGINAL downloads return a ZIP archive containing one .fit file
    if raw_bytes[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            fit_names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
            if not fit_names:
                raise ValueError(f"ZIP archive does not contain a .fit file: {zf.namelist()}")
            return zf.read(fit_names[0])

    # Raw FIT file: header contains ".FIT" at bytes 8..12
    if len(raw_bytes) >= 12 and raw_bytes[8:12] == b".FIT":
        return raw_bytes

    raise ValueError("Downloaded data is neither a valid ZIP archive nor a .FIT file.")


def download_activity_fit(
    api: Any,
    activity_id: int | str,
    output_dir: Path,
    prefix: str,
) -> tuple[Path, Path | None]:
    """
    Download an activity's original .FIT file from Garmin Connect.

    Saves both the extracted .fit file and (when returned as a zip) the original .zip backup.
    Returns (fit_path, zip_backup_path_or_None).
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_bytes = api.download_activity(
        str(activity_id),
        dl_fmt=api.ActivityDownloadFormat.ORIGINAL,
    )

    zip_path: Path | None = None
    if raw_bytes[:4] == b"PK\x03\x04":
        zip_path = output_dir / f"{prefix}_{activity_id}_original.zip"
        zip_path.write_bytes(raw_bytes)

    fit_bytes = extract_fit_bytes(raw_bytes)
    fit_path = output_dir / f"{prefix}_{activity_id}.fit"
    fit_path.write_bytes(fit_bytes)
    return fit_path, zip_path


def _extract_upload_result(response: Any) -> tuple[int | str | None, list[str]]:
    """
    Parse Garmin Connect's upload_activity response.

    Returns (internal_activity_id_or_None, failure_messages).
    """
    if hasattr(response, "json"):
        data = response.json()
    elif isinstance(response, dict):
        data = response
    else:
        return None, []

    detailed = data.get("detailedImportResult") or {}
    failures: list[str] = []
    for failure in detailed.get("failures") or []:
        msgs = failure.get("messages") or []
        if msgs:
            for msg in msgs:
                content = msg.get("content") or str(msg)
                failures.append(content)
        else:
            failures.append(str(failure))

    successes = detailed.get("successes") or []
    for success in successes:
        internal_id = success.get("internalId")
        if internal_id is not None:
            return internal_id, failures

    return None, failures


def _fetch_candidate_activities(api: Any, activity_date: str | None) -> list[dict[str, Any]]:
    """Fetch activities around activity_date (or recent activities) to spot async uploads."""
    if activity_date and hasattr(api, "get_activities_by_date"):
        try:
            return api.get_activities_by_date(activity_date, activity_date) or []
        except Exception:
            pass
    return api.get_activities(0, 20) or []


def upload_and_rename_activity(
    api: Any,
    fit_path: Path | str,
    title: str,
    *,
    activity_date: str | None = None,
    poll_attempts: int = 8,
    poll_interval_seconds: float = 2.0,
) -> int | str:
    """
    Upload a merged .FIT file to Garmin Connect and set its activity title.

    FIT activity files do not carry an activity title field, so Garmin assigns a
    default title on import. This function uploads the file and then applies the
    desired title (e.g. the original Zwift activity name) via set_activity_name().

    Returns the newly created Garmin activity ID.
    """
    # Snapshot activity IDs before upload in case Garmin processes asynchronously
    pre_upload_ids: set[Any] = set()
    try:
        existing = _fetch_candidate_activities(api, activity_date)
        pre_upload_ids = {a.get("activityId") for a in existing if a.get("activityId") is not None}
    except Exception:
        pass

    response = api.upload_activity(str(fit_path))
    activity_id, failures = _extract_upload_result(response)

    if failures and activity_id is None:
        raise RuntimeError("; ".join(failures))

    # If Garmin processed the upload asynchronously, poll for the new activity ID
    if activity_id is None:
        for _ in range(poll_attempts):
            time.sleep(poll_interval_seconds)
            candidates = _fetch_candidate_activities(api, activity_date)
            for act in candidates:
                candidate_id = act.get("activityId")
                if candidate_id is not None and candidate_id not in pre_upload_ids:
                    activity_id = candidate_id
                    break
            if activity_id is not None:
                break

    if activity_id is None:
        raise RuntimeError(
            "Activity was uploaded, but could not determine the new Garmin activity ID to rename it."
        )

    if title:
        api.set_activity_name(str(activity_id), title)

    return activity_id


def _set_field(message: DataMessage, field_name: str, value: Any) -> bool:
    """
    Set a named field on a decoded DataMessage, enabling growth and clearing cached
    definition_message when needed so FitFileBuilder emits an updated DefinitionMessage.
    """
    if value is None:
        return False

    field = message.get_field_by_name(field_name)
    if field is None:
        return False

    had_field = field.is_valid()
    old_size = field.size
    field.growable = True
    try:
        sub_field = field.get_valid_sub_field(message.fields)
        field.set_value(0, value, sub_field)
    except (FitEncodingError, ValueError, TypeError):
        return False

    if not had_field or field.size != old_size:
        message.definition_message = None

    return True


def _clear_field(message: DataMessage, field_name: str) -> None:
    """Clear a named field on a decoded DataMessage and invalidate its cached definition."""
    field = message.get_field_by_name(field_name)
    if field is not None and field.is_valid():
        field.clear()
        message.definition_message = None


def _first_not_none(*values: Any) -> Any:
    """Return the first value that is not None (preserving 0 / 0.0)."""
    for value in values:
        if value is not None:
            return value
    return None


def _get_altitude(record: RecordMessage) -> float | None:
    """Return the best available altitude reading (preferring enhanced_altitude)."""
    if record.enhanced_altitude is not None:
        return record.enhanced_altitude
    return record.altitude


def _get_speed(record: RecordMessage) -> float | None:
    """Return the best available speed reading (preferring enhanced_speed)."""
    if record.enhanced_speed is not None:
        return record.enhanced_speed
    return record.speed


def _find_nearest_record(
    target_ts: int,
    zwift_timestamps: list[int],
    zwift_records: list[RecordMessage],
    max_diff_ms: int,
) -> RecordMessage | None:
    """Find the Zwift RecordMessage closest to target_ts within max_diff_ms."""
    if not zwift_timestamps:
        return None

    idx = bisect.bisect_left(zwift_timestamps, target_ts)
    best_record: RecordMessage | None = None
    best_diff = max_diff_ms + 1

    for candidate_idx in (idx - 1, idx):
        if 0 <= candidate_idx < len(zwift_timestamps):
            diff = abs(zwift_timestamps[candidate_idx] - target_ts)
            if diff <= max_diff_ms and diff < best_diff:
                best_diff = diff
                best_record = zwift_records[candidate_idx]

    return best_record


def _compute_route_stats(records: list[RecordMessage]) -> dict[str, Any]:
    """Compute summary distance, elevation, speed, and bounding-box stats from merged records."""
    lats: list[float] = []
    lons: list[float] = []
    alts: list[float] = []
    speeds: list[float] = []
    distances: list[float] = []

    for rec in records:
        if rec.position_lat is not None and rec.position_long is not None:
            lats.append(rec.position_lat)
            lons.append(rec.position_long)
        alt = _get_altitude(rec)
        if alt is not None:
            alts.append(alt)
        spd = _get_speed(rec)
        if spd is not None:
            speeds.append(spd)
        if rec.distance is not None:
            distances.append(rec.distance)

    stats: dict[str, Any] = {}
    if distances:
        stats["total_distance"] = max(0.0, distances[-1] - distances[0])
    if lats and lons:
        stats["start_position_lat"] = lats[0]
        stats["start_position_long"] = lons[0]
        stats["end_position_lat"] = lats[-1]
        stats["end_position_long"] = lons[-1]
        stats["nec_lat"] = max(lats)
        stats["nec_long"] = max(lons)
        stats["swc_lat"] = min(lats)
        stats["swc_long"] = min(lons)
    if alts:
        stats["avg_altitude"] = sum(alts) / len(alts)
        stats["min_altitude"] = min(alts)
        stats["max_altitude"] = max(alts)
        ascent = 0.0
        descent = 0.0
        for prev_alt, curr_alt in zip(alts, alts[1:]):
            delta = curr_alt - prev_alt
            if delta > 0:
                ascent += delta
            elif delta < 0:
                descent += -delta
        stats["total_ascent"] = round(ascent)
        stats["total_descent"] = round(descent)
    if speeds:
        stats["avg_speed"] = sum(speeds) / len(speeds)
        stats["max_speed"] = max(speeds)

    return stats


def _apply_altitude_speed_fields(
    message: DataMessage,
    *,
    avg_alt: float | None = None,
    min_alt: float | None = None,
    max_alt: float | None = None,
    avg_spd: float | None = None,
    max_spd: float | None = None,
) -> None:
    """Write both standard and enhanced altitude/speed summary fields onto a Lap or Session."""
    if avg_alt is not None:
        _set_field(message, "enhanced_avg_altitude", avg_alt)
        _set_field(message, "avg_altitude", avg_alt)
    if min_alt is not None:
        _set_field(message, "enhanced_min_altitude", min_alt)
        _set_field(message, "min_altitude", min_alt)
    if max_alt is not None:
        _set_field(message, "enhanced_max_altitude", max_alt)
        _set_field(message, "max_altitude", max_alt)
    if avg_spd is not None:
        _set_field(message, "enhanced_avg_speed", avg_spd)
        _set_field(message, "avg_speed", avg_spd)
    if max_spd is not None:
        _set_field(message, "enhanced_max_speed", max_spd)
        _set_field(message, "max_speed", max_spd)


def _shift_message_timestamps(message: DataMessage, shift_seconds: int) -> None:
    """Shift all date_time (ms) and local_date_time (s) fields on a DataMessage."""
    if shift_seconds == 0:
        return

    shift_ms = shift_seconds * 1000
    for field in message.fields:
        if not field.has_value():
            continue
        if field.type_name == "date_time":
            val = field.get_value(0)
            if val is not None:
                field.set_value(0, val + shift_ms)
        elif field.type_name == "local_date_time":
            val = field.get_value(0)
            if val is not None:
                field.set_value(0, val + shift_seconds)


def _read_strings_from_bytes_tolerant(
    self: Field, bytes_buffer: bytes, offset: int = 0, size: int | None = None
) -> None:
    """
    UTF-8 tolerant replacement for Field.read_strings_from_bytes.

    Some C/C++ FIT encoders (notably Zwift) write null-terminated strings into a
    fixed-size buffer without zeroing trailing bytes, leaving non-UTF-8 garbage
    after the null terminator that crashes strict UTF-8 decoding.
    """
    end = None if size is None else offset + size
    raw = bytes(bytes_buffer[offset:end])
    try:
        string_container = raw.decode("utf-8")
    except UnicodeDecodeError:
        null_idx = raw.find(b"\x00")
        if null_idx != -1:
            string_container = raw[:null_idx].decode("utf-8", errors="replace") + "\x00"
        else:
            string_container = raw.decode("utf-8", errors="replace")

    strings = string_container.split("\u0000")
    strings = strings[:-1]
    strings = [x for x in strings if x]
    self.encoded_values = []
    self.encoded_values.extend(strings)


def _read_fit_file(path: Path | str) -> FitFile:
    """
    Read a .FIT file safely across real-world Garmin & Zwift quirks:
    - Tolerates 0x0000 optional 14-byte header CRC (common in Zwift FIT files)
    - Tolerates non-UTF-8 padding bytes after null terminators in fixed string buffers
    """
    data = Path(path).read_bytes()
    original_reader = Field.read_strings_from_bytes
    Field.read_strings_from_bytes = _read_strings_from_bytes_tolerant  # type: ignore[method-assign]
    try:
        try:
            return FitFile.from_bytes(data, check_crc=True)
        except FitCRCError:
            return FitFile.from_bytes(data, check_crc=False)
    finally:
        Field.read_strings_from_bytes = original_reader  # type: ignore[method-assign]


def merge_fit_files(
    garmin_fit_path: Path | str,
    zwift_fit_path: Path | str,
    output_path: Path | str,
    *,
    max_time_diff_seconds: float = 5.0,
    timestamp_shift_seconds: int = 0,
) -> MergeReport:
    """
    Merge a Garmin .FIT file (sensor/training base) with a Zwift .FIT file (route/terrain overlay).

    Preserves all Garmin messages (file_id, device_info, developer fields, proprietary Firstbeat
    messages, HR, power, cadence, calories, training effect) while injecting Zwift's GPS track,
    elevation profile, virtual distance, speed, and grade.

    Args:
        garmin_fit_path: Path to the base Garmin .FIT file.
        zwift_fit_path: Path to the Zwift .FIT file providing route/terrain data.
        output_path: Destination path for the merged .FIT file.
        max_time_diff_seconds: Maximum timestamp delta when matching Garmin & Zwift records.
        timestamp_shift_seconds: Optional offset applied to all timestamps (useful for test
            uploads alongside existing activities without triggering Garmin's duplicate check).

    Returns:
        MergeReport summarizing the merged file.
    """
    garmin_fit = _read_fit_file(garmin_fit_path)
    zwift_fit = _read_fit_file(zwift_fit_path)

    # Extract Zwift records and session
    zwift_records: list[RecordMessage] = []
    zwift_session: SessionMessage | None = None
    for rec in zwift_fit.records:
        msg = rec.message
        if isinstance(msg, RecordMessage) and msg.timestamp is not None:
            zwift_records.append(msg)
        elif isinstance(msg, SessionMessage) and zwift_session is None:
            zwift_session = msg

    zwift_records.sort(key=lambda r: r.timestamp)
    zwift_timestamps = [r.timestamp for r in zwift_records]

    # Collect Garmin records, laps, sessions
    garmin_records: list[RecordMessage] = [
        rec.message
        for rec in garmin_fit.records
        if isinstance(rec.message, RecordMessage)
    ]
    garmin_laps: list[LapMessage] = [
        rec.message
        for rec in garmin_fit.records
        if isinstance(rec.message, LapMessage)
    ]
    garmin_sessions: list[SessionMessage] = [
        rec.message
        for rec in garmin_fit.records
        if isinstance(rec.message, SessionMessage)
    ]

    max_diff_ms = int(max_time_diff_seconds * 1000)

    # Decide alignment mode: wall-clock timestamps first, fall back to relative start offset
    # if device clocks diverged significantly (<10% matched).
    wall_matches = sum(
        1
        for g_rec in garmin_records
        if g_rec.timestamp is not None
        and _find_nearest_record(g_rec.timestamp, zwift_timestamps, zwift_records, max_diff_ms)
        is not None
    )

    alignment_mode = "wall_clock"
    time_offset_ms = 0
    garmin_ts_list = [r.timestamp for r in garmin_records if r.timestamp is not None]
    if (
        garmin_ts_list
        and zwift_timestamps
        and wall_matches < max(1, int(0.1 * len(garmin_ts_list)))
    ):
        alignment_mode = "relative_offset"
        time_offset_ms = zwift_timestamps[0] - garmin_ts_list[0]

    matched_count = 0
    gps_points_added = 0
    last_distance: float | None = None

    for g_rec in garmin_records:
        if g_rec.timestamp is None:
            continue

        z_rec = _find_nearest_record(
            g_rec.timestamp + time_offset_ms,
            zwift_timestamps,
            zwift_records,
            max_diff_ms,
        )
        if z_rec is None:
            continue

        matched_count += 1

        # GPS coordinates
        if z_rec.position_lat is not None and z_rec.position_long is not None:
            lat_ok = _set_field(g_rec, "position_lat", z_rec.position_lat)
            lon_ok = _set_field(g_rec, "position_long", z_rec.position_long)
            if lat_ok and lon_ok:
                gps_points_added += 1

        # Virtual distance (ensure monotonic non-decreasing)
        if z_rec.distance is not None:
            dist = z_rec.distance
            if last_distance is not None and dist < last_distance:
                dist = last_distance
            _set_field(g_rec, "distance", dist)
            last_distance = dist

        # Elevation / altitude
        z_alt = _get_altitude(z_rec)
        if z_alt is not None:
            _set_field(g_rec, "enhanced_altitude", z_alt)
            _set_field(g_rec, "altitude", z_alt)

        # Speed
        z_spd = _get_speed(z_rec)
        if z_spd is not None:
            _set_field(g_rec, "enhanced_speed", z_spd)
            _set_field(g_rec, "speed", z_spd)

        # Clear stale Garmin wheel compressed_speed_distance if we replaced speed/distance
        if z_rec.distance is not None or z_spd is not None:
            _clear_field(g_rec, "compressed_speed_distance")

        # Grade
        if z_rec.grade is not None:
            _set_field(g_rec, "grade", z_rec.grade)

    # Compute overall route stats from merged records as fallback
    overall_stats = _compute_route_stats(garmin_records)

    # Update Lap messages
    for lap in garmin_laps:
        lap_start = lap.start_time
        lap_end = lap.timestamp
        if lap_start is not None and lap_end is not None:
            lap_records = [
                r
                for r in garmin_records
                if r.timestamp is not None and lap_start <= r.timestamp <= lap_end
            ]
        else:
            lap_records = garmin_records

        lap_stats = _compute_route_stats(lap_records)

        # For single-lap rides, prefer Zwift session totals for distance/ascent/descent
        if len(garmin_laps) == 1 and zwift_session is not None:
            if zwift_session.total_distance is not None:
                lap_stats["total_distance"] = zwift_session.total_distance
            if zwift_session.total_ascent is not None:
                lap_stats["total_ascent"] = zwift_session.total_ascent
            if zwift_session.total_descent is not None:
                lap_stats["total_descent"] = zwift_session.total_descent

        for key in (
            "total_distance",
            "total_ascent",
            "total_descent",
            "start_position_lat",
            "start_position_long",
            "end_position_lat",
            "end_position_long",
            "nec_lat",
            "nec_long",
            "swc_lat",
            "swc_long",
        ):
            if key in lap_stats:
                _set_field(lap, key, lap_stats[key])

        _apply_altitude_speed_fields(
            lap,
            avg_alt=lap_stats.get("avg_altitude"),
            min_alt=lap_stats.get("min_altitude"),
            max_alt=lap_stats.get("max_altitude"),
            avg_spd=lap_stats.get("avg_speed"),
            max_spd=lap_stats.get("max_speed"),
        )

    # Update Session messages
    sub_sport_updated = False
    final_distance: float | None = None
    final_ascent: int | None = None
    final_descent: int | None = None

    for session in garmin_sessions:
        # Prefer Zwift session summary fields, falling back to stats computed from records
        z_s = zwift_session

        total_distance = (
            z_s.total_distance
            if (z_s is not None and z_s.total_distance is not None)
            else overall_stats.get("total_distance")
        )
        total_ascent = (
            z_s.total_ascent
            if (z_s is not None and z_s.total_ascent is not None)
            else overall_stats.get("total_ascent")
        )
        total_descent = (
            z_s.total_descent
            if (z_s is not None and z_s.total_descent is not None)
            else overall_stats.get("total_descent")
        )

        if total_distance is not None:
            _set_field(session, "total_distance", total_distance)
            final_distance = total_distance
        if total_ascent is not None:
            _set_field(session, "total_ascent", int(total_ascent))
            final_ascent = int(total_ascent)
        if total_descent is not None:
            _set_field(session, "total_descent", int(total_descent))
            final_descent = int(total_descent)

        # Speed & altitude summaries
        avg_alt = _first_not_none(
            z_s.enhanced_avg_altitude if z_s is not None else None,
            z_s.avg_altitude if z_s is not None else None,
            overall_stats.get("avg_altitude"),
        )
        min_alt = _first_not_none(
            z_s.enhanced_min_altitude if z_s is not None else None,
            z_s.min_altitude if z_s is not None else None,
            overall_stats.get("min_altitude"),
        )
        max_alt = _first_not_none(
            z_s.enhanced_max_altitude if z_s is not None else None,
            z_s.max_altitude if z_s is not None else None,
            overall_stats.get("max_altitude"),
        )

        avg_spd = _first_not_none(
            z_s.enhanced_avg_speed if z_s is not None else None,
            z_s.avg_speed if z_s is not None else None,
            overall_stats.get("avg_speed"),
        )
        max_spd = _first_not_none(
            z_s.enhanced_max_speed if z_s is not None else None,
            z_s.max_speed if z_s is not None else None,
            overall_stats.get("max_speed"),
        )

        _apply_altitude_speed_fields(
            session,
            avg_alt=avg_alt,
            min_alt=min_alt,
            max_alt=max_alt,
            avg_spd=avg_spd,
            max_spd=max_spd,
        )

        # Position & bounding-box fields
        for pos_field in (
            "start_position_lat",
            "start_position_long",
            "end_position_lat",
            "end_position_long",
            "nec_lat",
            "nec_long",
            "swc_lat",
            "swc_long",
        ):
            val = getattr(z_s, pos_field, None) if z_s is not None else None
            if val is None:
                val = overall_stats.get(pos_field)
            if val is not None:
                _set_field(session, pos_field, val)

        # Grade summary fields from Zwift session if present
        if z_s is not None:
            for grade_field in (
                "avg_grade",
                "avg_pos_grade",
                "avg_neg_grade",
                "max_pos_grade",
                "max_neg_grade",
            ):
                val = getattr(z_s, grade_field, None)
                if val is not None:
                    _set_field(session, grade_field, val)

        # Switch sub_sport to VIRTUAL_ACTIVITY so Garmin Connect renders the GPS map
        if gps_points_added > 0 and session.sub_sport in (
            None,
            SubSport.INDOOR_CYCLING,
            SubSport.INDOOR_CYCLING.value,
            SubSport.GENERIC,
            SubSport.GENERIC.value,
        ):
            if _set_field(session, "sub_sport", SubSport.VIRTUAL_ACTIVITY.value):
                sub_sport_updated = True

    # Keep SportMessage (if present) consistent with SessionMessage sub_sport
    if sub_sport_updated:
        for rec in garmin_fit.records:
            msg = rec.message
            if isinstance(msg, SportMessage) and msg.sub_sport in (
                None,
                SubSport.INDOOR_CYCLING,
                SubSport.INDOOR_CYCLING.value,
                SubSport.GENERIC,
                SubSport.GENERIC.value,
            ):
                _set_field(msg, "sub_sport", SubSport.VIRTUAL_ACTIVITY.value)

    # Rebuild the FIT file from Garmin's messages (preserving order, device info,
    # developer fields, unknown fields, and proprietary Garmin GenericMessages)
    builder = FitFileBuilder(auto_define=True)
    for rec in garmin_fit.records:
        msg = rec.message
        if isinstance(msg, DefinitionMessage):
            continue
        if isinstance(msg, DataMessage):
            if timestamp_shift_seconds != 0:
                _shift_message_timestamps(msg, timestamp_shift_seconds)
            builder.add(msg)

    merged_fit = builder.build()
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    merged_fit.to_file(str(out_path))

    return MergeReport(
        output_path=out_path,
        garmin_record_count=len(garmin_records),
        zwift_record_count=len(zwift_records),
        matched_record_count=matched_count,
        alignment_mode=alignment_mode,
        gps_points_added=gps_points_added,
        total_distance_m=final_distance,
        total_ascent_m=final_ascent,
        total_descent_m=final_descent,
        timestamp_shift_seconds=timestamp_shift_seconds,
        sub_sport_updated=sub_sport_updated,
    )


def _cli() -> None:
    parser = argparse.ArgumentParser(
        description="Merge a Garmin sensor .FIT file with a Zwift route .FIT file."
    )
    parser.add_argument("garmin_fit", help="Path to the base Garmin .FIT file")
    parser.add_argument("zwift_fit", help="Path to the Zwift route .FIT file")
    parser.add_argument(
        "-o",
        "--output",
        default="merged_activity.fit",
        help="Output path for the merged .FIT file (default: merged_activity.fit)",
    )
    parser.add_argument(
        "--max-time-diff",
        type=float,
        default=5.0,
        help="Max seconds between matched Garmin & Zwift records (default: 5.0)",
    )
    parser.add_argument(
        "--shift-seconds",
        type=int,
        default=0,
        help="Shift all timestamps by N seconds (useful for side-by-side test uploads in Garmin Connect)",
    )
    args = parser.parse_args()

    report = merge_fit_files(
        args.garmin_fit,
        args.zwift_fit,
        args.output,
        max_time_diff_seconds=args.max_time_diff,
        timestamp_shift_seconds=args.shift_seconds,
    )
    print(f"✅ Merged FIT file written to: {report.output_path}")
    print(
        f"   Records matched: {report.matched_record_count}/{report.garmin_record_count} "
        f"(Zwift had {report.zwift_record_count}, mode={report.alignment_mode})"
    )
    print(f"   GPS points added: {report.gps_points_added}")
    if report.total_distance_m is not None:
        print(f"   Total distance: {report.total_distance_m / 1000:.2f} km")
    if report.total_ascent_m is not None or report.total_descent_m is not None:
        print(
            f"   Elevation: +{report.total_ascent_m or 0} m / -{report.total_descent_m or 0} m"
        )
    if report.sub_sport_updated:
        print("   Sub-sport updated: VIRTUAL_ACTIVITY (enables map rendering in Garmin Connect)")
    if report.timestamp_shift_seconds:
        print(f"   Timestamp shift applied: {report.timestamp_shift_seconds:+d} s")


if __name__ == "__main__":
    _cli()
