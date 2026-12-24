import json
from unittest.mock import Mock

import pytest
from selenium.common.exceptions import TimeoutException

import strava_browser


def test_session_cookies_are_restored_in_each_browser(monkeypatch):
    cookie = {'name': 'session', 'value': 'private', 'domain': '.strava.com', 'path': '/'}
    monkeypatch.setenv('STRAVA_SESSION_COOKIES', json.dumps([cookie]))
    for _ in range(2):
        driver = Mock()
        strava_browser.restore_browser_cookies(driver)
        driver.get.assert_called_once_with('https://www.strava.com/')
        driver.add_cookie.assert_called_once_with(cookie)


def test_restore_rejects_cookies_for_other_domains(monkeypatch):
    monkeypatch.setenv('STRAVA_SESSION_COOKIES', json.dumps([{'domain': 'example.com'}]))
    driver = Mock()
    with pytest.raises(strava_browser.StravaActivityListError, match='domain'):
        strava_browser.restore_browser_cookies(driver)
    driver.add_cookie.assert_not_called()


def test_activity_list_retries_first_page_after_timeout(monkeypatch):
    driver = Mock()
    wait = Mock()
    wait.until.side_effect = [TimeoutException(), ['activity']]
    monkeypatch.setattr(strava_browser, 'WebDriverWait', lambda *args: wait)

    assert strava_browser.wait_for_activity_rows(driver, first_page=True) == ['activity']
    driver.refresh.assert_called_once()
    assert wait.until.call_count == 2


def test_unreadable_later_page_fails_without_resetting_pagination(monkeypatch):
    driver = Mock()
    wait = Mock()
    wait.until.side_effect = TimeoutException()
    monkeypatch.setattr(strava_browser, 'WebDriverWait', lambda *args: wait)

    with pytest.raises(strava_browser.StravaActivityListError, match='two attempts'):
        strava_browser.wait_for_activity_rows(driver, first_page=False)
    driver.refresh.assert_not_called()
    assert wait.until.call_count == 2
