# Data Analysis for Strava and Garmin Connect

Work in progress. Project working with Strava and Garmin Connect data in various ways, aiming to analyse, process and transform activities.

## Ideas for Later, Components to Implement

- Allow user to send some report regarding total distance ran this year so far at given time intervals, for example every morning? Include average per day that year so far, as well as total (helpful in terms of personal goal)?
- Implement functionality for dashboard on total distance ran this year, including from multisport activities?
- Include total distance for other activity types in dashboard too?
- Add to task in Todoist if one already exists, instead of creating new one?
- Remove default gear when uploading virtual ride activities to Garmin Connect?
- Implement functionality to update calendar notes with calories using AppleScript?
- Implement functionality to create Todoist task suggesting updating gear in Garmin Connect if calendar description contains certain words, such as for a speed run?

## Requirements

- Python ≥ 3.12, as this is required by the pinned GarminConnect version
- ChromeDriver, which can be installed for example via Homebrew
- Strava developer app for the optional Strava API scripts, MOWL sync uses a saved browser session

## Create a Virtual Environment

```bash
python3.12 -m venv .venv
source .venv/bin/activate
```

## Garmin MFA and GitHub Actions

Garmin MFA cannot be completed inside a scheduled GitHub Actions run. The Garmin-to-Todoist and MOWL workflows share the Garmin session in the encrypted MOWL journal, and save refreshed tokens there. They use the same concurrency group so the journal is updated by only one workflow at a time.

1. Install the requirements locally:

```bash
pip install -r requirements.txt
```

2. Create the Garmin token file locally and enter the MFA code from your email when prompted:

```bash
python scripts/create_garmin_tokens.py
```

3. Add a GitHub Actions repository secret named `GARMIN_TOKENS_JSON` with the contents of:

```bash
~/.garminconnect/garmin_tokens.json
```

On macOS, this copies the token JSON to your clipboard:

```bash
pbcopy < ~/.garminconnect/garmin_tokens.json
```

4. Keep these existing GitHub secrets configured too: `GARMIN_USER`, `GARMIN_PASS`, `TODOIST_SECTION_ID`, `TODOIST_PROJECT_ID`, and `TODOIST_API_TOKEN`.

Scheduled Garmin-to-Todoist and MOWL runs use the tokens in the encrypted journal, protected by `MOWL_STATE_KEY`. If that session expires or is revoked, updating `GARMIN_TOKENS_JSON` alone does not update the encrypted journal.

## Configure Environment Variables

Copy the environment template to an environment file, and fill in the variables needed to run the project scripts:

```bash
cp .env.template .env
```

## Run the Project Files

Garmin Connect: The file holds functions related to Garmin Connect operations, and running the script will create follow-up tasks in Todoist for today's activities that have not yet been processed.

```bash
python garmin_connect.py
```

Strava: The file holds functions related to Strava operations, and running the script will output details on the activities completed on the days specified in the ACTIVITY_DAYS_RANGE variable from Strava.

```bash
python strava.py
```

Comparison between Strava and Garmin: The file holds functions related to comparing activities from Garmin Connect to Strava, and running the script will output any activities from Garmin Connect that are not in Strava for the days specified in the ACTIVITY_DAYS_RANGE variable.

```bash
python compare_strava_garmin.py
```

Sync between Strava and Garmin: The file holds functions related to keeping track of activities synchronised from Strava to Garmin Connect, and running the script will synchronise activities of the type virtual ride from Strava to Garmin Connect.

```bash
python strava_garmin_sync.py
```

Running metrics from Garmin Connect: Running this script will display a dashboard with various metrics related to running activities, distances and statistics for the current year so far.

```bash
python dashboard.py
```

Testing: The project has a tests directory and uses pytest with mocked APIs.

```bash
python -m pytest -v
```

## Useful External Resources

- [Garmin API Integration for Developers](https://help.validic.com/space/VCS/1681490020/Garmin+API+Integration+for+Developers): Contains list with the names of all Garmon Connect activities
- [Previous problem with Garmin Connect Authentication](https://github.com/cyberjunky/python-garminconnect/issues/332): Discussion related to problems authenticating with Garmi Connect

## MOWL and Garmin FIT merge

Create a local test file from a MOWL original FIT and a Garmin original FIT or Garmin original ZIP:

```bash
python merge_cycling_fit.py path/to/mowl.fit path/to/garmin.zip outputs/merged.fit
```

The files must contain one session each and overlap by at least 80% of the shorter record interval. The output has one record per timestamp; on overlapping heart-rate readings MOWL is preferred, with Garmin as fallback when MOWL has no valid reading. Power, cadence, speed and distance records come from MOWL. The larger session distance is used as the total, without scaling the original MOWL distance series. Elapsed time covers both recordings; timer time is the larger explicitly recorded timer value, if present. These are different measures, especially when a device was paused.

The summary distance may differ from the record series and Garmin may recalculate it. The Garmin file supplies the base, including its device-specific messages, laps, events, calories and training-effect fields. MOWL power and cadence summaries are added; pause events remain Garmin’s. Some summaries may not describe the added data exactly, and Garmin may ignore or recalculate fields on import. The automated sync checks important metrics after import and retains encrypted backups of the originals.

## Automatic MOWL to Garmin sync

A GitHub Actions job is scheduled to check for MOWL activities every 15 minutes and waits at least 5 minutes after an activity ends for the Garmin watch to synchronize. Manual runs use the same waiting period. If a ride is still waiting, the log shows when it becomes eligible and a later run will retry it. GitHub may delay scheduled runs. The synchronization step reports its progress and activity IDs in the Actions log. It uses the saved Strava session and the existing Garmin credentials. The Strava API application is inactive, so the job uses the Strava website session. An expired browser session requires renewing the `MOWL_STRAVA_SESSION` secret.

To renew the Strava session, run `.venv/bin/python scripts/strava_browser_cookies.py renew` locally from the repository. Sign in in the Chrome window, then press Enter in the terminal. The script verifies the restored session and updates the GitHub Actions secret using `gh`; GitHub CLI authentication and Chrome are required. Run the workflow manually afterward to verify GitHub can use the session.

The job combines matching activities using MOWL heart rate first and Garmin as fallback, or imports MOWL alone if no Garmin activity has appeared. If Garmin arrives later than the waiting period, it will not be merged automatically. The Garmin original and merged FIT are encrypted and checkpointed before the original Garmin activity is deleted and the merged file is uploaded. After checking the imported metrics and verifying the duplicate's device and session against the original FIT, it deletes the watch copy from Strava. If Garmin's upload response lacks a single imported activity, the job checks for a unique activity whose original FIT exactly matches the backup, both immediately and on later runs. It never re-uploads while the result is uncertain; the Garmin original remains in the encrypted backup and may need manual restoration. If no matching watch copy is present on Strava, it replaces the Garmin original without deleting anything on Strava. A watch copy arriving later will not be removed automatically. The MOWL Strava activity is protected. Ambiguous matches, missing data or uncertain uploads stop automatic cleanup.

The journal and original FIT backups are encrypted with `MOWL_STATE_KEY` and stored on the `mowl-sync-state` branch. This repository is public: the branch contains ciphertext, not readable training data. Do not delete or rotate the key without migrating that state. GitHub Actions secrets must never be printed or committed. Jobs can fail if Strava changes its website, sessions expire or Garmin changes its unofficial API; check GitHub Actions for failures.
