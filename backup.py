#!/usr/bin/env python3
"""
Safety-first backup, verified pair replacement, and restore utilities for garmin-zwift-merger.

Provides:
1. Full resumable backup of all Garmin Connect activities (original .zip/.fit + metadata JSON + SHA-256 manifest).
2. Per-pair security backup + strict merged .FIT validation BEFORE any deletion on Garmin Connect.
3. Safe replacement with automatic rollback on upload failure and post-upload verification snapshot.
4. One-command restore of any backed-up pair.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fit_tool import FitFile

from fit_merger import (
    MergeReport,
    download_activity_fit,
    merge_fit_files,
    upload_and_rename_activity,
)


DEFAULT_FULL_BACKUP_DIR = Path("backups/full_backup")
DEFAULT_PAIRS_BACKUP_DIR = Path("backups/merged_pairs")


@dataclass
class FullBackupReport:
    backup_dir: Path
    total_activities: int
    backed_up: int
    skipped_existing: int
    metadata_only: int
    failed: int
    manifest_path: Path


@dataclass
class PreparedPair:
    pair_dir: Path
    manifest_path: Path
    garmin_id: int | str
    zwift_id: int | str
    garmin_title: str
    zwift_title: str
    start_date: str
    garmin_fit_path: Path
    zwift_fit_path: Path
    garmin_zip_path: Path | None
    zwift_zip_path: Path | None
    merged_fit_path: Path
    garmin_sha256: str
    zwift_sha256: str
    merged_sha256: str
    merge_report: MergeReport


@dataclass
class ReplacementResult:
    pair_dir: Path
    garmin_id: int | str
    zwift_id: int | str
    merged_activity_id: int | str | None
    target_title: str
    status: str  # "completed", "rolled_back", "failed"
    error: str | None = None
    restored_ids: dict[str, int | str] | None = None


def sha256_file(path: Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    tmp_path.replace(path)


def _is_rate_limit_error(exc: Exception) -> bool:
    err = str(exc)
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status == 429 or "429" in err or "Too Many Requests" in err


def _is_not_found_error(exc: Exception) -> bool:
    err = str(exc)
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status == 404 or "404" in err


def _is_conflict_error(exc: Exception) -> bool:
    err = str(exc)
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status == 409 or "409" in err or "Conflict" in err


def _call_with_backoff(
    fn: Callable[..., Any],
    *args: Any,
    max_retries: int = 3,
    base_delay: float = 5.0,
    on_retry: Callable[[int, int, float], None] | None = None,
    **kwargs: Any,
) -> Any:
    """Invoke a Garmin API call with exponential backoff on HTTP 429 rate limits."""
    for attempt in range(max_retries + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            if _is_rate_limit_error(exc) and attempt < max_retries:
                wait = base_delay * (2**attempt)
                if on_retry:
                    on_retry(attempt + 1, max_retries, wait)
                time.sleep(wait)
                continue
            raise


def fetch_all_activities(
    api: Any,
    *,
    batch_size: int = 100,
    delay_seconds: float = 0.25,
    on_batch: Callable[[int], None] | None = None,
    on_retry: Callable[[int, int, float], None] | None = None,
) -> list[dict[str, Any]]:
    """Paginate through every activity in the Garmin Connect account."""
    all_activities: list[dict[str, Any]] = []
    start = 0

    while True:
        batch = _call_with_backoff(
            api.get_activities, start, batch_size, on_retry=on_retry
        ) or []
        if not batch:
            break
        all_activities.extend(batch)
        if on_batch:
            on_batch(len(all_activities))
        if len(batch) < batch_size:
            break
        start += len(batch)
        if delay_seconds > 0:
            time.sleep(delay_seconds)

    return all_activities


def has_full_backup(backup_dir: Path = DEFAULT_FULL_BACKUP_DIR) -> tuple[bool, Path | None, int]:
    """Check whether a full backup manifest already exists and how many activities it covers."""
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.exists():
        return False, None, 0
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        entries = data.get("activities") or {}
        return len(entries) > 0, manifest_path, len(entries)
    except Exception:
        return False, None, 0


def backup_all_activities(
    api: Any,
    *,
    backup_dir: Path = DEFAULT_FULL_BACKUP_DIR,
    batch_size: int = 100,
    delay_seconds: float = 0.35,
    max_activities: int | None = None,
    on_batch: Callable[[int], None] | None = None,
    on_retry: Callable[[int, int, float], None] | None = None,
    on_progress: Callable[[int, int, str, str], None] | None = None,
) -> FullBackupReport:
    """
    Create or resume a full local backup of every Garmin Connect activity.

    Saves for each activity:
    - <id>_metadata.json (summary JSON including title, description, sport type)
    - <id>_original.zip (or .fit) downloaded via ActivityDownloadFormat.ORIGINAL
    - manifest.json with SHA-256 hashes and per-activity status (updated incrementally)
    """
    backup_dir.mkdir(parents=True, exist_ok=True)
    activities_dir = backup_dir / "activities"
    activities_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = backup_dir / "manifest.json"
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            manifest = {}
    else:
        manifest = {}

    manifest.setdefault("created_at", _utc_now_iso())
    entries: dict[str, Any] = manifest.setdefault("activities", {})

    all_activities = fetch_all_activities(
        api,
        batch_size=batch_size,
        delay_seconds=delay_seconds,
        on_batch=on_batch,
        on_retry=on_retry,
    )
    if max_activities is not None:
        all_activities = all_activities[:max_activities]

    # Save master activity list + timestamped snapshot
    timestamp_tag = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    _write_json(backup_dir / "activities_index.json", all_activities)
    _write_json(backup_dir / f"activities_index_{timestamp_tag}.json", all_activities)

    backed_up = 0
    skipped_existing = 0
    metadata_only = 0
    failed = 0
    total = len(all_activities)

    for idx, activity in enumerate(all_activities, 1):
        act_id = str(activity.get("activityId"))
        act_name = activity.get("activityName") or "Unnamed"
        start_local = (activity.get("startTimeLocal") or "")[:10]
        label = f"{start_local} | {act_name} (ID: {act_id})"

        # Resume support: skip if already backed up and file still exists on disk
        existing = entries.get(act_id)
        if existing and existing.get("status") in ("backed_up", "metadata_only"):
            meta_ok = (activities_dir / existing.get("metadata_file", "")).is_file()
            data_file = existing.get("data_file")
            data_ok = True if not data_file else (activities_dir / data_file).is_file()
            if meta_ok and data_ok:
                skipped_existing += 1
                if on_progress:
                    on_progress(idx, total, "skipped", label)
                continue

        meta_filename = f"{act_id}_metadata.json"
        meta_path = activities_dir / meta_filename
        _write_json(meta_path, activity)

        try:
            raw_bytes = _call_with_backoff(
                api.download_activity,
                act_id,
                dl_fmt=api.ActivityDownloadFormat.ORIGINAL,
                on_retry=on_retry,
            )

            if not raw_bytes:
                metadata_only += 1
                entries[act_id] = {
                    "activityId": act_id,
                    "activityName": act_name,
                    "startTimeLocal": activity.get("startTimeLocal"),
                    "status": "metadata_only",
                    "metadata_file": meta_filename,
                    "data_file": None,
                    "backed_up_at": _utc_now_iso(),
                }
                if on_progress:
                    on_progress(idx, total, "metadata_only", label)
            else:
                ext = "zip" if raw_bytes[:4] == b"PK\x03\x04" else "fit"
                data_filename = f"{act_id}_original.{ext}"
                data_path = activities_dir / data_filename
                data_path.write_bytes(raw_bytes)
                backed_up += 1
                entries[act_id] = {
                    "activityId": act_id,
                    "activityName": act_name,
                    "startTimeLocal": activity.get("startTimeLocal"),
                    "status": "backed_up",
                    "metadata_file": meta_filename,
                    "data_file": data_filename,
                    "size_bytes": len(raw_bytes),
                    "sha256": sha256_file(data_path),
                    "backed_up_at": _utc_now_iso(),
                }
                if on_progress:
                    on_progress(idx, total, "backed_up", label)

        except Exception as exc:
            if _is_not_found_error(exc):
                # Manual activities often have no downloadable ORIGINAL file
                metadata_only += 1
                entries[act_id] = {
                    "activityId": act_id,
                    "activityName": act_name,
                    "startTimeLocal": activity.get("startTimeLocal"),
                    "status": "metadata_only",
                    "metadata_file": meta_filename,
                    "data_file": None,
                    "note": "No original file available (404 - likely manual activity)",
                    "backed_up_at": _utc_now_iso(),
                }
                if on_progress:
                    on_progress(idx, total, "metadata_only", label)
            else:
                failed += 1
                entries[act_id] = {
                    "activityId": act_id,
                    "activityName": act_name,
                    "startTimeLocal": activity.get("startTimeLocal"),
                    "status": "failed",
                    "metadata_file": meta_filename,
                    "error": str(exc),
                    "backed_up_at": _utc_now_iso(),
                }
                if on_progress:
                    on_progress(idx, total, f"failed: {exc}", label)

        # Persist manifest periodically (and every item for small batches) for crash safety
        manifest["updated_at"] = _utc_now_iso()
        manifest["total_activities"] = total
        _write_json(manifest_path, manifest)

        if delay_seconds > 0 and idx < total:
            time.sleep(delay_seconds)

    return FullBackupReport(
        backup_dir=backup_dir,
        total_activities=total,
        backed_up=backed_up,
        skipped_existing=skipped_existing,
        metadata_only=metadata_only,
        failed=failed,
        manifest_path=manifest_path,
    )


def validate_merged_fit(fit_path: Path, report: MergeReport) -> None:
    """
    Strictly validate a merged .FIT file before allowing any destructive action.

    Raises ValueError if the file fails CRC/wire/profile/file-type validation
    or did not actually merge GPS/route records.
    """
    if not fit_path.is_file() or fit_path.stat().st_size == 0:
        raise ValueError(f"Merged FIT file missing or empty: {fit_path}")

    if report.matched_record_count <= 0:
        raise ValueError("Merged FIT matched 0 records between Garmin and Zwift.")

    if report.gps_points_added <= 0:
        raise ValueError("Merged FIT contains 0 GPS points from Zwift.")

    reloaded = FitFile.from_file(str(fit_path))
    validation = reloaded.validate()
    errors = [f for f in validation.findings if f.severity.name == "ERROR"]
    if errors:
        summary = "; ".join(f.message for f in errors[:5])
        raise ValueError(f"Merged FIT failed strict validation ({len(errors)} errors): {summary}")


def prepare_pair_backup_and_merge(
    api: Any,
    garmin_act: dict[str, Any],
    zwift_act: dict[str, Any],
    *,
    start_date: str,
    pairs_root: Path = DEFAULT_PAIRS_BACKUP_DIR,
    delay_seconds: float = 0.3,
) -> PreparedPair:
    """
    Phase 1 (read-only on Garmin Connect):
    - Download and verify security backups of both original activities (metadata + .zip + .fit).
    - Build and strictly validate the exact-timestamp merged .FIT file.
    - Persist pair_manifest.json with SHA-256 hashes.
    """
    garmin_id = garmin_act.get("activityId")
    zwift_id = zwift_act.get("activityId")
    garmin_title = garmin_act.get("activityName") or "Garmin Activity"
    zwift_title = zwift_act.get("activityName") or garmin_title

    pair_dir = pairs_root / f"{start_date}_garmin-{garmin_id}_zwift-{zwift_id}"
    pair_dir.mkdir(parents=True, exist_ok=True)

    # 1. Save full metadata JSON for both activities
    _write_json(pair_dir / f"garmin_{garmin_id}_metadata.json", garmin_act)
    _write_json(pair_dir / f"zwift_{zwift_id}_metadata.json", zwift_act)

    # 2. Download original FIT/ZIP backups
    garmin_fit_path, garmin_zip_path = _call_with_backoff(
        download_activity_fit, api, garmin_id, pair_dir, "garmin"
    )
    if delay_seconds > 0:
        time.sleep(delay_seconds)
    zwift_fit_path, zwift_zip_path = _call_with_backoff(
        download_activity_fit, api, zwift_id, pair_dir, "zwift"
    )

    if not garmin_fit_path.is_file() or garmin_fit_path.stat().st_size == 0:
        raise ValueError(f"Garmin backup FIT is missing or empty: {garmin_fit_path}")
    if not zwift_fit_path.is_file() or zwift_fit_path.stat().st_size == 0:
        raise ValueError(f"Zwift backup FIT is missing or empty: {zwift_fit_path}")

    garmin_sha = sha256_file(garmin_fit_path)
    zwift_sha = sha256_file(zwift_fit_path)

    # 3. Merge into exact-timestamp .FIT and strictly validate BEFORE touching Garmin Connect
    merged_fit_path = pair_dir / f"merged_{garmin_id}_{zwift_id}.fit"
    merge_report = merge_fit_files(
        garmin_fit_path,
        zwift_fit_path,
        merged_fit_path,
        timestamp_shift_seconds=0,
    )
    validate_merged_fit(merged_fit_path, merge_report)
    merged_sha = sha256_file(merged_fit_path)

    # 4. Write security manifest
    manifest_path = pair_dir / "pair_manifest.json"
    manifest = {
        "status": "prepared",
        "prepared_at": _utc_now_iso(),
        "start_date": start_date,
        "garmin": {
            "activityId": garmin_id,
            "activityName": garmin_title,
            "fit_file": garmin_fit_path.name,
            "zip_file": garmin_zip_path.name if garmin_zip_path else None,
            "metadata_file": f"garmin_{garmin_id}_metadata.json",
            "fit_sha256": garmin_sha,
        },
        "zwift": {
            "activityId": zwift_id,
            "activityName": zwift_title,
            "fit_file": zwift_fit_path.name,
            "zip_file": zwift_zip_path.name if zwift_zip_path else None,
            "metadata_file": f"zwift_{zwift_id}_metadata.json",
            "fit_sha256": zwift_sha,
        },
        "merged": {
            "target_title": zwift_title,
            "fit_file": merged_fit_path.name,
            "fit_sha256": merged_sha,
            "garmin_record_count": merge_report.garmin_record_count,
            "zwift_record_count": merge_report.zwift_record_count,
            "matched_record_count": merge_report.matched_record_count,
            "alignment_mode": merge_report.alignment_mode,
            "gps_points_added": merge_report.gps_points_added,
            "total_distance_m": merge_report.total_distance_m,
            "total_ascent_m": merge_report.total_ascent_m,
            "total_descent_m": merge_report.total_descent_m,
            "sub_sport_updated": merge_report.sub_sport_updated,
        },
        "deleted_original_ids": [],
        "uploaded": None,
    }
    _write_json(manifest_path, manifest)

    return PreparedPair(
        pair_dir=pair_dir,
        manifest_path=manifest_path,
        garmin_id=garmin_id,
        zwift_id=zwift_id,
        garmin_title=garmin_title,
        zwift_title=zwift_title,
        start_date=start_date,
        garmin_fit_path=garmin_fit_path,
        zwift_fit_path=zwift_fit_path,
        garmin_zip_path=garmin_zip_path,
        zwift_zip_path=zwift_zip_path,
        merged_fit_path=merged_fit_path,
        garmin_sha256=garmin_sha,
        zwift_sha256=zwift_sha,
        merged_sha256=merged_sha,
        merge_report=merge_report,
    )


def _rollback_originals(
    api: Any,
    prepared: PreparedPair,
    deleted_ids: list[int | str],
) -> dict[str, int | str]:
    """Attempt to re-upload any deleted original activities from the local security backup."""
    restored: dict[str, int | str] = {}
    targets = [
        ("garmin", prepared.garmin_id, prepared.garmin_fit_path, prepared.garmin_title),
        ("zwift", prepared.zwift_id, prepared.zwift_fit_path, prepared.zwift_title),
    ]
    for label, orig_id, fit_path, title in targets:
        if orig_id not in deleted_ids:
            continue
        try:
            new_id = upload_and_rename_activity(
                api,
                fit_path,
                title,
                activity_date=prepared.start_date,
            )
            restored[label] = new_id
        except Exception:
            pass
    return restored


def execute_pair_replacement(
    api: Any,
    prepared: PreparedPair,
    *,
    delete_settle_seconds: float = 2.0,
    upload_retries: int = 2,
    poll_attempts: int = 8,
    poll_interval_seconds: float = 2.0,
) -> ReplacementResult:
    """
    Phase 2 (mutates Garmin Connect with security verification + automatic rollback):
    1. Re-verify local backup SHA-256 checksums before deleting anything.
    2. Delete both original duplicate activities.
    3. Upload merged .FIT and apply the Zwift title (retrying on transient 409).
    4. On upload failure, automatically restore the deleted originals from backup.
    5. On upload success, capture a post-upload security snapshot (uploaded metadata + .zip/.fit).
    """
    manifest = json.loads(prepared.manifest_path.read_text(encoding="utf-8"))

    # 1. Verify all backup artifacts exist and match their recorded checksums before any delete
    for path, expected_sha, label in (
        (prepared.garmin_fit_path, prepared.garmin_sha256, "Garmin backup FIT"),
        (prepared.zwift_fit_path, prepared.zwift_sha256, "Zwift backup FIT"),
        (prepared.merged_fit_path, prepared.merged_sha256, "Merged FIT"),
    ):
        if not path.is_file() or sha256_file(path) != expected_sha:
            err = f"Pre-delete integrity check failed for {label}: {path}"
            manifest["status"] = "aborted_integrity_check"
            manifest["error"] = err
            _write_json(prepared.manifest_path, manifest)
            return ReplacementResult(
                pair_dir=prepared.pair_dir,
                garmin_id=prepared.garmin_id,
                zwift_id=prepared.zwift_id,
                merged_activity_id=None,
                target_title=prepared.zwift_title,
                status="failed",
                error=err,
            )

    # 2. Delete both original duplicates, recording each deletion immediately
    deleted_ids: list[int | str] = []
    try:
        for orig_id in (prepared.garmin_id, prepared.zwift_id):
            _call_with_backoff(api.delete_activity, str(orig_id))
            deleted_ids.append(orig_id)
            manifest["deleted_original_ids"] = deleted_ids
            manifest["status"] = "originals_deleted"
            _write_json(prepared.manifest_path, manifest)
    except Exception as exc:
        err = f"Failed while deleting original duplicates: {exc}"
        restored = _rollback_originals(api, prepared, deleted_ids)
        manifest["status"] = "rolled_back" if restored else "failed_during_delete"
        manifest["error"] = err
        manifest["restored_ids"] = restored
        _write_json(prepared.manifest_path, manifest)
        return ReplacementResult(
            pair_dir=prepared.pair_dir,
            garmin_id=prepared.garmin_id,
            zwift_id=prepared.zwift_id,
            merged_activity_id=None,
            target_title=prepared.zwift_title,
            status="rolled_back" if restored else "failed",
            error=err,
            restored_ids=restored or None,
        )

    if delete_settle_seconds > 0:
        time.sleep(delete_settle_seconds)

    # 3. Upload merged .FIT and set Zwift title (retry on transient 409 after deletion)
    new_activity_id: int | str | None = None
    last_exc: Exception | None = None
    for attempt in range(upload_retries + 1):
        try:
            new_activity_id = _call_with_backoff(
                upload_and_rename_activity,
                api,
                prepared.merged_fit_path,
                prepared.zwift_title,
                activity_date=prepared.start_date,
                poll_attempts=poll_attempts,
                poll_interval_seconds=poll_interval_seconds,
            )
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            if _is_conflict_error(exc) and attempt < upload_retries:
                if delete_settle_seconds > 0:
                    time.sleep(delete_settle_seconds * 1.5)
                continue
            break

    if new_activity_id is None:
        err = f"Upload/rename failed after deleting originals: {last_exc}"
        restored = _rollback_originals(api, prepared, deleted_ids)
        manifest["status"] = "rolled_back" if len(restored) == len(deleted_ids) else "needs_manual_restore"
        manifest["error"] = err
        manifest["restored_ids"] = restored
        _write_json(prepared.manifest_path, manifest)
        return ReplacementResult(
            pair_dir=prepared.pair_dir,
            garmin_id=prepared.garmin_id,
            zwift_id=prepared.zwift_id,
            merged_activity_id=None,
            target_title=prepared.zwift_title,
            status="rolled_back" if restored else "failed",
            error=err,
            restored_ids=restored or None,
        )

    # 4. Post-upload security backup snapshot of the newly uploaded merged activity
    uploaded_info: dict[str, Any] = {
        "activityId": new_activity_id,
        "title": prepared.zwift_title,
        "uploaded_at": _utc_now_iso(),
        "url": f"https://connect.garmin.com/modern/activity/{new_activity_id}",
    }
    try:
        if hasattr(api, "get_activity"):
            uploaded_meta = _call_with_backoff(api.get_activity, str(new_activity_id))
            meta_name = f"uploaded_{new_activity_id}_metadata.json"
            _write_json(prepared.pair_dir / meta_name, uploaded_meta)
            uploaded_info["metadata_file"] = meta_name
    except Exception as exc:
        uploaded_info["metadata_snapshot_warning"] = str(exc)

    try:
        up_fit, up_zip = _call_with_backoff(
            download_activity_fit, api, new_activity_id, prepared.pair_dir, "uploaded"
        )
        uploaded_info["fit_file"] = up_fit.name
        uploaded_info["zip_file"] = up_zip.name if up_zip else None
        uploaded_info["fit_sha256"] = sha256_file(up_fit)
    except Exception as exc:
        uploaded_info["fit_snapshot_warning"] = str(exc)

    manifest["status"] = "completed"
    manifest["uploaded"] = uploaded_info
    _write_json(prepared.manifest_path, manifest)

    return ReplacementResult(
        pair_dir=prepared.pair_dir,
        garmin_id=prepared.garmin_id,
        zwift_id=prepared.zwift_id,
        merged_activity_id=new_activity_id,
        target_title=prepared.zwift_title,
        status="completed",
    )


def restore_pair_from_backup(
    api: Any,
    pair_dir: Path | str,
    *,
    delete_merged: bool = True,
    delete_settle_seconds: float = 2.0,
) -> dict[str, Any]:
    """
    Restore the original Garmin & Zwift activities from a per-pair security backup folder.
    """
    p_dir = Path(pair_dir)
    manifest_path = p_dir / "pair_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"No pair_manifest.json found in {p_dir}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    start_date = manifest.get("start_date")

    deleted_merged_id = None
    uploaded = manifest.get("uploaded") or {}
    merged_id = uploaded.get("activityId")
    if delete_merged and merged_id is not None:
        _call_with_backoff(api.delete_activity, str(merged_id))
        deleted_merged_id = merged_id
        if delete_settle_seconds > 0:
            time.sleep(delete_settle_seconds)

    restored: dict[str, int | str] = {}
    for key in ("garmin", "zwift"):
        info = manifest.get(key) or {}
        fit_name = info.get("fit_file")
        if not fit_name:
            continue
        fit_path = p_dir / fit_name
        if not fit_path.is_file():
            raise FileNotFoundError(f"Missing backup FIT file for {key}: {fit_path}")
        title = info.get("activityName") or ""
        new_id = _call_with_backoff(
            upload_and_rename_activity,
            api,
            fit_path,
            title,
            activity_date=start_date,
        )
        restored[key] = new_id

    manifest["status"] = "restored"
    manifest["restored_at"] = _utc_now_iso()
    manifest["deleted_merged_id"] = deleted_merged_id
    manifest["restored_ids"] = restored
    _write_json(manifest_path, manifest)

    return {
        "pair_dir": str(p_dir),
        "deleted_merged_id": deleted_merged_id,
        "restored_ids": restored,
    }
