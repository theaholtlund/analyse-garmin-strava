# Import required libraries
import sys
import types
import pytest
from scripts import run_garmin_tasks


@pytest.mark.parametrize('task_fails', [False, True])
def test_shared_session_refresh_is_saved_before_tasks(tmp_path, monkeypatch, task_fails):
    monkeypatch.chdir(tmp_path)
    for key in ('GITHUB_REPOSITORY', 'GH_TOKEN', 'MOWL_STATE_KEY'):
        monkeypatch.setenv(key, 'test')
    events = []
    token = tmp_path / 'outputs/mowl-sync/garmin-tokens/garmin_tokens.json'

    class State:
        def __init__(self, *args):
            pass

        def restore(self):
            token.parent.mkdir(parents=True)
            token.write_text('old')

        def checkpoint(self):
            events.append(('checkpoint', token.read_text()))

    def login():
        assert run_garmin_tasks.os.environ['GARMINTOKENS'] == str(token.parent)
        token.write_text('refreshed')
        events.append(('login',))

    def tasks():
        events.append(('tasks',))
        if task_fails:
            raise RuntimeError('Todoist failed')

    monkeypatch.setattr(run_garmin_tasks, 'CloudState', State)
    monkeypatch.setitem(sys.modules, 'garmin_connect', types.SimpleNamespace(get_api=login, main=tasks))
    if task_fails:
        with pytest.raises(RuntimeError, match='Todoist failed'):
            run_garmin_tasks.main()
    else:
        run_garmin_tasks.main()
    assert events == [('login',), ('checkpoint', 'refreshed'), ('tasks',)]
