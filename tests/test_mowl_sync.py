# Import required libraries
import datetime as dt
from pathlib import Path
import pytest
from mowl_sync import Journal, find_garmin_match, process, uploaded_activity_id, safe_failure_reason
from test_merge_cycling_fit import make_fit


@pytest.fixture
def activity():
    return {'id': 1, 'name': 'MOWL Just Ride', 'start_date': '2026-11-23T05:54:44Z', 'elapsed_time': 1000}


def row(ident=55, start='2026-11-23T05:54:44', kind='indoor_cycling'):
    return {'activityId': ident, 'startTimeGMT': start, 'elapsedDuration': 1000, 'activityType': {'typeKey': kind}}


def test_match_requires_source_and_unambiguous_overlap(activity):
    assert find_garmin_match(activity, [row()])['activityId'] == 55
    assert find_garmin_match(activity, [row(start='2026-11-23T08:00:00')]) is None
    assert find_garmin_match(activity, [row(kind='running')]) is None
    with pytest.raises(ValueError, match='Multiple'):
        find_garmin_match(activity, [row(), row(56)])


def test_upload_response_requires_single_verified_success():
    assert uploaded_activity_id({'detailedImportResult': {'successes': [{'internalId': 123}], 'failures': []}}) == '123'
    for response in (True, {}, {'detailedImportResult': {'successes': [], 'failures': []}},
                     {'detailedImportResult': {'successes': [{'internalId': 1}], 'failures': [{}]}}):
        with pytest.raises(ValueError):
            uploaded_activity_id(response)


def test_upload_is_journaled_and_not_repeated(tmp_path, activity):
    start = dt.datetime(2026, 11, 23, 5, 54, 44, tzinfo=dt.timezone.utc)
    source = tmp_path / 'source.fit'
    make_fit(source, start, [(0, {'power': 100}), (10, {'power': 120})], 100)
    class API:
        calls = 0
        def upload_activity(self, path):
            self.calls += 1
            assert Path(path).exists()
            return {'detailedImportResult': {'successes': [{'internalId': 123}], 'failures': []}}
        def get_activity(self, ident):
            return {'activityId': int(ident)}
    api = API()
    journal = Journal(tmp_path / 'db')
    assert process(activity, None, api, source, journal, tmp_path / 'out') == 'uploaded'
    assert process(activity, None, api, source, journal, tmp_path / 'out') == 'skipped'
    assert api.calls == 1


def test_failed_upload_is_not_retried(tmp_path, activity):
    start = dt.datetime(2026, 11, 23, 5, 54, 44, tzinfo=dt.timezone.utc)
    source = tmp_path / 'source.fit'
    make_fit(source, start, [(0, {}), (10, {})], 100)
    class API:
        def upload_activity(self, path):
            raise TimeoutError('response lost')
    journal = Journal(tmp_path / 'db')
    with pytest.raises(RuntimeError, match='may have happened'):
        process(activity, None, API(), source, journal, tmp_path / 'out')
    assert journal.get(1)[0] == 'uncertain'
    assert journal.failure_detail(1) == 'response lost'
    assert process(activity, None, API(), source, journal, tmp_path / 'out') == 'skipped'


def test_upload_failure_diagnostics_do_not_expose_api_details():
    assert safe_failure_reason('Garmin did not confirm a successful import') == 'Garmin did not confirm a successful import'
    assert safe_failure_reason('409 Client Error at https://example.com/?token=secret') == 'Garmin or journal request returned HTTP 409'
    assert 'secret' not in safe_failure_reason('unexpected response containing secret')
    assert safe_failure_reason('409 at https://connectapi.garmin.com/upload') == 'Garmin request returned HTTP 409'
    assert safe_failure_reason('409 at https://api.github.com/repos') == 'GitHub request returned HTTP 409'


def test_conflict_recovery_requires_unambiguous_garmin_rejection(tmp_path, activity, monkeypatch):
    import mowl_sync
    start = dt.datetime(2026, 11, 23, 5, 54, 44, tzinfo=dt.timezone.utc)
    folder = tmp_path / 'artifacts'
    folder.mkdir()
    make_fit(folder / 'mowl-original.fit', start, [(0, {}), (1000, {})], 100)
    journal = Journal(tmp_path / 'db')
    journal.reserve('1', '55', folder)
    journal.update('1', 'uncertain', detail='409 at https://api.github.com/repos')
    called = []
    monkeypatch.setattr(mowl_sync, 'replace_garmin_original', lambda *args: called.append(args))
    assert not mowl_sync.recover_conflict(activity, None, journal, [row()])
    journal.update('1', 'uncertain', detail='409 at https://connectapi.garmin.com/upload')
    with pytest.raises(ValueError, match='Multiple'):
        mowl_sync.recover_conflict(activity, None, journal, [row(), row(56)])
    assert not called
    assert mowl_sync.recover_conflict(activity, None, journal, [row()])
    assert len(called) == 1


def test_reconcile_requires_exact_uploaded_file(tmp_path, activity):
    import mowl_sync
    start = dt.datetime(2026, 11, 23, 5, 54, 44, tzinfo=dt.timezone.utc)
    folder = tmp_path / 'artifacts'
    folder.mkdir()
    make_fit(folder / 'mowl-original.fit', start, [(0, {}), (1000, {})], 100)
    make_fit(folder / 'to-garmin.fit', start, [(0, {}), (1000, {})], 100)
    journal = Journal(tmp_path / 'db')
    journal.reserve('1', '55', folder)
    journal.update('1', 'uncertain', detail='Garmin did not return exactly one imported activity')
    class API:
        class ActivityDownloadFormat:
            ORIGINAL = 1
        data = b'wrong'
        def download_activity(self, ident, fmt):
            return self.data
        def get_activity(self, ident):
            return {'activityId': int(ident)}
    api = API()
    with pytest.raises(RuntimeError, match='does not match'):
        mowl_sync.reconcile_uploaded(activity, api, journal, [row(123)])
    assert journal.get('1')[0] == 'uncertain'
    api.data = (folder / 'to-garmin.fit').read_bytes()
    assert mowl_sync.reconcile_uploaded(activity, api, journal, [row(123)])
    assert journal.get('1') == ('uploaded_replacement', '55', '123')


def test_recent_upload_reconciliation_waits_for_exact_fit(tmp_path, activity, monkeypatch):
    import mowl_sync
    start = dt.datetime(2026, 11, 23, 5, 54, 44, tzinfo=dt.timezone.utc)
    folder = tmp_path / 'artifacts'
    folder.mkdir()
    make_fit(folder / 'mowl-original.fit', start, [(0, {}), (1000, {})], 100)
    make_fit(folder / 'to-garmin.fit', start, [(0, {}), (1000, {})], 100)
    journal = Journal(tmp_path / 'db')
    journal.reserve('1', '55', folder)
    journal.update('1', 'uncertain', detail='Garmin did not return exactly one imported activity')
    sleeps = []
    monkeypatch.setattr(mowl_sync.time, 'sleep', sleeps.append)
    class API:
        searches = 0
        class ActivityDownloadFormat:
            ORIGINAL = 1
        def get_activities_by_date(self, start_date, end_date):
            self.searches += 1
            return [] if self.searches == 1 else [row(123)]
        def download_activity(self, ident, fmt):
            return (folder / 'to-garmin.fit').read_bytes()
        def get_activity(self, ident):
            return {'activityId': int(ident)}
        def upload_activity(self, path):
            pytest.fail('An uncertain upload must never be uploaded again')
    api = API()
    assert mowl_sync.reconcile_recent_upload(activity, api, journal)
    assert api.searches == 2
    assert sleeps == [3]
    assert journal.get('1') == ('uploaded_replacement', '55', '123')


def test_recent_upload_reconciliation_leaves_unverified_upload_blocked(tmp_path, activity, monkeypatch):
    import mowl_sync
    journal = Journal(tmp_path / 'db')
    journal.reserve('1', '55')
    journal.update('1', 'uncertain', detail='Garmin did not return exactly one imported activity')
    monkeypatch.setattr(mowl_sync.time, 'sleep', lambda delay: None)
    class API:
        def get_activities_by_date(self, start_date, end_date):
            return []
        def upload_activity(self, path):
            pytest.fail('An uncertain upload must never be uploaded again')
    assert not mowl_sync.reconcile_recent_upload(activity, API(), journal)
    assert journal.get('1')[0] == 'uncertain'


def test_merge_path_uploads_mowl_and_garmin_data(tmp_path, activity, monkeypatch):
    import io
    import zipfile
    import mowl_sync
    from merge_cycling_fit import read_fit
    start = dt.datetime(2026, 11, 23, 5, 54, 44, tzinfo=dt.timezone.utc)
    mowl = tmp_path / 'mowl.fit'
    garmin = tmp_path / 'garmin.fit'
    make_fit(mowl, start, [(0, {'heart_rate': 90, 'power': 100}), (10, {'heart_rate': 91, 'power': 120})], 100)
    make_fit(garmin, start, [(0, {'heart_rate': 100}), (10, {'heart_rate': 101})], 110)
    monkeypatch.setattr(mowl_sync, 'fit_device_identity', lambda path: (123, start, start, 10))
    class API:
        deleted = False
        class ActivityDownloadFormat:
            ORIGINAL = 1
        def download_activity(self, ident, fmt):
            assert ident == '55'
            output = io.BytesIO()
            with zipfile.ZipFile(output, 'w') as archive:
                archive.writestr('original.fit', garmin.read_bytes())
            return output.getvalue()
        def upload_activity(self, path):
            assert self.deleted
            records, session = read_fit(path)
            assert records[start]['heart_rate'] == 90
            assert records[start]['power'] == 100
            assert session['total_distance'] == 110
            return {'detailedImportResult': {'successes': [{'internalId': 123}], 'failures': []}}
        def get_activity(self, ident):
            if str(ident) == '55':
                if self.deleted:
                    raise RuntimeError('404 not found')
                return {'activityId': 55, 'summaryDTO': {'startTimeGMT': start.isoformat()}}
            return {'activityId': int(ident)}
        def delete_activity(self, ident):
            assert ident == '55'
            self.deleted = True
    journal = Journal(tmp_path / 'db')
    assert process(activity, row(), API(), mowl, journal, tmp_path / 'out') == 'uploaded'
    assert journal.get(1) == ('uploaded_replacement', '55', '123')


def test_cleanup_deletes_only_after_metrics_and_exact_fit_match(tmp_path, activity, monkeypatch):
    import mowl_sync
    import strava
    import strava_browser
    start = dt.datetime(2026, 11, 23, 5, 54, 44, tzinfo=dt.timezone.utc)
    folder = tmp_path / 'artifacts'
    folder.mkdir()
    for name in ('mowl-original.fit', 'garmin-original.zip', 'to-garmin.fit'):
        make_fit(folder / name, start, [(0, {'heart_rate': 100}), (10, {'heart_rate': 101})], 100)
    source = tmp_path / 'watch.fit'
    make_fit(source, start, [(0, {}), (10, {})], 100)
    identity = (123, start, start, 10)
    monkeypatch.setattr(mowl_sync, 'fit_device_identity', lambda path: identity)
    monkeypatch.setattr(strava_browser, 'recent_rides', lambda *a, **k: [
        {'id': 1, 'name': 'MOWL Just Ride', 'date': '2026-11-23'},
        {'id': 2, 'name': 'Morning Ride', 'date': '2026-11-23'}])
    monkeypatch.setattr(strava, 'download_multiple_activities', lambda *a, **k: [str(source)])
    removed = []
    monkeypatch.setattr(strava_browser, 'delete_confirmed_watch_copy', lambda duplicate, protected, *a: removed.append((duplicate, protected)))
    class API:
        deleted = False
        def get_activity(self, ident):
            if str(ident) == '55':
                if self.deleted:
                    raise RuntimeError('404 not found')
                return {'activityId': 55, 'summaryDTO': {'startTimeGMT': start.isoformat()}}
            return {'activityId': 123, 'summaryDTO': {'distance': 100, 'calories': 342, 'trainingEffect': 0.4}}
        def delete_activity(self, ident):
            assert ident == '55'
            self.deleted = True
    journal = Journal(tmp_path / 'db')
    journal.reserve('1', '55', folder)
    journal.update('1', 'uploaded', '123')
    api = API()
    mowl_sync.cleanup_uploaded(activity, api, journal, 2, 'MOWL')
    assert removed == [(2, '1')]
    assert api.deleted
    assert journal.get('1') == ('complete', '55', '123')


def test_cleanup_refuses_if_imported_metrics_missing(tmp_path, activity, monkeypatch):
    import mowl_sync
    start = dt.datetime(2026, 11, 23, 5, 54, 44, tzinfo=dt.timezone.utc)
    folder = tmp_path / 'artifacts'
    folder.mkdir()
    for name in ('mowl-original.fit', 'garmin-original.zip', 'to-garmin.fit'):
        make_fit(folder / name, start, [(0, {}), (10, {})], 100)
    monkeypatch.setattr(mowl_sync, 'fit_device_identity', lambda path: (123, start, start, 10))
    class API:
        def get_activity(self, ident):
            return {'activityId': 123, 'summaryDTO': {'distance': 100}}
        def delete_activity(self, ident):
            pytest.fail('Must not delete when metrics cannot be verified')
    journal = Journal(tmp_path / 'db')
    journal.reserve('1', '55', folder)
    journal.update('1', 'uploaded', '123')
    with pytest.raises(ValueError, match='calories'):
        mowl_sync.cleanup_uploaded(activity, API(), journal, 2, 'MOWL')
    assert journal.get('1')[0] == 'uploaded'


def test_cleanup_succeeds_when_strava_watch_copy_is_absent(tmp_path, activity, monkeypatch):
    import mowl_sync
    import strava
    import strava_browser
    start = dt.datetime(2026, 11, 23, 5, 54, 44, tzinfo=dt.timezone.utc)
    folder = tmp_path / 'artifacts'
    folder.mkdir()
    for name in ('mowl-original.fit', 'garmin-original.zip', 'to-garmin.fit'):
        make_fit(folder / name, start, [(0, {}), (10, {})], 100)
    monkeypatch.setattr(mowl_sync, 'fit_device_identity', lambda path: (123, start, start, 10))
    monkeypatch.setattr(strava_browser, 'recent_rides', lambda *a, **k: [
        {'id': 1, 'name': 'MOWL Just Ride', 'date': '2026-11-23'}])
    monkeypatch.setattr(strava, 'download_multiple_activities', lambda *a, **k: pytest.fail('No copies to download'))
    monkeypatch.setattr(strava_browser, 'delete_confirmed_watch_copy', lambda *a: pytest.fail('MOWL must be kept'))
    class API:
        deleted = False
        def get_activity(self, ident):
            if str(ident) == '55':
                if self.deleted:
                    raise RuntimeError('404 not found')
                return {'activityId': 55, 'summaryDTO': {'startTimeGMT': start.isoformat()}}
            return {'activityId': 123, 'summaryDTO': {'distance': 100, 'calories': 342, 'trainingEffect': 0.4}}
        def delete_activity(self, ident):
            assert ident == '55'
            self.deleted = True
    journal = Journal(tmp_path / 'db')
    journal.reserve('1', '55', folder)
    journal.update('1', 'awaiting_strava', '123')
    api = API()
    mowl_sync.cleanup_uploaded(activity, api, journal, 2, 'MOWL')
    assert api.deleted
    assert journal.get('1') == ('complete', '55', '123')
