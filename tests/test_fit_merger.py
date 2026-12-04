import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from fit_tool import FitFile, FitFileBuilder
from fit_tool.base_type import BaseType
from fit_tool.definition_message import DefinitionMessage
from fit_tool.field_definition import FieldDefinition
from fit_tool.generic_message import GenericMessage
from fit_tool.profile.messages.activity_message import ActivityMessage
from fit_tool.profile.messages.device_info_message import DeviceInfoMessage
from fit_tool.profile.messages.event_message import EventMessage
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.lap_message import LapMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.messages.session_message import SessionMessage
from fit_tool.profile.messages.sport_message import SportMessage
from fit_tool.profile.profile_type import (
    Event,
    EventType,
    FileType,
    Manufacturer,
    Sport,
    SubSport,
)

from fit_merger import extract_fit_bytes, merge_fit_files, upload_and_rename_activity
from main import is_zwift_activity, merge_activity_data


BASE_TS_MS = 1_732_100_000_000  # 2024-11-20T10:53:20Z in epoch ms
BASE_LOCAL_TS_S = 1_101_034_400  # arbitrary FIT local_date_time in seconds


def _build_synthetic_garmin_fit(path: Path) -> None:
    """Create a realistic Garmin Indoor Cycling .fit file (no GPS/elevation, has HR/power/unknown msg)."""
    builder = FitFileBuilder(auto_define=True)

    file_id = FileIdMessage()
    file_id.type = FileType.ACTIVITY
    file_id.manufacturer = Manufacturer.GARMIN.value
    file_id.product = 3943  # e.g. Forerunner / Edge
    file_id.serial_number = 1234567890
    file_id.time_created = BASE_TS_MS
    builder.add(file_id)

    dev = DeviceInfoMessage()
    dev.timestamp = BASE_TS_MS
    dev.manufacturer = Manufacturer.GARMIN.value
    dev.product = 3943
    dev.serial_number = 1234567890
    builder.add(dev)

    start_event = EventMessage()
    start_event.timestamp = BASE_TS_MS
    start_event.event = Event.TIMER
    start_event.event_type = EventType.START
    builder.add(start_event)

    # Proprietary/undocumented Garmin message (e.g., global_id 140) to verify byte preservation
    unknown_def = DefinitionMessage(
        local_id=12,
        global_id=140,
        field_definitions=[FieldDefinition(field_id=0, size=4, base_type=BaseType.UINT32)],
    )
    unknown_msg = GenericMessage.from_definition(unknown_def)
    unknown_msg.fields[0].set_encoded_value(0, 0xDEADBEEF)
    builder.add(unknown_msg)

    # 10 one-second records: HR, power, cadence only (no GPS, no altitude, bogus trainer distance)
    for i in range(10):
        rec = RecordMessage()
        rec.timestamp = BASE_TS_MS + i * 1000
        rec.heart_rate = 140 + i
        rec.power = 210 + i * 5
        rec.cadence = 88 + (i % 4)
        rec.distance = float(i * 2)  # wrong indoor wheel distance
        rec.speed = 2.0
        builder.add(rec)

    end_ts = BASE_TS_MS + 9 * 1000

    sport_msg = SportMessage()
    sport_msg.sport = Sport.CYCLING
    sport_msg.sub_sport = SubSport.INDOOR_CYCLING
    builder.add(sport_msg)

    lap = LapMessage()
    lap.message_index = 0
    lap.timestamp = end_ts
    lap.start_time = BASE_TS_MS
    lap.total_elapsed_time = 9.0
    lap.total_timer_time = 9.0
    lap.total_distance = 18.0
    lap.avg_heart_rate = 145
    lap.max_heart_rate = 149
    lap.avg_power = 232
    lap.max_power = 255
    builder.add(lap)

    session = SessionMessage()
    session.message_index = 0
    session.first_lap_index = 0
    session.num_laps = 1
    session.timestamp = end_ts
    session.start_time = BASE_TS_MS
    session.sport = Sport.CYCLING
    session.sub_sport = SubSport.INDOOR_CYCLING
    session.total_elapsed_time = 9.0
    session.total_timer_time = 9.0
    session.total_distance = 18.0
    session.total_calories = 420
    session.avg_heart_rate = 145
    session.max_heart_rate = 149
    session.avg_power = 232
    session.max_power = 255
    session.total_training_effect = 3.4
    builder.add(session)

    activity = ActivityMessage()
    activity.timestamp = end_ts
    activity.local_timestamp = BASE_LOCAL_TS_S
    activity.total_timer_time = 9.0
    activity.num_sessions = 1
    builder.add(activity)

    builder.build().to_file(str(path))


def _build_synthetic_zwift_fit(path: Path, start_offset_ms: int = 2000) -> None:
    """Create a realistic Zwift Virtual Ride .fit file with GPS, elevation, distance, speed, grade."""
    builder = FitFileBuilder(auto_define=True)

    file_id = FileIdMessage()
    file_id.type = FileType.ACTIVITY
    file_id.manufacturer = Manufacturer.ZWIFT.value
    file_id.time_created = BASE_TS_MS + start_offset_ms
    builder.add(file_id)

    for i in range(10):
        rec = RecordMessage()
        rec.timestamp = BASE_TS_MS + start_offset_ms + i * 1000
        rec.position_lat = -11.6350 + i * 0.0001
        rec.position_long = 166.9480 + i * 0.0002
        rec.enhanced_altitude = 10.0 + i * 1.5
        rec.altitude = 10.0 + i * 1.5
        rec.distance = float((i + 1) * 10)  # 10m .. 100m
        rec.enhanced_speed = 10.0
        rec.speed = 10.0
        rec.grade = 3.5
        rec.heart_rate = 100  # intentionally different — Garmin HR should win!
        rec.power = 150       # intentionally different — Garmin power should win!
        builder.add(rec)

    end_ts = BASE_TS_MS + start_offset_ms + 9 * 1000
    session = SessionMessage()
    session.timestamp = end_ts
    session.start_time = BASE_TS_MS + start_offset_ms
    session.sport = Sport.CYCLING
    session.sub_sport = SubSport.VIRTUAL_ACTIVITY
    session.total_elapsed_time = 9.0
    session.total_timer_time = 9.0
    session.total_distance = 100.0
    session.total_ascent = 14
    session.total_descent = 0
    session.enhanced_avg_speed = 10.0
    session.enhanced_max_speed = 11.2
    session.enhanced_min_altitude = 10.0
    session.enhanced_max_altitude = 23.5
    session.start_position_lat = -11.6350
    session.start_position_long = 166.9480
    session.end_position_lat = -11.6341
    session.end_position_long = 166.9498
    session.nec_lat = -11.6341
    session.nec_long = 166.9498
    session.swc_lat = -11.6350
    session.swc_long = 166.9480
    builder.add(session)

    builder.build().to_file(str(path))


class TestFitMerger(unittest.TestCase):
    def test_extract_fit_bytes_from_zip_and_raw(self):
        with tempfile.TemporaryDirectory() as tmp:
            fit_path = Path(tmp) / "garmin.fit"
            _build_synthetic_garmin_fit(fit_path)
            raw_fit = fit_path.read_bytes()

            # Raw FIT passthrough
            self.assertEqual(extract_fit_bytes(raw_fit), raw_fit)

            # Zipped FIT archive (like Garmin Connect ORIGINAL download)
            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w") as zf:
                zf.writestr("123456_ACTIVITY.fit", raw_fit)
            self.assertEqual(extract_fit_bytes(zip_buf.getvalue()), raw_fit)

    def test_merge_preserves_garmin_and_overlays_zwift(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            garmin_path = tmp_dir / "garmin.fit"
            zwift_path = tmp_dir / "zwift.fit"
            merged_path = tmp_dir / "merged.fit"

            _build_synthetic_garmin_fit(garmin_path)
            _build_synthetic_zwift_fit(zwift_path, start_offset_ms=2000)

            report = merge_fit_files(garmin_path, zwift_path, merged_path)

            self.assertEqual(report.alignment_mode, "wall_clock")
            self.assertEqual(report.garmin_record_count, 10)
            self.assertEqual(report.zwift_record_count, 10)
            self.assertEqual(report.matched_record_count, 10)
            self.assertEqual(report.gps_points_added, 10)
            self.assertAlmostEqual(report.total_distance_m, 100.0, places=1)
            self.assertEqual(report.total_ascent_m, 14)
            self.assertTrue(report.sub_sport_updated)

            # Re-read merged file and validate FIT wire conformance
            reloaded = FitFile.from_file(str(merged_path))
            validation = reloaded.validate()
            self.assertEqual(
                [f for f in validation.findings if f.severity.name == "ERROR"],
                [],
                f"Unexpected FIT validation errors: {validation.findings}",
            )

            file_ids = [r.message for r in reloaded.records if isinstance(r.message, FileIdMessage)]
            generics = [r.message for r in reloaded.records if isinstance(r.message, GenericMessage)]
            records = [r.message for r in reloaded.records if isinstance(r.message, RecordMessage)]
            laps = [r.message for r in reloaded.records if isinstance(r.message, LapMessage)]
            sessions = [r.message for r in reloaded.records if isinstance(r.message, SessionMessage)]
            sports = [r.message for r in reloaded.records if isinstance(r.message, SportMessage)]

            # Garmin manufacturer + proprietary message preserved
            self.assertEqual(file_ids[0].manufacturer, Manufacturer.GARMIN.value)
            self.assertEqual(len(generics), 1)
            self.assertEqual(generics[0].global_id, 140)
            self.assertEqual(generics[0].fields[0].get_value(0), 0xDEADBEEF)

            # Garmin HR/power preserved on records AND Zwift GPS/elevation/distance injected
            self.assertEqual(len(records), 10)
            self.assertEqual(records[2].heart_rate, 142)  # Garmin HR, not Zwift 100
            self.assertEqual(records[2].power, 220)       # Garmin power, not Zwift 150
            self.assertAlmostEqual(records[2].position_lat, -11.6350, places=4)
            self.assertAlmostEqual(records[2].position_long, 166.9480, places=4)
            self.assertAlmostEqual(records[2].enhanced_altitude, 10.0, places=1)
            self.assertAlmostEqual(records[2].distance, 10.0, places=1)
            self.assertAlmostEqual(records[2].grade, 3.5, places=1)

            # Session keeps Garmin sensor/training stats + adopts Zwift route & VIRTUAL_ACTIVITY
            sess = sessions[0]
            self.assertEqual(sess.avg_heart_rate, 145)
            self.assertEqual(sess.avg_power, 232)
            self.assertEqual(sess.total_calories, 420)
            self.assertAlmostEqual(sess.total_training_effect, 3.4, places=1)
            self.assertAlmostEqual(sess.total_distance, 100.0, places=1)
            self.assertEqual(sess.total_ascent, 14)
            self.assertEqual(sess.sub_sport, SubSport.VIRTUAL_ACTIVITY.value)
            self.assertAlmostEqual(sess.start_position_lat, -11.6350, places=4)

            # Lap & SportMessage updated too
            self.assertAlmostEqual(laps[0].total_distance, 100.0, places=1)
            self.assertEqual(laps[0].total_ascent, 14)
            self.assertEqual(sports[0].sub_sport, SubSport.VIRTUAL_ACTIVITY.value)

    def test_timestamp_shift_for_side_by_side_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            garmin_path = tmp_dir / "garmin.fit"
            zwift_path = tmp_dir / "zwift.fit"
            merged_path = tmp_dir / "merged_shifted.fit"

            _build_synthetic_garmin_fit(garmin_path)
            _build_synthetic_zwift_fit(zwift_path, start_offset_ms=0)

            report = merge_fit_files(
                garmin_path,
                zwift_path,
                merged_path,
                timestamp_shift_seconds=60,
            )
            self.assertEqual(report.timestamp_shift_seconds, 60)

            reloaded = FitFile.from_file(str(merged_path))
            file_id = next(r.message for r in reloaded.records if isinstance(r.message, FileIdMessage))
            first_rec = next(r.message for r in reloaded.records if isinstance(r.message, RecordMessage))
            session = next(r.message for r in reloaded.records if isinstance(r.message, SessionMessage))
            activity = next(r.message for r in reloaded.records if isinstance(r.message, ActivityMessage))

            self.assertEqual(file_id.time_created, BASE_TS_MS + 60_000)
            self.assertEqual(first_rec.timestamp, BASE_TS_MS + 60_000)
            self.assertEqual(session.start_time, BASE_TS_MS + 60_000)
            self.assertEqual(activity.local_timestamp, BASE_LOCAL_TS_S + 60)

    def test_relative_offset_fallback_when_clocks_diverge(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            garmin_path = tmp_dir / "garmin.fit"
            zwift_path = tmp_dir / "zwift.fit"
            merged_path = tmp_dir / "merged_offset.fit"

            _build_synthetic_garmin_fit(garmin_path)
            # Zwift clock off by 1 hour
            _build_synthetic_zwift_fit(zwift_path, start_offset_ms=3_600_000)

            report = merge_fit_files(garmin_path, zwift_path, merged_path)
            self.assertEqual(report.alignment_mode, "relative_offset")
            self.assertEqual(report.matched_record_count, 10)
            self.assertEqual(report.gps_points_added, 10)

    def test_zwift_zero_header_crc_and_non_utf8_string_padding(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            garmin_path = tmp_dir / "garmin.fit"
            zwift_path = tmp_dir / "zwift_quirky.fit"
            merged_path = tmp_dir / "merged.fit"

            _build_synthetic_garmin_fit(garmin_path)

            # Build a Zwift FIT with a string field, then corrupt trailing bytes after \x00
            # and set a 14-byte header with 0x0000 CRC (just like real Zwift FIT files).
            builder = FitFileBuilder(auto_define=True)
            file_id = FileIdMessage()
            file_id.type = FileType.ACTIVITY
            file_id.manufacturer = Manufacturer.ZWIFT.value
            file_id.time_created = BASE_TS_MS
            file_id.product_name = "Zwift\x00ABCD"  # 10 bytes + null
            builder.add(file_id)

            rec = RecordMessage()
            rec.timestamp = BASE_TS_MS
            rec.position_lat = -11.6350
            rec.position_long = 166.9480
            rec.distance = 10.0
            rec.enhanced_altitude = 12.0
            builder.add(rec)

            raw = bytearray(builder.build().to_bytes())
            # Replace "ABCD" after the null terminator with non-UTF-8 byte 0xa0
            marker_idx = raw.index(b"Zwift\x00ABCD")
            raw[marker_idx + 6] = 0xA0

            # Convert 12-byte header into 14-byte header with 0x0000 CRC
            assert raw[0] == 12
            patched = bytearray()
            patched.append(14)
            patched.extend(raw[1:12])
            patched.extend(b"\x00\x00")
            patched.extend(raw[12:])
            zwift_path.write_bytes(bytes(patched))

            report = merge_fit_files(garmin_path, zwift_path, merged_path)
            self.assertGreaterEqual(report.gps_points_added, 1)

    def test_merge_activity_data_keeps_zwift_title(self):
        garmin_act = {
            "activityId": 1,
            "activityName": "Indoor Cycling",
            "averageHR": 145,
            "avgPower": 220,
        }
        zwift_act = {
            "activityId": 2,
            "activityName": "Zwift - Sand And Sequoias in Watopia",
            "distance": 25440.0,
            "elevationGain": 184.0,
        }
        merged = merge_activity_data([garmin_act, zwift_act])
        self.assertEqual(merged["activityName"], "Zwift - Sand And Sequoias in Watopia")

    def test_is_zwift_activity_avoids_outdoor_city_false_positives(self):
        # Outdoor London cycling should NOT be misclassified as Zwift
        outdoor_london = {
            "activityName": "London Morning Ride",
            "description": None,
            "deviceName": "Edge 540",
            "activityType": {"typeKey": "road_biking"},
        }
        self.assertFalse(is_zwift_activity(outdoor_london))

        # Virtual ride in London SHOULD be detected as Zwift
        virtual_london = {
            "activityName": "Greater London Flat",
            "description": None,
            "deviceName": None,
            "activityType": {"typeKey": "virtual_ride"},
        }
        self.assertTrue(is_zwift_activity(virtual_london))

        # Explicit Zwift / Watopia ride is always detected
        watopia = {
            "activityName": "Zwift - Sand And Sequoias in Watopia",
            "description": None,
            "deviceName": None,
            "activityType": {"typeKey": "virtual_ride"},
        }
        self.assertTrue(is_zwift_activity(watopia))

    def test_upload_and_rename_sync_and_async(self):
        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload

            def json(self):
                return self._payload

        class FakeGarminSync:
            def __init__(self):
                self.renamed = None

            def get_activities(self, start, limit):
                return [{"activityId": 100}]

            def upload_activity(self, path):
                return FakeResponse(
                    {"detailedImportResult": {"successes": [{"internalId": 999}], "failures": []}}
                )

            def set_activity_name(self, activity_id, title):
                self.renamed = (activity_id, title)

        sync_api = FakeGarminSync()
        new_id = upload_and_rename_activity(
            sync_api, "dummy.fit", "Zwift - Sand And Sequoias in Watopia"
        )
        self.assertEqual(new_id, 999)
        self.assertEqual(sync_api.renamed, ("999", "Zwift - Sand And Sequoias in Watopia"))

        class FakeGarminAsync:
            def __init__(self):
                self.calls = 0
                self.renamed = None

            def get_activities(self, start, limit):
                self.calls += 1
                if self.calls == 1:
                    return [{"activityId": 100}]
                return [{"activityId": 1000}, {"activityId": 100}]

            def upload_activity(self, path):
                return FakeResponse({"detailedImportResult": {"successes": [], "failures": []}})

            def set_activity_name(self, activity_id, title):
                self.renamed = (activity_id, title)

        async_api = FakeGarminAsync()
        new_id = upload_and_rename_activity(
            async_api,
            "dummy.fit",
            "Zwift - Sand And Sequoias in Watopia",
            poll_attempts=2,
            poll_interval_seconds=0.0,
        )
        self.assertEqual(new_id, 1000)
        self.assertEqual(async_api.renamed, ("1000", "Zwift - Sand And Sequoias in Watopia"))


if __name__ == "__main__":
    unittest.main()
