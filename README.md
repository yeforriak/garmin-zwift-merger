# Garmin Zwift Merger

A Python CLI tool to identify, back up, and merge duplicate Garmin Connect activities, specialized for combining **Garmin Indoor Cycling** recordings (authoritative sensors & training metrics) with **Zwift** rides (virtual GPS map, elevation, distance, and route title).

## Use Case

When you record a Zwift ride on both Zwift and a Garmin watch/Edge, Garmin Connect ends up with two duplicate activities:
- **Garmin Indoor Cycling** has accurate Heart Rate, Power, Normalized Power, Cadence, Calories, Device Attribution, Training Effect, Training Load, and Recovery Time, but no GPS map, elevation profile, or accurate virtual distance.
- **Zwift** has the virtual route GPS track, elevation profile, distance, speed, grade, and route title (e.g. `Zwift - Sand And Sequoias in Watopia`), but lacks Garmin's Firstbeat training metrics and often has incomplete HR data.

This tool merges both original `.FIT` files into a single valid `.FIT` activity, safely replaces the duplicates in Garmin Connect, preserves the exact Zwift title, and maintains full & per-pair security backups with rollback/restore.

## Features

- **Full Account Backup (Resumable):** Downloads original `.zip`/`.fit` archives and metadata JSON for every activity in your Garmin Connect account with SHA-256 checksums, live progress logs, and `429` rate-limit backoff.
- **Duplicate Detection:** Groups activities by configurable start time window (default `5 min`) and duration tolerance (default `2 min`), automatically identifying Zwift + Garmin pairs.
- **Binary `.FIT` Merging:** Keeps Garmin's `.FIT` file as the base (preserving device info, HR, power, cadence, developer fields, and proprietary Garmin/Firstbeat messages) and overlays Zwift's GPS coordinates, distance, altitude, speed, and grade.
- **Garmin Connect Map & Title Support:** Sets `sub_sport` to `VIRTUAL_ACTIVITY` so Garmin Connect renders the virtual route map, and applies the original Zwift activity title via API after upload.
- **Two-Phase Safe Bulk Replacement:**
  - **Phase 1 (Read-Only):** Backs up both originals per pair, builds the merged `.FIT`, and runs strict CRC + FIT profile validation before touching Garmin Connect.
  - **Phase 2 (Explicit Confirmation):** Re-verifies backup SHA-256 checksums, deletes duplicates, uploads & renames the merged `.FIT`, saves a post-upload security snapshot, and automatically rolls back if an upload fails.
- **One-Command Restore:** Revert any replaced pair from its local security backup folder.
- **Side-by-Side Test Mode:** Optionally shift timestamps (e.g. `+60s`) to upload and inspect a merged `.FIT` without deleting existing activities.

## Prerequisites

- **Python 3.12+** (pinned in `.python-version`)
- **[uv](https://docs.astral.sh/uv/)** (recommended) or `pip`

## Installation

Using `uv` (recommended):

```bash
uv sync
```

Or with `venv` + `pip`:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install garminconnect fit-tool
```

## Configuration (Optional)

You can provide Garmin Connect credentials via environment variables (otherwise the CLI prompts interactively and supports MFA):

```bash
export EMAIL="your.email@example.com"
export PASSWORD="your_password"
export GARMINTOKENS="~/.garminconnect"  # default token cache location
```

## Usage

```bash
uv run main.py
```

After authenticating with Garmin Connect, choose from the main menu:

1. **`[1]` Full backup of ALL Garmin Connect activities** *(recommended before bulk merging)*
   - Paginates through your entire account and saves every activity's metadata JSON and original `.zip`/`.fit` file under `backups/full_backup/` with a `manifest.json` index.
   - Safe to interrupt with `Ctrl+C` and re-run; already backed-up activities are skipped automatically.
2. **`[2]` Find & merge duplicate activities (Interactive or Safe Bulk)**
   - Enter a count of recent activities or `all` to scan your entire account.
   - **Safe Bulk Merge (`[b]`):** Processes all 1-to-1 Zwift + Garmin pairs in two phases:
     - **Phase 1:** Checks for a full backup, creates a per-pair security backup folder under `backups/merged_pairs/`, builds each merged `.FIT`, and strictly validates it (zero Garmin Connect modifications).
     - **Phase 2:** Prompts for explicit confirmation (`REPLACE <N>`), replaces each pair safely with automatic rollback on failure, captures a post-upload backup snapshot, and writes a bulk audit log.
   - **Interactive Mode (`[i]`):** Inspect and handle groups one at a time:
     - `[r]` Replace pair safely (pre-delete backup + strict validation + replace + post-upload snapshot)
     - `[f]` Build/test merged `.FIT` locally (with optional timestamp shift and upload+rename prompt, no deletion)
     - `[m]` Preview merged summary metrics
     - `[d]` Inspect raw activity JSON
     - `[s]` Skip / `[q]` Quit
3. **`[3]` Restore a merged pair from local security backup**
   - Select any folder in `backups/merged_pairs/` to delete the merged activity and re-upload both original Garmin & Zwift activities with their original titles.

### Merging Local `.FIT` Files Standalone

You can also merge two local `.FIT` files directly without connecting to Garmin Connect:

```bash
uv run fit_merger.py garmin.fit zwift.fit -o merged.fit
```

Pass `--shift-seconds 60` to shift all timestamps for a side-by-side test upload in Garmin Connect without triggering duplicate-timestamp rejection (`409 Conflict`).

## How `.FIT` Merging Works

1. **Base file (Garmin `.FIT`):** Retained in full, keeping Garmin's `file_id`, `device_info`, `developer_data_id`, `field_description`, `event`, proprietary/undocumented Firstbeat messages, and all Garmin sensor streams (HR, power, cadence, calories, Training Effect, Training Load, Normalized Power) on Garmin's original timeline.
2. **Route overlay (Zwift `.FIT`):** Each Garmin record is matched to the nearest Zwift record by wall-clock timestamp (within 5 seconds, with automatic relative-offset fallback if clocks diverged) to inject:
   - `position_lat`, `position_long`
   - `distance` (monotonically non-decreasing)
   - `altitude` & `enhanced_altitude`
   - `speed` & `enhanced_speed`
   - `grade`
3. **Lap, Session & Sport summaries:** Updated with Zwift's route distance, ascent/descent, altitude/speed summaries, start/end/bounding-box coordinates, and `sub_sport = VIRTUAL_ACTIVITY` so Garmin Connect displays the map.
4. **Real-world Zwift `.FIT` compatibility:** Tolerates Zwift's optional `0x0000` 14-byte header CRC and non-UTF-8 trailing bytes past null terminators in fixed-size string buffers.
5. **Activity title:** Since FIT Activity files (`file_id.type = 4`) have no title field, the original Zwift title is applied immediately after upload via Garmin Connect's `set_activity_name` API.

## Backup Layout

Local backups and generated `.FIT` files are excluded from Git via `.gitignore`:

```text
backups/
├── full_backup/
│   ├── activities_index.json
│   ├── manifest.json
│   └── activities/
│       ├── <id>_metadata.json
│       └── <id>_original.zip
└── merged_pairs/
    ├── bulk_run_<timestamp>.json
    └── <YYYY-MM-DD>_garmin-<id>_zwift-<id>/
        ├── pair_manifest.json
        ├── garmin_<id>_original.zip
        ├── garmin_<id>.fit
        ├── garmin_<id>_metadata.json
        ├── zwift_<id>_original.zip
        ├── zwift_<id>.fit
        ├── zwift_<id>_metadata.json
        ├── merged_<garmin_id>_<zwift_id>.fit
        ├── uploaded_<new_id>_metadata.json
        └── uploaded_<new_id>_original.zip
```

## Project Structure

- `main.py`: Interactive CLI for authentication, full backup, duplicate detection, interactive/bulk merging, and restore
- `fit_merger.py`: `.FIT` extraction, Garmin + Zwift binary merging, and upload + rename helper
- `backup.py`: Resumable full account backup, per-pair security backup/validation, safe replacement with rollback, and restore
- `tests/`: Unit tests for `.FIT` merging, Zwift encoder quirks, backups, rollback, and restore

## Running Tests

```bash
uv run python -m unittest discover -s tests -v
```

## Disclaimer

- This is an unofficial community tool and is **not affiliated with, endorsed by, or supported by Garmin or Zwift**.
- It relies on the unofficial [`garminconnect`](https://github.com/cyberjunky/python-garminconnect) / `garth` API, which may change without notice.
- **Always run `[1]` Full Backup first** before replacing or deleting any activities in Garmin Connect.
- Keep your local `GARMINTOKENS` directory (`~/.garminconnect`) private and never commit or share it.

## Acknowledgments

- [python-garminconnect](https://github.com/cyberjunky/python-garminconnect) (MIT License) for Garmin Connect API access and authentication/error-handling helper patterns.
- [fit-tool](https://pypi.org/project/fit-tool/) (BSD-3-Clause) for reading, validating, and writing `.FIT` files.

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.

