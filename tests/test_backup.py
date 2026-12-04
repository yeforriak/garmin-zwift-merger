import io
import json
import tempfile
import unittest
import zipfile
from enum import Enum, auto
from pathlib import Path

from backup import (
    backup_all_activities,
    execute_pair_replacement,
    has_full_backup,
    prepare_pair_backup_and_merge,
    restore_pair_from_backup,
)
from tests.test_fit_merger import _build_synthetic_garmin_fit, _build_synthetic_zwift_fit


def _zip_bytes(filename: str, payload: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(filename, payload)
    return buf.getvalue()


class FakeHTTP404(Exception):
    def __init__(self, msg="404 Not Found"):
        super().__init__(msg)


class FakeGarminAPI:
    class ActivityDownloadFormat(Enum):
        ORIGINAL = auto()

    def __init__(self, activities: list[dict], downloads: dict[str, bytes | Exception]):
        self.activities = list(activities)
        self.downloads = dict(downloads)
        self.deleted_ids: list[str] = []
        self.uploaded_paths: list[str] = []
        self.renamed: list[tuple[str, str]] = []
        self.fail_next_upload = False
        self._next_id = 9000

    def get_activities(self, start: int, limit: int):
        return self.activities[start : start + limit]

    def get_activities_by_date(self, start_date: str, end_date: str):
        return [
            a
            for a in self.activities
            if (a.get("startTimeLocal") or "").startswith(start_date)
        ]

    def get_activity(self, activity_id: str):
        for act in self.activities:
            if str(act["activityId"]) == str(activity_id):
                return act
        return {"activityId": int(activity_id), "activityName": "Uploaded Activity"}

    def download_activity(self, activity_id: str, dl_fmt=None):
        val = self.downloads[str(activity_id)]
        if isinstance(val, Exception):
            raise val
        return val

    def delete_activity(self, activity_id: str):
        self.deleted_ids.append(str(activity_id))
        self.activities = [a for a in self.activities if str(a["activityId"]) != str(activity_id)]

    def upload_activity(self, activity_path: str):
        self.uploaded_paths.append(activity_path)
        if self.fail_next_upload:
            self.fail_next_upload = False
            raise RuntimeError("Simulated Garmin upload error")
        self._next_id += 1
        new_id = self._next_id
        raw = Path(activity_path).read_bytes()
        self.downloads[str(new_id)] = _zip_bytes(f"{new_id}_ACTIVITY.fit", raw)
        self.activities.insert(
            0,
            {
                "activityId": new_id,
                "activityName": "Default Virtual Ride",
                "startTimeLocal": "2026-11-15 10:00:00",
            },
        )
        return {"detailedImportResult": {"successes": [{"internalId": new_id}], "failures": []}}

    def set_activity_name(self, activity_id: str, title: str):
        self.renamed.append((str(activity_id), title))
        for act in self.activities:
            if str(act["activityId"]) == str(activity_id):
                act["activityName"] = title


class TestBackupAndBulkReplace(unittest.TestCase):
    def _make_pair_fixture(self, tmp_dir: Path):
        g_fit = tmp_dir / "src_garmin.fit"
        z_fit = tmp_dir / "src_zwift.fit"
        _build_synthetic_garmin_fit(g_fit)
        _build_synthetic_zwift_fit(z_fit, start_offset_ms=2000)

        g_act = {
            "activityId": 101,
            "activityName": "Indoor Cycling",
            "startTimeLocal": "2026-11-15 10:00:00",
        }
        z_act = {
            "activityId": 102,
            "activityName": "Zwift - Sand And Sequoias in Watopia",
            "startTimeLocal": "2026-11-15 10:00:02",
        }
        manual_act = {
            "activityId": 103,
            "activityName": "Manual Strength",
            "startTimeLocal": "2026-11-14 09:00:00",
        }

        api = FakeGarminAPI(
            activities=[g_act, z_act, manual_act],
            downloads={
                "101": _zip_bytes("101_ACTIVITY.fit", g_fit.read_bytes()),
                "102": _zip_bytes("102_ACTIVITY.fit", z_fit.read_bytes()),
                "103": FakeHTTP404("404 Not Found"),
            },
        )
        return api, g_act, z_act

    def test_full_backup_resumable_and_handles_manual_activities(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api, _, _ = self._make_pair_fixture(tmp_dir)
            bk_dir = tmp_dir / "full_backup"

            self.assertFalse(has_full_backup(bk_dir)[0])

            # First run backs up 2 FITs + 1 metadata-only manual activity
            report1 = backup_all_activities(api, backup_dir=bk_dir, batch_size=2, delay_seconds=0.0)
            self.assertEqual(report1.total_activities, 3)
            self.assertEqual(report1.backed_up, 2)
            self.assertEqual(report1.metadata_only, 1)
            self.assertEqual(report1.failed, 0)
            self.assertTrue((bk_dir / "activities" / "101_original.zip").is_file())
            self.assertTrue((bk_dir / "activities" / "102_original.zip").is_file())
            self.assertTrue((bk_dir / "activities" / "103_metadata.json").is_file())
            self.assertTrue(has_full_backup(bk_dir)[0])

            # Second run resumes and skips all 3 already backed-up entries
            report2 = backup_all_activities(api, backup_dir=bk_dir, batch_size=2, delay_seconds=0.0)
            self.assertEqual(report2.skipped_existing, 3)
            self.assertEqual(report2.backed_up, 0)

    def test_safe_replace_creates_pre_and_post_security_backups_and_restores(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api, g_act, z_act = self._make_pair_fixture(tmp_dir)
            pairs_root = tmp_dir / "merged_pairs"

            prepared = prepare_pair_backup_and_merge(
                api, g_act, z_act, start_date="2026-11-15", pairs_root=pairs_root, delay_seconds=0.0
            )
            self.assertEqual(api.deleted_ids, [])  # Phase 1 never deletes anything!
            self.assertTrue(prepared.garmin_fit_path.is_file())
            self.assertTrue(prepared.zwift_fit_path.is_file())
            self.assertTrue(prepared.merged_fit_path.is_file())

            result = execute_pair_replacement(
                api, prepared, delete_settle_seconds=0.0, poll_interval_seconds=0.0
            )
            self.assertEqual(result.status, "completed")
            self.assertEqual(api.deleted_ids, ["101", "102"])
            self.assertEqual(
                api.renamed[-1],
                (str(result.merged_activity_id), "Zwift - Sand And Sequoias in Watopia"),
            )

            # Verify post-upload security snapshot was written
            manifest = json.loads(prepared.manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "completed")
            uploaded = manifest["uploaded"]
            self.assertTrue((prepared.pair_dir / uploaded["metadata_file"]).is_file())
            self.assertTrue((prepared.pair_dir / uploaded["fit_file"]).is_file())
            self.assertTrue((prepared.pair_dir / uploaded["zip_file"]).is_file())

            # Test one-command restore from backup folder
            restore_res = restore_pair_from_backup(
                api, prepared.pair_dir, delete_settle_seconds=0.0
            )
            self.assertEqual(restore_res["deleted_merged_id"], result.merged_activity_id)
            self.assertIn("garmin", restore_res["restored_ids"])
            self.assertIn("zwift", restore_res["restored_ids"])
            self.assertIn(
                (str(restore_res["restored_ids"]["garmin"]), "Indoor Cycling"),
                api.renamed,
            )
            self.assertIn(
                (str(restore_res["restored_ids"]["zwift"]), "Zwift - Sand And Sequoias in Watopia"),
                api.renamed,
            )

    def test_automatic_rollback_when_upload_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api, g_act, z_act = self._make_pair_fixture(tmp_dir)
            pairs_root = tmp_dir / "merged_pairs"

            prepared = prepare_pair_backup_and_merge(
                api, g_act, z_act, start_date="2026-11-15", pairs_root=pairs_root, delay_seconds=0.0
            )
            api.fail_next_upload = True

            result = execute_pair_replacement(
                api, prepared, delete_settle_seconds=0.0, upload_retries=0, poll_interval_seconds=0.0
            )
            self.assertEqual(result.status, "rolled_back")
            self.assertIsNotNone(result.restored_ids)
            self.assertIn("garmin", result.restored_ids)
            self.assertIn("zwift", result.restored_ids)

    def test_integrity_check_aborts_before_deleting(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            api, g_act, z_act = self._make_pair_fixture(tmp_dir)
            pairs_root = tmp_dir / "merged_pairs"

            prepared = prepare_pair_backup_and_merge(
                api, g_act, z_act, start_date="2026-11-15", pairs_root=pairs_root, delay_seconds=0.0
            )
            # Tamper with the backup file before Phase 2
            prepared.garmin_fit_path.write_bytes(b"corrupted")

            result = execute_pair_replacement(api, prepared, delete_settle_seconds=0.0)
            self.assertEqual(result.status, "failed")
            self.assertEqual(api.deleted_ids, [])  # Nothing was deleted!


if __name__ == "__main__":
    unittest.main()
