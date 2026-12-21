from unittest.mock import Mock

import pytest
from selenium.common.exceptions import TimeoutException

import strava_browser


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
