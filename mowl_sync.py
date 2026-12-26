"""Synchronize MOWL rides to Garmin, with verified duplicate cleanup."""
import argparse
import datetime as dt
import gzip
import io
import zipfile
import fitdecode
import logging
import os
import re
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time

from dotenv import load_dotenv

from merge_cycling_fit import merge, read_fit

log = logging.getLogger(__name__)
UTC = dt.timezone.utc
CYCLING_TYPES = {'indoor_cycling', 'virtual_ride', 'cycling'}


def timestamp(value):
    if not value:
        raise ValueError('Missing activity start time')
    parsed = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def activity_interval(activity):
    start = timestamp(activity['start_date'])
    duration = activity.get('elapsed_time')
    if not isinstance(duration, (int, float)) or duration <= 0:
        raise ValueError('Missing activity elapsed time')
    return start, start + dt.timedelta(seconds=duration)


def fit_interval(path):
    """Build the activity interval used for matching from a FIT recording."""
    records, _ = read_fit(path)
    begin, finish = min(records), max(records)
    return begin, finish


def fit_match_interval(path):
    begin, finish = fit_interval(path)
    return {'start_date': begin.isoformat(), 'elapsed_time': (finish - begin).total_seconds()}


def find_garmin_match(activity, garmin_activities):
    start, end = activity_interval(activity)
    matches = []
    for row in garmin_activities:
        kind = row.get('activityType') or {}
        kind = kind.get('typeKey', '') if isinstance(kind, dict) else kind
        if kind not in CYCLING_TYPES or not row.get('activityId'):
            continue
        try:
            other_start = timestamp(row['startTimeGMT'])
            duration = float(row.get('elapsedDuration') or row.get('duration') or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if duration <= 0:
            continue
        other_end = other_start + dt.timedelta(seconds=duration)
        overlap = (min(end, other_end) - max(start, other_start)).total_seconds()
        shorter = min((end - start).total_seconds(), duration)
        if overlap >= .8 * shorter and abs((start - other_start).total_seconds()) <= 900:
            matches.append(row)
    if len(matches) > 1:
        raise ValueError('Multiple Garmin activities match; manual review required')
    return matches[0] if matches else None


class Journal:
    def __init__(self, path, checkpoint=None):
        self.root = Path(path).resolve().parent
        self.checkpoint = checkpoint
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute('PRAGMA journal_mode=DELETE')
        self.db.execute('''CREATE TABLE IF NOT EXISTS mowl_sync (
            strava_id TEXT PRIMARY KEY, status TEXT NOT NULL, garmin_original_id TEXT,
            garmin_upload_id TEXT, detail TEXT, updated TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(mowl_sync)')}
        if 'artifact_dir' not in columns:
            self.db.execute('ALTER TABLE mowl_sync ADD COLUMN artifact_dir TEXT')
        self.db.commit()
        os.chmod(path, 0o600)

    def get(self, ident):
        return self.db.execute('SELECT status, garmin_original_id, garmin_upload_id FROM mowl_sync WHERE strava_id=?', (str(ident),)).fetchone()

    def failure_detail(self, ident):
        row = self.db.execute('SELECT detail FROM mowl_sync WHERE strava_id=?', (str(ident),)).fetchone()
        return row[0] if row else None

    def reserve(self, ident, original, artifact_dir=None):
        # Reservation precedes upload. A crash or network error remains uncertain
        # and is never automatically retried, preventing accidental duplicates.
        try:
            self.db.execute("INSERT INTO mowl_sync (strava_id,status,garmin_original_id,artifact_dir) VALUES (?,?,?,?)", (str(ident), 'uploading', str(original) if original else None, str(Path(artifact_dir).resolve().relative_to(self.root)) if artifact_dir else None))
            self.db.commit()
        except sqlite3.IntegrityError:
            return False
        if self.checkpoint:
            self.checkpoint()
        return True

    def artifacts(self, ident):
        row = self.db.execute('SELECT artifact_dir FROM mowl_sync WHERE strava_id=?', (str(ident),)).fetchone()
        if not row or not row[0]:
            return None
        path = Path(row[0])
        if not path.is_absolute():
            return str(self.root / path)
        # Older local journals stored absolute paths from a different machine.
        parts = path.parts
        if 'mowl-sync' in parts:
            idx = len(parts) - 1 - list(reversed(parts)).index('mowl-sync')
            return str(self.root.joinpath(*parts[idx + 1:]))
        return str(path)

    def claim_cleanup(self, ident):
        cursor = self.db.execute("UPDATE mowl_sync SET status='cleanup_in_progress', updated=CURRENT_TIMESTAMP WHERE strava_id=? AND status IN ('uploaded','awaiting_strava','uploaded_replacement')", (str(ident),))
        self.db.commit()
        if cursor.rowcount == 1 and self.checkpoint:
            self.checkpoint()
        return cursor.rowcount == 1

    def update(self, ident, status, uploaded=None, detail=None):
        self.db.execute('UPDATE mowl_sync SET status=?,garmin_upload_id=?,detail=?,updated=CURRENT_TIMESTAMP WHERE strava_id=?', (status, str(uploaded) if uploaded else None, detail, str(ident)))
        self.db.commit()
        if self.checkpoint:
            self.checkpoint()


def uploaded_activity_id(response):
    if not isinstance(response, dict):
        raise ValueError('Unexpected Garmin upload response')
    result = response.get('detailedImportResult')
    if not isinstance(result, dict) or result.get('failures'):
        raise ValueError('Garmin did not confirm a successful import')
    successes = result.get('successes')
    if not isinstance(successes, list) or len(successes) != 1 or not isinstance(successes[0], dict):
        raise ValueError('Garmin did not return exactly one imported activity')
    ident = successes[0].get('internalId') or successes[0].get('activityId')
    if not ident or not str(ident).isdigit():
        raise ValueError('Garmin did not return an activity ID')
    return str(ident)


def safe_failure_reason(detail):
    """Expose known errors and HTTP status only, never raw API responses or tokens."""
    known = (
        'Unexpected Garmin upload response',
        'Garmin did not confirm a successful import',
        'Garmin did not return exactly one imported activity',
        'Garmin did not return an activity ID',
        'Uploaded Garmin activity could not be verified',
    )
    if detail in known:
        return detail
    match = re.search(r'\b(400|401|403|404|409|413|422|429|500|502|503|504)\b', detail or '')
    if match:
        service = 'Garmin' if 'garmin.com' in (detail or '').lower() else ('GitHub' if 'github.com' in (detail or '').lower() else 'Garmin or journal')
        return f'{service} request returned HTTP {match.group(1)}'
    return 'The original error is unavailable or cannot safely be shown in the log'


def fit_bytes(path):
    downloaded = Path(path).read_bytes()
    if downloaded.startswith(b'\x1f\x8b'):
        return gzip.decompress(downloaded)
    if zipfile.is_zipfile(io.BytesIO(downloaded)):
        with zipfile.ZipFile(io.BytesIO(downloaded)) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith('.fit') and not n.startswith('__MACOSX/')]
            if len(names) != 1:
                raise ValueError('Expected exactly one FIT file in Strava ZIP')
            return archive.read(names[0])
    return downloaded


def fit_device_identity(path):
    """Return a strict device/session identity, or fail closed if incomplete."""
    file_id = None
    session = None
    with fitdecode.FitReader(io.BytesIO(fit_bytes(path))) as reader:
        for message in reader:
            if not isinstance(message, fitdecode.FitDataMessage):
                continue
            if message.name in ('file_id', 'session'):
                values = {f.name: f.value for f in message.fields if f.value is not None}
                if message.name == 'file_id':
                    if file_id is not None:
                        raise ValueError('Multiple FIT file identifiers')
                    file_id = values
                else:
                    if session is not None:
                        raise ValueError('Multiple FIT sessions')
                    session = values
    if not file_id or not session or file_id.get('manufacturer') != 'garmin':
        raise ValueError('Not a Garmin activity with one session')
    serial = file_id.get('serial_number')
    created = file_id.get('time_created')
    start = session.get('start_time')
    elapsed = session.get('total_elapsed_time')
    if not serial or not created or not start or not isinstance(elapsed, (int, float)) or elapsed <= 0:
        raise ValueError('Missing device or session identity')
    return serial, created, start, round(elapsed, 2)


def verify_uploaded_metrics(detail, fit_path):
    """Require important metrics in Garmin's imported activity before replacement."""
    _, session = read_fit(fit_path)
    summary = detail.get('summaryDTO') if isinstance(detail, dict) else None
    if not isinstance(summary, dict):
        raise ValueError('Garmin did not return imported activity metrics')
    checks = {
        'total_distance': ('distance', 2.0),
        'total_calories': ('calories', 1.0),
        'total_training_effect': ('trainingEffect', 0.051),
        'total_anaerobic_training_effect': ('anaerobicTrainingEffect', 0.051),
        'training_load_peak': ('activityTrainingLoad', 1.0),
        'max_power': ('maxPower', 1.0),
        'max_cadence': ('maxBikeCadence', 1.0),
    }
    for field, (key, tolerance) in checks.items():
        expected = session.get(field)
        if expected is None:
            continue
        value = summary.get(key)
        if not isinstance(value, (int, float)) or abs(value - expected) > tolerance:
            raise ValueError(f'Imported Garmin metric {key} was not preserved')
    if not isinstance(summary.get('distance'), (int, float)):
        raise ValueError('Imported Garmin distance is unavailable')


def delete_garmin_activity(api, activity_id):
    api.delete_activity(activity_id)
    try:
        api.get_activity(activity_id)
    except Exception as exc:
        if '404' not in str(exc):
            raise RuntimeError('Cannot verify deletion of original Garmin activity') from exc
    else:
        raise RuntimeError('Original Garmin activity is still accessible')


def replace_garmin_original(ident, original_id, api, journal, folder):
    """Backups are checkpointed before deleting; uncertain mutations are never retried."""
    original_id = str(original_id)
    garmin_file = folder / 'garmin-original.zip'
    output = folder / 'to-garmin.fit'
    read_fit(garmin_file)
    read_fit(output)
    identity = fit_device_identity(garmin_file)
    original = api.get_activity(original_id)
    start = (original.get('summaryDTO') or {}).get('startTimeGMT')
    if str(original.get('activityId')) != original_id or not start or abs((timestamp(start) - identity[2]).total_seconds()) > 1:
        raise RuntimeError('Original Garmin activity does not match backup')
    journal.update(ident, 'deleting_original')
    log.info('Strava %s: deleting backed-up Garmin original %s before upload', ident, original_id)
    try:
        delete_garmin_activity(api, original_id)
        journal.update(ident, 'original_deleted')
    except Exception as exc:
        journal.update(ident, 'deletion_uncertain', detail=str(exc)[:500])
        raise RuntimeError('Deletion is uncertain; backup retained and automatic retry blocked') from exc
    upload_prepared(ident, api, journal, folder, replacement=True)


def upload_prepared(ident, api, journal, folder, replacement=False):
    output = folder / 'to-garmin.fit'
    journal.update(ident, 'uploading')
    try:
        log.info('Strava %s: uploading FIT to Garmin', ident)
        uploaded = uploaded_activity_id(api.upload_activity(str(output)))
        detail = api.get_activity(uploaded)
        if not isinstance(detail, dict) or str(detail.get('activityId')) != uploaded:
            raise ValueError('Uploaded Garmin activity could not be verified')
        journal.update(ident, 'uploaded_replacement' if replacement else 'uploaded', uploaded)
    except Exception as exc:
        journal.update(ident, 'uncertain', detail=str(exc)[:500])
        log.warning('Strava %s: %s', ident, safe_failure_reason(str(exc)))
        if replacement:
            log.warning('Strava %s: Garmin original is backed up in the encrypted journal', ident)
        raise RuntimeError('Upload may have happened; journal blocks automatic retry. Check Garmin before resolving.') from exc
    log.info('Strava %s: uploaded Garmin activity %s; checking before cleanup', ident, uploaded)


def recover_conflict(activity, api, journal, rows):
    """Resume an unresolved 409 only when the original is the sole matching ride."""
    ident = str(activity['id'])
    state = journal.get(ident)
    detail = journal.failure_detail(ident) or ''
    reason = safe_failure_reason(detail)
    if not state or state[0] != 'uncertain' or not state[1] or state[2] or reason not in ('Garmin request returned HTTP 409', 'Garmin or journal request returned HTTP 409'):
        return False
    artifact_dir = journal.artifacts(ident)
    if not artifact_dir:
        raise RuntimeError('Missing backups for conflict recovery')
    folder = Path(artifact_dir)
    match = find_garmin_match(fit_match_interval(folder / 'mowl-original.fit'), rows)
    if not match or str(match['activityId']) != state[1]:
        raise RuntimeError('Cannot uniquely identify the original Garmin activity for conflict recovery')
    log.info('Strava %s: Garmin rejected the earlier upload; resuming with backed-up original', ident)
    replace_garmin_original(ident, state[1], api, journal, folder)
    return True


def reconcile_uploaded(activity, api, journal, rows):
    """Identify an upload with a lost/malformed response by its exact FIT bytes."""
    ident = str(activity['id'])
    state = journal.get(ident)
    folder_name = journal.artifacts(ident)
    if (not state or state[0] != 'uncertain' or not state[1] or not folder_name or
            journal.failure_detail(ident) != 'Garmin did not return exactly one imported activity'):
        return False
    folder = Path(folder_name)
    match = find_garmin_match(fit_match_interval(folder / 'mowl-original.fit'), rows)
    if not match or str(match['activityId']) == state[1]:
        return False
    candidate_id = str(match['activityId'])
    data = api.download_activity(candidate_id, api.ActivityDownloadFormat.ORIGINAL)
    with tempfile.NamedTemporaryFile(dir=folder) as downloaded:
        downloaded.write(data)
        downloaded.flush()
        if fit_bytes(downloaded.name) != fit_bytes(folder / 'to-garmin.fit'):
            raise RuntimeError('Garmin activity does not match the uploaded FIT backup')
    detail = api.get_activity(candidate_id)
    if str(detail.get('activityId')) != candidate_id:
        raise RuntimeError('Cannot verify recovered Garmin activity')
    journal.update(ident, 'uploaded_replacement', candidate_id)
    log.info('Strava %s: verified uploaded Garmin activity %s against FIT backup', ident, candidate_id)
    return True


def reconcile_recent_upload(activity, api, journal):
    """Recheck an ambiguous import without ever uploading the FIT again."""
    ident = str(activity['id'])
    state = journal.get(ident)
    if (not state or state[0] != 'uncertain' or not state[1] or
            journal.failure_detail(ident) != 'Garmin did not return exactly one imported activity'):
        return False
    begin, end = activity_interval(activity)
    start_day = (begin.date() - dt.timedelta(days=1)).isoformat()
    end_day = (end.date() + dt.timedelta(days=1)).isoformat()
    log.info('Strava %s: checking Garmin for the uploaded FIT before retrying on a later run', ident)
    for delay in (0, 3, 7, 12):
        if delay:
            time.sleep(delay)
        rows = api.get_activities_by_date(start_day, end_day)
        if reconcile_uploaded(activity, api, journal, rows):
            return True
    log.warning('Strava %s: upload not yet verified; journal retains backups and blocks another upload', ident)
    return False


def process(activity, match, api, original, journal, root):
    ident = str(activity['id'])
    if not ident.isdigit():
        raise ValueError('Invalid Strava activity ID')
    if journal.get(ident):
        log.warning('Strava %s: already in journal (%s); no retry', ident, journal.get(ident)[0])
        return 'skipped'
    parent = Path(root) / ident
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder = Path(tempfile.mkdtemp(prefix='attempt-', dir=parent))
    if not original:
        raise RuntimeError('Strava original download failed')
    # Strava may return a gzip or ZIP instead of a bare FIT.
    downloaded = fit_bytes(original)
    original_fit = folder / 'mowl-original.fit'
    original_fit.write_bytes(downloaded)
    original_fit.chmod(0o600)
    read_fit(original_fit)
    output = folder / 'to-garmin.fit'
    garmin_id = match['activityId'] if match else None
    if match:
        log.info('Strava %s: merging with Garmin %s', ident, garmin_id)
        data = api.download_activity(str(garmin_id), api.ActivityDownloadFormat.ORIGINAL)
        garmin_file = folder / 'garmin-original.zip'
        garmin_file.write_bytes(data)
        garmin_file.chmod(0o600)
        merge(original_fit, garmin_file, output)
    else:
        log.info('Strava %s: no matching Garmin activity; preparing MOWL original', ident)
        shutil.copyfile(original_fit, output)
    output.chmod(0o600)
    read_fit(output)
    if not journal.reserve(ident, garmin_id, folder):
        log.warning('Strava %s: another run already reserved this activity', ident)
        return 'skipped'
    if garmin_id:
        replace_garmin_original(ident, garmin_id, api, journal, folder)
    else:
        upload_prepared(ident, api, journal, folder)
    return 'uploaded'


def cleanup_uploaded(activity, api, journal, days, marker):
    """Remove verified duplicates only after checking imported Garmin metrics."""
    from strava_browser import recent_rides, delete_confirmed_watch_copy
    from strava import download_multiple_activities
    import pandas as pd

    ident = str(activity['id'])
    state = journal.get(ident)
    if not state or state[0] not in ('uploaded', 'awaiting_strava', 'uploaded_replacement'):
        return
    _, original_id, uploaded_id = state
    if not original_id:
        log.info('Strava %s: no Garmin original to replace; synchronization complete', ident)
        journal.update(ident, 'complete', uploaded_id)
        return
    artifact_dir = journal.artifacts(ident)
    if not artifact_dir or not uploaded_id or original_id == uploaded_id:
        raise RuntimeError('Missing original or uploaded Garmin identity; cannot clean up')
    folder = Path(artifact_dir)
    mowl_file, garmin_file, merged_file = (folder / n for n in ('mowl-original.fit', 'garmin-original.zip', 'to-garmin.fit'))
    identity = fit_device_identity(garmin_file)
    uploaded = api.get_activity(uploaded_id)
    if str(uploaded.get('activityId')) != uploaded_id:
        raise RuntimeError('Cannot verify uploaded Garmin activity')
    verify_uploaded_metrics(uploaded, merged_file)
    log.info('Strava %s: uploaded Garmin %s metrics verified', ident, uploaded_id)
    if state[0] != 'uploaded_replacement':
        original = api.get_activity(original_id)
        if str(original.get('activityId')) != original_id:
            raise RuntimeError('Cannot verify original Garmin activity')
        start = (original.get('summaryDTO') or {}).get('startTimeGMT')
        if not start or abs((timestamp(start) - identity[2]).total_seconds()) > 1:
            raise RuntimeError('Original Garmin activity start does not match backup')
    begin, _ = fit_interval(mowl_file)
    ride_day = begin.astimezone().date()
    candidates = [x for x in recent_rides(days, marker, include_all=True)
                  if str(x['id']) != ident and marker.casefold() not in x['name'].casefold()
                  and abs((dt.date.fromisoformat(x['date']) - ride_day).days) <= 1]
    log.info('Strava %s: checking %d possible non-MOWL copies', ident, len(candidates))
    matched = []
    if candidates:
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            files = download_multiple_activities(pd.DataFrame(candidates), download_dir=tmp)
            if len(files) != len(candidates) or any(not item for item in files):
                raise RuntimeError('Could not inspect every possible Strava duplicate')
            for row, path in zip(candidates, files):
                try:
                    is_same = fit_device_identity(path) == identity
                except (ValueError, OSError):
                    is_same = False
                if is_same:
                    backup = folder / f"strava-watch-{row['id']}.fit"
                    backup.write_bytes(fit_bytes(path))
                    backup.chmod(0o600)
                    matched.append((row['id'], backup))
    if not matched:
        log.info('Strava %s: no matching watch copy found; nothing to delete on Strava', ident)
    # Mutations are reserved before starting. If the process stops or a response
    # is unclear, automatic retries stop rather than risk deleting the wrong item.
    if not journal.claim_cleanup(ident):
        log.warning('Strava %s: cleanup already claimed by another run', ident)
        return
    try:
        for duplicate_id, backup in matched:
            log.info('Strava %s: deleting verified watch copy %s', ident, duplicate_id)
            delete_confirmed_watch_copy(duplicate_id, ident, mowl_file, backup, garmin_file)
        if state[0] != 'uploaded_replacement':
            log.info('Strava %s: replacing Garmin original %s with %s', ident, original_id, uploaded_id)
            delete_garmin_activity(api, original_id)
        journal.update(ident, 'complete', uploaded_id)
    except Exception as exc:
        journal.update(ident, 'cleanup_uncertain', uploaded_id, str(exc)[:500])
        raise RuntimeError('Cleanup may be incomplete; automatic retry blocked') from exc
    log.info('Strava %s: verified watch copies and replaced Garmin original', ident)


def main(argv=None):
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--days', type=int, default=7)
    parser.add_argument('--after', help='Only activities starting at or after this UTC timestamp')
    parser.add_argument('--settle-minutes', type=int, default=5)
    args = parser.parse_args(argv)
    if args.days <= 0 or args.settle_minutes < 0:
        parser.error('Invalid days or waiting time')
    if os.getenv('MOWL_CLOUD_STATE') != '1':
        parser.error('Uploading requires the encrypted GitHub journal')
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter('%(levelname)s %(message)s'))
    log.addHandler(handler)
    log.propagate = False
    log.setLevel(logging.INFO)
    marker = os.getenv('MOWL_STRAVA_MARKER', 'MOWL').strip()
    if not marker:
        raise ValueError('MOWL activity marker must not be empty')
    after = timestamp(args.after) if args.after else None
    log.info('Checking last %d days, waiting %d minutes after each ride', args.days, args.settle_minutes)
    root = Path('outputs/mowl-sync')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    log.info('Restoring encrypted synchronization journal')
    from cloud_sync_state import CloudState
    cloud = CloudState(root, os.environ['GITHUB_REPOSITORY'], os.environ['GH_TOKEN'], os.environ['MOWL_STATE_KEY'])
    cloud.restore()
    token_file = root / 'garmin-tokens' / 'garmin_tokens.json'
    if not token_file.is_file():
        raise RuntimeError('Encrypted state does not contain Garmin tokens')
    prior_token = token_file.read_bytes()
    from strava import download_multiple_activities
    from strava_browser import recent_rides, StravaActivityListError
    from garmin_connect import get_api
    import pandas as pd

    log.info('Reading Strava activities')
    try:
        activities = recent_rides(args.days, marker)
    except StravaActivityListError as exc:
        log.error('%s', exc)
        return 1
    log.info('Found %d MOWL rides on Strava', len(activities))
    log.info('Connecting to Garmin')
    api = get_api()
    if token_file.read_bytes() != prior_token:
        cloud.checkpoint()
        prior_token = token_file.read_bytes()
    now = dt.datetime.now(UTC)
    rows = api.get_activities_by_date((now.date() - dt.timedelta(days=args.days + 1)).isoformat(), (now.date() + dt.timedelta(days=1)).isoformat())
    log.info('Found %d Garmin activities in the search period', len(rows))
    journal = Journal(root / 'journal.sqlite3', checkpoint=cloud.checkpoint)
    failures = 0
    for activity in activities:
        log.info('Processing Strava %s', activity['id'])
        try:
            previous = journal.get(activity['id'])
            if previous:
                if previous[0] == 'uncertain' and (recover_conflict(activity, api, journal, rows) or reconcile_uploaded(activity, api, journal, rows)):
                    cleanup_uploaded(activity, api, journal, args.days, marker)
                elif previous[0] in ('uploaded', 'awaiting_strava', 'uploaded_replacement'):
                    cleanup_uploaded(activity, api, journal, args.days, marker)
                elif previous[0] in ('uploading', 'uncertain', 'cleanup_in_progress', 'cleanup_uncertain', 'deleting_original', 'original_deleted', 'deletion_uncertain'):
                    failures += 1
                    log.error('Strava %s: journal status %s requires review; no automatic retry', activity['id'], previous[0])
                    log.error('Strava %s: %s', activity['id'], safe_failure_reason(journal.failure_detail(activity['id'])))
                    artifact_dir = journal.artifacts(activity['id']) if previous[0] == 'uncertain' else None
                    if artifact_dir:
                        interval = fit_match_interval(Path(artifact_dir) / 'mowl-original.fit')
                        for candidate in rows:
                            if find_garmin_match(interval, [candidate]):
                                log.info('Strava %s: overlapping Garmin activity %s requires verification', activity['id'], candidate['activityId'])
                else:
                    log.info('Activity is already recorded as %s', previous[0])
                continue
            with tempfile.TemporaryDirectory(dir=root) as tmp:
                files = download_multiple_activities(pd.DataFrame([activity]), download_dir=tmp)
                if not files or not files[0]:
                    raise RuntimeError('Could not download MOWL original')
                fit = Path(tmp) / 'validated.fit'
                fit.write_bytes(fit_bytes(files[0]))
                begin, finish = fit_interval(fit)
                if now - begin > dt.timedelta(days=args.days) or (after and begin < after):
                    log.info('Strava %s: outside the configured date range', activity['id'])
                    continue
                if now < finish + dt.timedelta(minutes=args.settle_minutes):
                    ready_at = finish + dt.timedelta(minutes=args.settle_minutes)
                    log.info('Strava %s: waiting until %s UTC for Garmin synchronization; a later run will retry', activity['id'], ready_at.strftime('%Y-%m-%d %H:%M:%S'))
                    continue
                detail = dict(activity, start_date=begin.isoformat(), elapsed_time=(finish - begin).total_seconds())
                match = find_garmin_match(detail, rows)
                try:
                    outcome = process(detail, match, api, fit, journal, root)
                except RuntimeError:
                    if not reconcile_recent_upload(detail, api, journal):
                        raise
                    outcome = 'uploaded'
                if outcome == 'uploaded':
                    cleanup_uploaded(detail, api, journal, args.days, marker)
        except Exception as exc:
            failures += 1
            log.error('Strava %s: processing failed (%s); check the activity and journal before retrying',
                      activity['id'], type(exc).__name__)
            if isinstance(exc, ValueError) and str(exc).startswith('Imported Garmin metric '):
                log.error('%s', exc)
            elif isinstance(exc, StravaActivityListError):
                log.error('%s', exc)
    log.info('Finished: %d MOWL rides checked, %d failures', len(activities), failures)
    if token_file.read_bytes() != prior_token:
        cloud.checkpoint()
    return 1 if failures else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        log.error('Synchronization stopped during setup (%s); check the last status message and credentials', type(exc).__name__)
        sys.exit(1)
