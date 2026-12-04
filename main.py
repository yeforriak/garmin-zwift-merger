#!/usr/bin/env python3
"""
🏃‍♂️ Garmin Zwift Merger
========================

This tool helps merge duplicate activities from multiple sources:
- Authentication with email/password
- Token storage and automatic reuse
- MFA (Multi-Factor Authentication) support
- Time-based activity grouping
- Activity data merging from multiple sources

Install & Run:
uv sync
uv run main.py

Environment Variables (optional):
export EMAIL=<your garmin email address>
export PASSWORD=<your garmin password>
export GARMINTOKENS=<path to token storage>

Acknowledgments:
Authentication and API error-handling helpers (`init_api`, `safe_api_call`) are
adapted from python-garminconnect (Copyright (c) 2020-2026 cyberjunky, MIT License).
"""

import json
import logging
import os
import sys
import time
from datetime import datetime
from getpass import getpass
from pathlib import Path
from typing import List, Dict, Any

import requests
from garth.exc import GarthException, GarthHTTPError

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

from backup import (
    DEFAULT_FULL_BACKUP_DIR,
    DEFAULT_PAIRS_BACKUP_DIR,
    PreparedPair,
    backup_all_activities,
    execute_pair_replacement,
    fetch_all_activities,
    has_full_backup,
    prepare_pair_backup_and_merge,
    restore_pair_from_backup,
)
from fit_merger import download_activity_fit, merge_fit_files, upload_and_rename_activity

# Suppress garminconnect library logging to avoid tracebacks in normal operation
logging.getLogger("garminconnect").setLevel(logging.CRITICAL)


def safe_api_call(api_method, *args, **kwargs):
    """
    Safe API call wrapper with comprehensive error handling.

    This demonstrates the error handling patterns used throughout the library.
    Returns (success: bool, result: Any, error_message: str)
    """
    try:
        result = api_method(*args, **kwargs)
        return True, result, None

    except GarthHTTPError as e:
        # Handle specific HTTP errors gracefully
        error_str = str(e)
        status_code = getattr(getattr(e, "response", None), "status_code", None)

        if status_code == 400 or "400" in error_str:
            return (
                False,
                None,
                "Endpoint not available (400 Bad Request) - Feature may not be enabled for your account",
            )
        elif status_code == 401 or "401" in error_str:
            return (
                False,
                None,
                "Authentication required (401 Unauthorized) - Please re-authenticate",
            )
        elif status_code == 403 or "403" in error_str:
            return (
                False,
                None,
                "Access denied (403 Forbidden) - Account may not have permission",
            )
        elif status_code == 404 or "404" in error_str:
            return (
                False,
                None,
                "Endpoint not found (404) - Feature may have been moved or removed",
            )
        elif status_code == 409 or "409" in error_str:
            return (
                False,
                None,
                "Duplicate activity conflict (409) - An activity with this exact start time already exists in Garmin Connect",
            )
        elif status_code == 429 or "429" in error_str:
            return (
                False,
                None,
                "Rate limit exceeded (429) - Please wait before making more requests",
            )
        elif status_code == 500 or "500" in error_str:
            return (
                False,
                None,
                "Server error (500) - Garmin's servers are experiencing issues",
            )
        elif status_code == 503 or "503" in error_str:
            return (
                False,
                None,
                "Service unavailable (503) - Garmin's servers are temporarily unavailable",
            )
        else:
            return False, None, f"HTTP error: {e}"

    except FileNotFoundError:
        return (
            False,
            None,
            "No valid tokens found. Please login with your email/password to create new tokens.",
        )

    except GarminConnectAuthenticationError as e:
        return False, None, f"Authentication issue: {e}"

    except GarminConnectConnectionError as e:
        return False, None, f"Connection issue: {e}"

    except GarminConnectTooManyRequestsError as e:
        return False, None, f"Rate limit exceeded: {e}"

    except Exception as e:
        return False, None, f"Unexpected error: {e}"


def get_credentials():
    """Get email and password from environment or user input."""
    email = os.getenv("EMAIL")
    password = os.getenv("PASSWORD")

    if not email:
        email = input("Login email: ")
    if not password:
        password = getpass("Enter password: ")

    return email, password


def init_api() -> Garmin | None:
    """Initialize Garmin API with authentication and token management."""

    # Configure token storage
    tokenstore = os.getenv("GARMINTOKENS", "~/.garminconnect")
    tokenstore_path = Path(tokenstore).expanduser()

    print(f"🔐 Token storage: {tokenstore_path}")

    # Check if token files exist
    if tokenstore_path.exists():
        print("📄 Found existing token directory")
        token_files = list(tokenstore_path.glob("*.json"))
        if token_files:
            print(
                f"🔑 Found {len(token_files)} token file(s): {[f.name for f in token_files]}"
            )
        else:
            print("⚠️ Token directory exists but no token files found")
    else:
        print("📭 No existing token directory found")

    # First try to login with stored tokens
    try:
        print("🔄 Attempting to use saved authentication tokens...")
        garmin = Garmin()
        garmin.login(str(tokenstore_path))
        print("✅ Successfully logged in using saved tokens!")
        return garmin

    except (
        FileNotFoundError,
        GarthHTTPError,
        GarminConnectAuthenticationError,
        GarminConnectConnectionError,
    ):
        print("🔑 No valid tokens found. Requesting fresh login credentials.")

    # Loop for credential entry with retry on auth failure
    while True:
        try:
            # Get credentials
            email, password = get_credentials()

            print("🔐 Logging in with credentials...")
            garmin = Garmin(
                email=email, password=password, is_cn=False, return_on_mfa=True
            )
            result1, result2 = garmin.login()

            if result1 == "needs_mfa":
                print("🔐 Multi-factor authentication required")

                mfa_code = input("Please enter your MFA code: ")
                print("🔄 Submitting MFA code...")

                try:
                    garmin.resume_login(result2, mfa_code)
                    print("✅ MFA authentication successful!")

                except GarthHTTPError as garth_error:
                    # Handle specific HTTP errors from MFA
                    error_str = str(garth_error)
                    if "429" in error_str and "Too Many Requests" in error_str:
                        print("❌ Too many MFA attempts")
                        print("💡 Please wait 30 minutes before trying again")
                        sys.exit(1)
                    elif "401" in error_str or "403" in error_str:
                        print("❌ Invalid MFA code")
                        print("💡 Please verify your MFA code and try again")
                        continue
                    else:
                        # Other HTTP errors - don't retry
                        print(f"❌ MFA authentication failed: {garth_error}")
                        sys.exit(1)

                except GarthException as garth_error:
                    print(f"❌ MFA authentication failed: {garth_error}")
                    print("💡 Please verify your MFA code and try again")
                    continue

            # Save tokens for future use with restrictive permissions
            garmin.garth.dump(str(tokenstore_path))
            try:
                os.chmod(tokenstore_path, 0o700)
                for token_file in tokenstore_path.glob("*.json"):
                    os.chmod(token_file, 0o600)
            except OSError:
                pass
            print(f"💾 Authentication tokens saved to: {tokenstore_path}")
            print("✅ Login successful!")
            return garmin

        except GarminConnectAuthenticationError:
            print("❌ Authentication failed:")
            print("💡 Please check your username and password and try again")
            # Continue the loop to retry
            continue

        except (
            FileNotFoundError,
            GarthHTTPError,
            GarminConnectConnectionError,
            requests.exceptions.HTTPError,
        ) as err:
            print(f"❌ Connection error: {err}")
            print("💡 Please check your internet connection and try again")
            return None

        except KeyboardInterrupt:
            print("\n👋 Cancelled by user")
            return None

def parse_activity_time(activity: Dict[str, Any]) -> datetime:
    """Extract and parse the start time from an activity."""
    # Garmin uses 'startTimeLocal' or 'beginTimestamp' depending on the endpoint
    time_str = activity.get('startTimeLocal') or activity.get('beginTimestamp')

    if not time_str:
        raise ValueError(f"Could not find time field in activity: {activity.get('activityId')}")

    # Handle different datetime formats
    try:
        # ISO format with timezone
        return datetime.fromisoformat(time_str.replace('Z', '+00:00'))
    except:
        try:
            # Timestamp in milliseconds
            return datetime.fromtimestamp(int(time_str) / 1000)
        except:
            # Try standard datetime formats
            for fmt in ['%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S']:
                try:
                    return datetime.strptime(time_str, fmt)
                except:
                    continue

    raise ValueError(f"Could not parse time: {time_str}")


def group_activities_by_time(activities: List[Dict[str, Any]],
                              time_window_minutes: int = 5,
                              duration_tolerance_minutes: int = 2) -> List[List[Dict[str, Any]]]:
    """
    Group activities based on similar start time AND similar duration.

    This is ideal for finding Zwift + Garmin pairs of the same ride, which will:
    - Start within seconds of each other
    - Have nearly identical durations

    Args:
        activities: List of activity dictionaries from Garmin
        time_window_minutes: Maximum start time difference (default: 5 minutes)
        duration_tolerance_minutes: Maximum duration difference (default: 2 minutes)

    Returns:
        List of activity groups (each group is a list of activities)
    """
    if not activities:
        return []

    # Sort activities by start time
    sorted_activities = sorted(activities, key=parse_activity_time)

    groups = []
    used_indices = set()

    for i, activity1 in enumerate(sorted_activities):
        if i in used_indices:
            continue

        current_group = [activity1]
        activity1_time = parse_activity_time(activity1)
        activity1_duration = activity1.get('duration', 0) / 60  # Convert to minutes

        # Look for similar activities
        for j, activity2 in enumerate(sorted_activities[i+1:], start=i+1):
            if j in used_indices:
                continue

            activity2_time = parse_activity_time(activity2)
            activity2_duration = activity2.get('duration', 0) / 60  # Convert to minutes

            # Check start time difference
            time_diff_minutes = abs((activity2_time - activity1_time).total_seconds() / 60)

            # Check duration difference
            duration_diff_minutes = abs(activity2_duration - activity1_duration)

            # Group if both start time and duration are similar
            if (time_diff_minutes <= time_window_minutes and
                duration_diff_minutes <= duration_tolerance_minutes):
                current_group.append(activity2)
                used_indices.add(j)

        # Add group if it has duplicates
        if len(current_group) > 1:
            groups.append(current_group)
            used_indices.add(i)

    return groups


def is_zwift_activity(activity: Dict[str, Any]) -> bool:
    """Detect if an activity is from Zwift (avoiding false positives on outdoor city rides)."""
    activity_name = (activity.get('activityName') or '').lower()
    description = (activity.get('description') or '').lower()
    device_name = (activity.get('deviceName') or '').lower()
    type_key = ((activity.get('activityType') or {}).get('typeKey') or '').lower()

    # Unambiguous Zwift identifiers (brand & fictional Zwift worlds)
    zwift_specific = ('zwift', 'watopia', 'makuri', 'neokyo', 'uruzi')
    if (
        'zwift' in device_name
        or any(ind in activity_name for ind in zwift_specific)
        or any(ind in description for ind in zwift_specific)
    ):
        return True

    # Real-world Zwift maps only count as Zwift when the activity is a virtual/indoor ride
    if type_key in ('virtual_ride', 'indoor_cycling'):
        virtual_world_cities = ('richmond', 'london', 'new york', 'innsbruck', 'yorkshire', 'france', 'paris', 'scotland')
        if any(city in activity_name for city in virtual_world_cities) or any(
            city in description for city in virtual_world_cities
        ):
            return True

    return False


def get_activity_source(activity: Dict[str, Any]) -> str:
    """Identify the source of an activity."""
    if is_zwift_activity(activity):
        return "🎮 Zwift"

    device_name = activity.get('deviceName', '')
    if device_name:
        return f"⌚ {device_name}"

    return "📱 Unknown"


def display_activity_info(activity: Dict[str, Any]) -> str:
    """Format activity information for display."""
    activity_id = activity.get('activityId', 'N/A')
    activity_name = activity.get('activityName', 'Unnamed')
    activity_type = activity.get('activityType', {}).get('typeKey', 'unknown')
    source = get_activity_source(activity)

    start_time = parse_activity_time(activity)

    distance = activity.get('distance', 0) / 1000  # Convert to km
    duration = activity.get('duration', 0) / 60  # Convert to minutes

    # Check for data sources
    avg_hr = activity.get('averageHR')
    max_hr = activity.get('maxHR')
    avg_power = activity.get('avgPower')
    max_power = activity.get('maxPower')
    avg_cadence = activity.get('avgRunCadence') or activity.get('avgBikeCadence')
    elevation = activity.get('elevationGain')
    calories = activity.get('calories')

    data_sources = []
    if avg_hr:
        data_sources.append(f'HR: {avg_hr}')
    if max_hr:
        data_sources.append(f'Max HR: {max_hr}')
    if avg_power:
        data_sources.append(f'Power: {avg_power}W')
    if max_power:
        data_sources.append(f'Max Power: {max_power}W')
    if avg_cadence:
        data_sources.append(f'Cadence: {avg_cadence}')
    if elevation:
        data_sources.append(f'Elevation: {elevation}m')
    if calories:
        data_sources.append(f'Calories: {calories}')

    sources_str = ', '.join(data_sources) if data_sources else 'Basic data only'

    return (f"  {source} | ID: {activity_id}\n"
            f"  Name: {activity_name}\n"
            f"  Time: {start_time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"  Type: {activity_type} | {distance:.2f} km | {duration:.1f} min\n"
            f"  Data: {sources_str}")


def merge_activity_data(activities: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Merge Zwift and Garmin activities with specific strategy:

    Priority: Garmin (Activity 1) takes precedence for ALL fields
    From Zwift (Activity 2): Only take missing fields that Garmin doesn't have

    Specific overrides from Zwift:
    - distance (more accurate for virtual routes)
    - elevation data (elevationGain, elevationLoss, min/max)
    - GPS coordinates (virtual map polyline)
    - hasPolyline flag

    Name format: Keep the Zwift activity title (e.g. "Zwift - Sand And Sequoias in Watopia")

    Everything else comes from Garmin, especially:
    - HR, power, calories, cadence (Garmin sensor data is authoritative)
    """
    if not activities:
        return {}

    if len(activities) == 1:
        return activities[0]

    # Separate Zwift and Garmin activities
    zwift_activities = [a for a in activities if is_zwift_activity(a)]
    garmin_activities = [a for a in activities if not is_zwift_activity(a)]

    # If we have both Zwift and Garmin, use specific merge strategy
    if zwift_activities and garmin_activities:
        # Use the first of each as the source
        zwift = zwift_activities[0]
        garmin = garmin_activities[0]

        # Start with Garmin as base - it has ALL the sensor data we want
        merged = garmin.copy()

        # Override ONLY these specific route/terrain fields from Zwift
        zwift_override_fields = [
            'distance',  # Zwift's distance is accurate for virtual routes
            'elevationGain',  # Zwift's elevation profile
            'elevationLoss',
            'maxElevation',
            'minElevation',
            'startLatitude',  # Virtual GPS coordinates
            'startLongitude',
            'endLatitude',
            'endLongitude',
            'hasPolyline',  # Zwift has the route polyline data
            'locationName',  # e.g., "Watopia"
        ]

        for field in zwift_override_fields:
            if field in zwift:
                # Even if value is 0.0 or empty, use Zwift's value for these fields
                merged[field] = zwift[field]

        # For any other fields that Garmin doesn't have, use Zwift's value
        for field, value in zwift.items():
            if field not in merged or merged[field] is None or merged[field] == 0.0:
                # Only fill in if Garmin truly doesn't have this data
                if field not in zwift_override_fields:  # Don't double-process override fields
                    # Skip fields that Garmin has valid data for
                    if field in ['averageHR', 'maxHR', 'calories', 'avgPower', 'maxPower',
                                'averageBikingCadenceInRevPerMinute', 'maxBikingCadenceInRevPerMinute',
                                'bmrCalories', 'normPower', 'aerobicTrainingEffect',
                                'anaerobicTrainingEffect', 'trainingStressScore']:
                        continue  # Keep Garmin's values for sensor data
                    merged[field] = value

        # Keep the original Zwift activity title (e.g. "Zwift - Sand And Sequoias in Watopia")
        zwift_name = zwift.get('activityName', 'Zwift Activity')
        merged['activityName'] = zwift_name

        # Add metadata to track merge source
        merged['_mergeInfo'] = {
            'zwiftActivityId': zwift.get('activityId'),
            'garminActivityId': garmin.get('activityId'),
            'routeDataFrom': 'Zwift',
            'sensorDataFrom': 'Garmin',
            'mergedFields': zwift_override_fields
        }

        return merged

    # If only one type, fall back to generic merge
    def score_activity(act):
        score = 0
        if act.get('averageHR') or act.get('maxHR'):
            score += 10
        if act.get('avgPower') or act.get('maxPower'):
            score += 10
        if act.get('averageBikingCadenceInRevPerMinute'):
            score += 5
        if act.get('elevationGain'):
            score += 5
        if act.get('calories'):
            score += 3
        score += (act.get('distance', 0) / 1000)
        return score

    base_activity = max(activities, key=score_activity)
    merged = base_activity.copy()

    # Supplement with data from other activities
    for activity in activities:
        if activity == base_activity:
            continue

        for key, value in activity.items():
            if key not in merged or merged[key] is None:
                merged[key] = value

    return merged


def build_merged_fit_for_group(api: Garmin, group: List[Dict[str, Any]]) -> None:
    """Download original .FIT files for a duplicate group and build a merged .FIT file locally."""
    zwift_activities = [a for a in group if is_zwift_activity(a)]
    garmin_activities = [a for a in group if not is_zwift_activity(a)]

    if zwift_activities and garmin_activities:
        garmin_act = garmin_activities[0]
        zwift_act = zwift_activities[0]
    else:
        print("\n⚠️  Could not automatically distinguish Garmin vs Zwift in this group.")
        for idx, act in enumerate(group, 1):
            print(f"  [{idx}] {get_activity_source(act)} | ID: {act.get('activityId')} | {act.get('activityName')}")
        try:
            base_idx = int(input("Select base activity (sensor data, e.g. 1): ").strip()) - 1
            route_idx = int(input("Select route activity (GPS/distance/elevation, e.g. 2): ").strip()) - 1
            if base_idx == route_idx or not (0 <= base_idx < len(group)) or not (0 <= route_idx < len(group)):
                print("❌ Invalid selection.")
                return
        except ValueError:
            print("❌ Invalid input.")
            return
        garmin_act = group[base_idx]
        zwift_act = group[route_idx]

    garmin_id = garmin_act.get("activityId")
    zwift_id = zwift_act.get("activityId")
    target_title = zwift_act.get("activityName") or garmin_act.get("activityName") or "Virtual Ride"
    start_date = parse_activity_time(garmin_act).strftime("%Y-%m-%d")

    print("\n🧪 Test-upload tip: Garmin Connect rejects uploads with the exact same start time as an existing activity.")
    shift_raw = input("Shift timestamps for side-by-side test upload? Seconds (e.g. 60) or Enter for 0: ").strip()
    try:
        shift_seconds = int(shift_raw) if shift_raw else 0
    except ValueError:
        print("⚠️  Invalid shift value, using 0 seconds.")
        shift_seconds = 0

    output_dir = Path("merged_activities") / f"{start_date}_garmin-{garmin_id}_zwift-{zwift_id}"

    print(f"\n📥 Downloading Garmin activity {garmin_id} original .FIT...")
    ok_g, garmin_res, err_g = safe_api_call(download_activity_fit, api, garmin_id, output_dir, "garmin")
    if not ok_g:
        print(f"❌ Failed to download Garmin activity {garmin_id}: {err_g}")
        return
    garmin_fit_path, garmin_zip_path = garmin_res

    print(f"📥 Downloading Zwift activity {zwift_id} original .FIT...")
    ok_z, zwift_res, err_z = safe_api_call(download_activity_fit, api, zwift_id, output_dir, "zwift")
    if not ok_z:
        print(f"❌ Failed to download Zwift activity {zwift_id}: {err_z}")
        return
    zwift_fit_path, zwift_zip_path = zwift_res

    suffix = f"_shift{shift_seconds:+d}s" if shift_seconds else ""
    merged_fit_path = output_dir / f"merged_{garmin_id}_{zwift_id}{suffix}.fit"

    print("\n🔧 Merging .FIT files...")
    try:
        report = merge_fit_files(
            garmin_fit_path,
            zwift_fit_path,
            merged_fit_path,
            timestamp_shift_seconds=shift_seconds,
        )
    except Exception as exc:
        print(f"❌ Failed to merge .FIT files: {exc}")
        return

    print("\n✅ Merged .FIT file created!")
    print("=" * 70)
    print(f"  Output file:     {report.output_path.resolve()}")
    print(f"  Target title:    {target_title}")
    print(
        f"  Records matched: {report.matched_record_count}/{report.garmin_record_count} "
        f"(Zwift records: {report.zwift_record_count}, alignment: {report.alignment_mode})"
    )
    print(f"  GPS points:      {report.gps_points_added}")
    if report.total_distance_m is not None:
        print(f"  Total distance:  {report.total_distance_m / 1000:.2f} km")
    if report.total_ascent_m is not None or report.total_descent_m is not None:
        print(f"  Elevation:       +{report.total_ascent_m or 0} m / -{report.total_descent_m or 0} m")
    if report.sub_sport_updated:
        print("  Sub-sport:       VIRTUAL_ACTIVITY (for map display in Garmin Connect)")
    if report.timestamp_shift_seconds:
        print(f"  Timestamp shift: {report.timestamp_shift_seconds:+d} s (safe for side-by-side test upload)")
    if garmin_zip_path or zwift_zip_path:
        print(f"  Original backups saved in: {output_dir.resolve()}")
    print("=" * 70)

    print("\n💡 Note: .FIT activity files do not store an activity title, so Garmin Connect")
    print("   assigns a generic name on manual import unless renamed via the API.")
    upload_choice = input(
        f"Upload merged .FIT to Garmin Connect now and set title to \"{target_title}\"? [y/N]: "
    ).strip().lower()

    if upload_choice == "y":
        print(f"\n📤 Uploading {report.output_path.name} and applying Zwift title...")
        ok_up, new_id, err_up = safe_api_call(
            upload_and_rename_activity,
            api,
            report.output_path,
            target_title,
            activity_date=start_date,
        )
        if not ok_up:
            print(f"❌ Upload/rename failed: {err_up}")
            return
        print(f"✅ Uploaded and renamed! Activity ID: {new_id}")
        print(f"   Title: {target_title}")
        print(f"   Link:  https://connect.garmin.com/modern/activity/{new_id}")
    else:
        print("\n📤 Manual upload instructions:")
        print("   1. Open https://connect.garmin.com -> Cloud icon (top right) -> Import Data")
        print(f"   2. Upload: {report.output_path.resolve()}")
        print(f"   3. Rename the imported activity to: {target_title}")
        if shift_seconds:
            print("   4. Compare side-by-side with your originals, then delete the shifted test activity when done.")
        else:
            print("   4. Note: Since timestamps were not shifted, Garmin Connect will reject it as a duplicate")
            print("      unless you delete the originals first (backups are saved above) or upload to a test account.")


def run_full_backup_flow(api: Garmin) -> bool:
    """Run or resume a full backup of every activity in Garmin Connect."""
    print("\n🛡️  Full Garmin Connect Account Backup")
    print("=" * 60)

    exists, manifest_path, count = has_full_backup(DEFAULT_FULL_BACKUP_DIR)
    if exists:
        print(f"📁 Existing backup found ({count} activities recorded in {manifest_path}).")
        print("   Already backed-up activities will be skipped automatically (resumable).")

    dir_raw = input(f"Backup directory (default: {DEFAULT_FULL_BACKUP_DIR}): ").strip()
    backup_dir = Path(dir_raw) if dir_raw else DEFAULT_FULL_BACKUP_DIR

    print(f"\n📥 Step 1/2: Fetching full activity list from Garmin Connect...", flush=True)
    print(f"   Destination: {backup_dir.resolve()}", flush=True)
    print("   (Press Ctrl+C at any time — progress is saved incrementally and can be resumed.)\n", flush=True)

    def on_batch(total_so_far: int) -> None:
        print(f"   📋 Indexed {total_so_far} activities so far...", flush=True)

    def on_retry(attempt: int, max_retries: int, wait_s: float) -> None:
        print(f"   ⏳ Rate limited (429) — waiting {wait_s:.0f}s before retry {attempt}/{max_retries}...", flush=True)

    started_downloads = False

    def on_progress(idx: int, total: int, status: str, label: str) -> None:
        nonlocal started_downloads
        if not started_downloads:
            print(f"\n💾 Step 2/2: Downloading original .FIT archives ({total} total activities)...\n", flush=True)
            started_downloads = True
        icon = {
            "backed_up": "💾",
            "skipped": "⏭️ ",
            "metadata_only": "📝",
        }.get(status, "❌")
        print(f"  [{idx}/{total}] {icon} {status:13s} | {label}", flush=True)

    ok, report, err = safe_api_call(
        backup_all_activities,
        api,
        backup_dir=backup_dir,
        on_batch=on_batch,
        on_retry=on_retry,
        on_progress=on_progress,
    )
    if not ok:
        print(f"\n❌ Backup interrupted or failed: {err}")
        return False

    print("\n✅ Full backup complete!")
    print("=" * 60)
    print(f"  Total activities:  {report.total_activities}")
    print(f"  Newly backed up:   {report.backed_up}")
    print(f"  Already backed up: {report.skipped_existing}")
    print(f"  Metadata only:     {report.metadata_only} (manual activities without .FIT)")
    print(f"  Failed:            {report.failed}")
    print(f"  Manifest:          {report.manifest_path.resolve()}")
    print("=" * 60)
    return report.failed == 0


def replace_single_group(api: Garmin, group: List[Dict[str, Any]]) -> None:
    """Safely replace a single duplicate pair with pre-delete & post-upload security backups."""
    zwift_activities = [a for a in group if is_zwift_activity(a)]
    garmin_activities = [a for a in group if not is_zwift_activity(a)]

    if not (zwift_activities and garmin_activities):
        print("⚠️  Safe replace currently requires a Zwift + Garmin pair.")
        return

    garmin_act = garmin_activities[0]
    zwift_act = zwift_activities[0]
    start_date = parse_activity_time(garmin_act).strftime("%Y-%m-%d")

    print("\n🛡️  Phase 1/2: Creating security backup & validating merged .FIT (no Garmin changes yet)...")
    ok_prep, prepared, err_prep = safe_api_call(
        prepare_pair_backup_and_merge,
        api,
        garmin_act,
        zwift_act,
        start_date=start_date,
    )
    if not ok_prep:
        print(f"❌ Preparation failed (nothing changed on Garmin Connect): {err_prep}")
        return

    r = prepared.merge_report
    print("\n✅ Pre-merge security backup & strict FIT validation passed!")
    print("=" * 70)
    print(f"  Backup folder:   {prepared.pair_dir.resolve()}")
    print(f"  Garmin original: {prepared.garmin_id} ({prepared.garmin_title})")
    print(f"  Zwift original:  {prepared.zwift_id} ({prepared.zwift_title})")
    print(f"  Final title:     {prepared.zwift_title}")
    print(
        f"  Matched records: {r.matched_record_count}/{r.garmin_record_count} "
        f"| GPS: {r.gps_points_added} | Dist: {(r.total_distance_m or 0)/1000:.2f} km "
        f"| Elev: +{r.total_ascent_m or 0} m"
    )
    print("=" * 70)

    confirm = input(
        "Type 'REPLACE' to delete both duplicates, upload merged .FIT, and save post-upload backup: "
    ).strip()
    if confirm != "REPLACE":
        print("🛑 Cancelled. No changes made to Garmin Connect (local backup & merged .FIT kept).")
        return

    print("\n🚀 Phase 2/2: Replacing duplicates and saving post-upload security backup...")
    result = execute_pair_replacement(api, prepared)
    if result.status == "completed":
        print(f"✅ Replaced successfully! New Activity ID: {result.merged_activity_id}")
        print(f"   Title:          {result.target_title}")
        print(f"   Link:           https://connect.garmin.com/modern/activity/{result.merged_activity_id}")
        print(f"   Security backup:{result.pair_dir.resolve()}")
    elif result.status == "rolled_back":
        print(f"⚠️  Upload failed, originals were automatically restored: {result.restored_ids}")
        print(f"   Error: {result.error}")
    else:
        print(f"❌ Replacement failed: {result.error}")
        print(f"   Your original .FIT backups are safe in: {result.pair_dir.resolve()}")


def run_bulk_merge_flow(api: Garmin, duplicate_groups: List[List[Dict[str, Any]]]) -> None:
    """Two-phase safety-first bulk merge for all detected Zwift + Garmin pairs."""
    zwift_garmin_pairs: list[tuple[Dict[str, Any], Dict[str, Any], str]] = []
    skipped_groups = 0

    for group in duplicate_groups:
        z_acts = [a for a in group if is_zwift_activity(a)]
        g_acts = [a for a in group if not is_zwift_activity(a)]
        if len(z_acts) == 1 and len(g_acts) == 1:
            start_date = parse_activity_time(g_acts[0]).strftime("%Y-%m-%d")
            zwift_garmin_pairs.append((g_acts[0], z_acts[0], start_date))
        else:
            skipped_groups += 1

    if not zwift_garmin_pairs:
        print("⚠️  No clean 1-to-1 Zwift + Garmin pairs found for bulk merge.")
        return

    print(f"\n🛡️  Safe Bulk Merge — {len(zwift_garmin_pairs)} Zwift + Garmin pair(s) detected")
    if skipped_groups:
        print(f"   ({skipped_groups} non-1:1 group(s) skipped — handle those manually in interactive mode)")
    print("=" * 80)
    for idx, (g_act, z_act, s_date) in enumerate(zwift_garmin_pairs, 1):
        g_dur = (g_act.get("duration") or 0) / 60
        z_dist = (z_act.get("distance") or 0) / 1000
        print(
            f"  {idx:2d}. {s_date} | Garmin {g_act.get('activityId')} ({g_dur:.1f} min) "
            f"+ Zwift {z_act.get('activityId')} ({z_dist:.2f} km) -> \"{z_act.get('activityName')}\""
        )
    print("=" * 80)

    # Safety check #1: Full account backup
    has_bk, bk_manifest, bk_count = has_full_backup(DEFAULT_FULL_BACKUP_DIR)
    if has_bk:
        print(f"✅ Full account backup detected ({bk_count} activities in {bk_manifest}).")
    else:
        print("⚠️  WARNING: No full account backup found in backups/full_backup/!")
        bk_choice = input("Run full account backup first? [Y/n]: ").strip().lower()
        if bk_choice != "n":
            run_full_backup_flow(api)

    # Phase 1: Prepare & strictly validate every pair locally (ZERO Garmin Connect mutations)
    print(f"\n🛡️  Phase 1/2: Downloading per-pair backups & validating merged .FIT files locally...")
    prepared_pairs: list[PreparedPair] = []
    prep_failures: list[tuple[Any, Any, str]] = []

    for idx, (g_act, z_act, s_date) in enumerate(zwift_garmin_pairs, 1):
        g_id = g_act.get("activityId")
        z_id = z_act.get("activityId")
        z_title = z_act.get("activityName") or "Virtual Ride"
        print(f"  [{idx}/{len(zwift_garmin_pairs)}] Preparing {s_date} | {z_title} (G:{g_id}, Z:{z_id})...")
        ok_prep, prepared, err_prep = safe_api_call(
            prepare_pair_backup_and_merge,
            api,
            g_act,
            z_act,
            start_date=s_date,
        )
        if ok_prep:
            r = prepared.merge_report
            prepared_pairs.append(prepared)
            print(
                f"      ✅ VALID | matched {r.matched_record_count}/{r.garmin_record_count} "
                f"| GPS {r.gps_points_added} | {(r.total_distance_m or 0)/1000:.2f} km "
                f"| +{r.total_ascent_m or 0} m"
            )
        else:
            prep_failures.append((g_id, z_id, str(err_prep)))
            print(f"      ❌ SKIPPED: {err_prep}")

    print("\n📋 Phase 1 Summary (NO changes have been made on Garmin Connect yet):")
    print(f"   Ready to replace: {len(prepared_pairs)}")
    print(f"   Failed/skipped:   {len(prep_failures)}")
    print(f"   Backups location: {DEFAULT_PAIRS_BACKUP_DIR.resolve()}")

    if not prepared_pairs:
        print("🛑 No valid pairs ready to replace.")
        return

    # Phase 2: Explicit confirmation before ANY deletion/upload
    token = f"REPLACE {len(prepared_pairs)}"
    print(f"\n⚠️  Phase 2/2 will replace {len(prepared_pairs)} duplicate pair(s) on Garmin Connect:")
    print("   • Re-verifies SHA-256 of each local backup before deleting")
    print("   • Deletes the 2 duplicate originals, uploads the merged .FIT, sets the Zwift title")
    print("   • Saves a post-upload security snapshot in each pair's backup folder")
    print("   • Automatically restores originals if an upload fails")
    confirm = input(f"\nType '{token}' to proceed (or press Enter to stop here and keep local files): ").strip()

    if confirm != token:
        print("🛑 Stopped after Phase 1. No changes made on Garmin Connect; all backups & merged .FITs kept.")
        return

    print(f"\n🚀 Executing bulk replacement for {len(prepared_pairs)} pair(s)...\n")
    results = []
    for idx, prepared in enumerate(prepared_pairs, 1):
        print(
            f"  [{idx}/{len(prepared_pairs)}] {prepared.start_date} | {prepared.zwift_title} "
            f"(deleting {prepared.garmin_id} & {prepared.zwift_id})..."
        )
        res = execute_pair_replacement(api, prepared)
        results.append(res)
        if res.status == "completed":
            print(
                f"      ✅ Done -> New ID: {res.merged_activity_id} "
                f"(https://connect.garmin.com/modern/activity/{res.merged_activity_id})"
            )
        elif res.status == "rolled_back":
            print(f"      ⚠️  Rolled back originals ({res.restored_ids}) — {res.error}")
        else:
            print(f"      ❌ Failed: {res.error}")
            print(f"         Backup folder: {res.pair_dir.resolve()}")
        if idx < len(prepared_pairs):
            time.sleep(1.5)

    # Save bulk run audit log
    run_tag = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    audit_path = DEFAULT_PAIRS_BACKUP_DIR / f"bulk_run_{run_tag}.json"
    audit_payload = [
        {
            "pair_dir": str(r.pair_dir),
            "garmin_id": r.garmin_id,
            "zwift_id": r.zwift_id,
            "merged_activity_id": r.merged_activity_id,
            "target_title": r.target_title,
            "status": r.status,
            "error": r.error,
            "restored_ids": r.restored_ids,
        }
        for r in results
    ]
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    audit_path.write_text(json.dumps(audit_payload, indent=2, default=str), encoding="utf-8")

    completed = sum(1 for r in results if r.status == "completed")
    rolled_back = sum(1 for r in results if r.status == "rolled_back")
    failed = sum(1 for r in results if r.status == "failed")

    print("\n🏁 Bulk Merge Complete")
    print("=" * 60)
    print(f"  Completed:   {completed}")
    print(f"  Rolled back: {rolled_back}")
    print(f"  Failed:      {failed}")
    print(f"  Audit log:   {audit_path.resolve()}")
    print("=" * 60)


def run_restore_flow(api: Garmin) -> None:
    """Restore original Garmin + Zwift activities from a per-pair security backup folder."""
    print("\n♻️  Restore Pair From Security Backup")
    print("=" * 60)

    if not DEFAULT_PAIRS_BACKUP_DIR.is_dir():
        print(f"📭 No pair backups found in {DEFAULT_PAIRS_BACKUP_DIR.resolve()}")
        return

    manifests = sorted(DEFAULT_PAIRS_BACKUP_DIR.glob("*/pair_manifest.json"), reverse=True)
    if not manifests:
        print(f"📭 No pair manifests found in {DEFAULT_PAIRS_BACKUP_DIR.resolve()}")
        return

    entries: list[tuple[Path, dict[str, Any]]] = []
    for idx, m_path in enumerate(manifests, 1):
        try:
            data = json.loads(m_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        entries.append((m_path.parent, data))
        title = (data.get("merged") or {}).get("target_title") or "Unknown"
        status = data.get("status", "unknown")
        merged_id = (data.get("uploaded") or {}).get("activityId")
        print(f"  [{idx}] {m_path.parent.name} | status={status} | merged={merged_id} | \"{title}\"")

    if not entries:
        print("📭 No readable pair manifests found.")
        return

    choice = input("\nSelect pair number to restore (or Enter to cancel): ").strip()
    if not choice:
        return
    try:
        pair_dir, data = entries[int(choice) - 1]
    except (ValueError, IndexError):
        print("❌ Invalid selection.")
        return

    confirm = input(
        f"Type 'RESTORE' to delete merged activity (if any) and re-upload originals from {pair_dir.name}: "
    ).strip()
    if confirm != "RESTORE":
        print("🛑 Cancelled.")
        return

    ok, res, err = safe_api_call(restore_pair_from_backup, api, pair_dir)
    if not ok:
        print(f"❌ Restore failed: {err}")
        return

    print(f"✅ Restored originals from {pair_dir.name}:")
    print(f"   Deleted merged ID: {res.get('deleted_merged_id')}")
    print(f"   Restored IDs:      {res.get('restored_ids')}")


def run_dedup_flow(api: Garmin) -> None:
    """Fetch activities, detect duplicates, and run interactive or safe bulk merging."""
    print("\n⚙️  Configuration:")
    limit_raw = input("How many recent activities to fetch? (number, 'all', or Enter for 100): ").strip().lower() or "100"
    activity_type = input("Activity type filter (e.g., 'cycling', 'running', or press Enter for all): ").strip() or None
    print("\n📏 Grouping criteria:")
    time_window = int(input("  Max start time difference in minutes (default: 5): ") or "5")
    duration_tolerance = int(input("  Max duration difference in minutes (default: 2): ") or "2")

    if limit_raw == "all":
        print("\n📥 Fetching ALL activities across your account...")
        success, activities, error = safe_api_call(
            fetch_all_activities,
            api,
            on_batch=lambda n: print(f"   ...fetched {n} activities so far"),
        )
        if success and activity_type:
            activities = [
                a for a in activities
                if activity_type.lower() in (a.get("activityType", {}).get("typeKey", "") or "").lower()
            ]
    else:
        activity_limit = int(limit_raw)
        print(f"\n📥 Fetching {activity_limit} activities...")
        success, activities, error = safe_api_call(
            api.get_activities,
            0,
            activity_limit,
            activity_type,
        )

    if not success:
        print(f"❌ Failed to fetch activities: {error}")
        return

    if not activities:
        print("📭 No activities found.")
        return

    print(f"✅ Found {len(activities)} activities")

    # Group activities by time and duration
    print("\n🔍 Searching for duplicate activities...")
    print(f"   • Start time within {time_window} minutes")
    print(f"   • Duration within {duration_tolerance} minutes")
    duplicate_groups = group_activities_by_time(activities, time_window, duration_tolerance)

    if not duplicate_groups:
        print("✨ No duplicate activities found!")
        return

    print(f"\n🎯 Found {len(duplicate_groups)} group(s) of potential duplicates!")
    mode = input("Review [i]nteractively one-by-one, or run safe [b]ulk merge for all Zwift+Garmin pairs? [i/b]: ").strip().lower()
    if mode == "b":
        run_bulk_merge_flow(api, duplicate_groups)
        return

    print("=" * 50)

    # Interactive display of groups
    for i, group in enumerate(duplicate_groups, 1):
        print(f"\n📍 Group {i}/{len(duplicate_groups)}: {len(group)} activities")
        print("-" * 70)

        # Check if this is a Zwift + Indoor cycling pair
        has_zwift = any(is_zwift_activity(act) for act in group)
        has_indoor = any(not is_zwift_activity(act) for act in group)

        if has_zwift and has_indoor:
            print("🎯 Detected Zwift + Indoor Cycling pair!")

        # Show time and duration differences
        if len(group) == 2:
            time1 = parse_activity_time(group[0])
            time2 = parse_activity_time(group[1])
            duration1 = group[0].get('duration', 0) / 60
            duration2 = group[1].get('duration', 0) / 60

            time_diff_seconds = abs((time2 - time1).total_seconds())
            duration_diff_seconds = abs((duration2 - duration1) * 60)

            print(f"   ⏱️  Start time difference: {time_diff_seconds:.0f} seconds")
            print(f"   ⏱️  Duration difference: {duration_diff_seconds:.0f} seconds")

        for activity in group:
            print(display_activity_info(activity))
            print()

        # Ask user what to do with this group
        print("Options:")
        print("  [r] Replace pair safely (security backup + validate + replace + post-upload backup)")
        print("  [f] Build/test merged .FIT file (optional timestamp shift, no deletion)")
        print("  [m] Show merged summary preview")
        print("  [s] Skip this group")
        print("  [d] Display detailed JSON")
        print("  [a] Auto-merge preview for all remaining groups")
        print("  [q] Quit")

        choice = input("\nYour choice: ").strip().lower()

        if choice == 'q':
            print("👋 Exiting.")
            return
        elif choice == 'r':
            replace_single_group(api, group)
            input("\nPress Enter to continue...")
            continue
        elif choice == 'f':
            build_merged_fit_for_group(api, group)
            input("\nPress Enter to continue...")
            continue
        elif choice == 's':
            print("⏭️  Skipping this group...")
            continue
        elif choice == 'd':
            print("\n📊 Detailed JSON information:")
            for j, activity in enumerate(group, 1):
                print(f"\n{'='*70}")
                print(f"Activity {j}:")
                print(f"{'='*70}")
                print(json.dumps(activity, indent=2))
            input("\nPress Enter to continue...")
            continue
        elif choice == 'a':
            print("\n🔄 Auto-merging preview for all remaining groups...")
            for auto_i, auto_group in enumerate(duplicate_groups[i-1:], i):
                print(f"\n{'='*70}")
                print(f"Group {auto_i}: {len(auto_group)} activities")
                print("-" * 70)
                for activity in auto_group:
                    print(display_activity_info(activity))
                    print()

                merged = merge_activity_data(auto_group)
                print("\n✅ Merged activity data:")
                print(display_activity_info(merged))
                print()
            print("\n✨ All groups processed!")
            return
        elif choice == 'm':
            print("\n🔄 Merging activities...")
            merged = merge_activity_data(group)
            print("\n✅ Merged activity data:")
            print("="*70)
            print(display_activity_info(merged))
            print("="*70)

            zwift_activities = [a for a in group if is_zwift_activity(a)]
            garmin_activities = [a for a in group if not is_zwift_activity(a)]

            print("\n📝 Merge Strategy:")
            if zwift_activities and garmin_activities:
                print("  📍 From Zwift:")
                print("     • Distance, GPS coordinates, elevation/inclination, title")
                print("  💪 From Garmin:")
                print("     • Heart rate, power, cadence, calories, training metrics")
                print(f"\n  🎮 Zwift activity ID: {zwift_activities[0].get('activityId')}")
                print(f"  ⌚ Garmin activity ID: {garmin_activities[0].get('activityId')}")
            else:
                print(f"  - Combined data from {len(group)} sources")

            if zwift_activities:
                print(f"\n  📊 Zwift activities in group: {len(zwift_activities)}")
            if garmin_activities:
                print(f"  📊 Garmin activities in group: {len(garmin_activities)}")

            input("\nPress Enter to continue...")


def main():
    print("🚴 Garmin Zwift Merger")
    print("=" * 50)
    print("🎮 Specialized for merging Zwift + Indoor Cycling activities")

    api = init_api()

    if not api:
        print("❌ Failed to initialize API. Exiting.")
        return

    while True:
        print("\n📋 Main Menu:")
        print("  [1] Full backup of ALL Garmin Connect activities (resumable, recommended first)")
        print("  [2] Find & merge duplicate activities (interactive or safe bulk)")
        print("  [3] Restore a merged pair from local security backup")
        print("  [q] Quit")

        action = input("\nSelect an option: ").strip().lower()
        if action == "1":
            run_full_backup_flow(api)
        elif action == "2":
            run_dedup_flow(api)
        elif action == "3":
            run_restore_flow(api)
        elif action == "q":
            print("👋 Goodbye!")
            return
        else:
            print("⚠️  Please choose 1, 2, 3, or q.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n\n🚪 Exiting. Goodbye! 👋")
    except Exception as e:
        print(f"\n❌ Unexpected error: {e}")