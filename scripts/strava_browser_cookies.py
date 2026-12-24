"""Restore the Strava session stored in a GitHub Actions secret."""
# Import required libraries
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from selenium import webdriver
from selenium.webdriver.chrome.options import Options


def restore_session(profile, source):
    cookies = json.loads(Path(source).read_text())
    if not isinstance(cookies, list) or not cookies:
        raise ValueError('Invalid Strava session')
    profile = Path(profile).resolve()
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    options = Options()
    options.add_argument('--headless=new')
    options.add_argument('--no-sandbox')
    options.add_argument('--disable-dev-shm-usage')
    options.add_argument('--window-size=390,844')
    options.add_argument('--user-agent=Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/15.0 Mobile/15E148 Safari/604.1')
    options.add_argument(f'--user-data-dir={profile}')
    driver = webdriver.Chrome(options=options)
    try:
        # Chrome requires a page on the cookie's domain before cookies can be added
        driver.get('https://www.strava.com/')
        for cookie in cookies:
            if cookie.get('domain', '').lstrip('.') not in ('strava.com', 'www.strava.com'):
                raise ValueError('Invalid cookie domain')
            driver.add_cookie({k: v for k, v in cookie.items() if k in ('name', 'value', 'domain', 'path', 'secure', 'httpOnly', 'expiry', 'sameSite')})
        # Confirm the restored cookies still provide an authenticated session
        driver.get('https://www.strava.com/dashboard')
        if not driver.current_url.startswith('https://www.strava.com/dashboard'):
            raise RuntimeError('Strava session is not authenticated')
        print('Strava session restored.')
    finally:
        driver.quit()


def renew_session():
    """Log in interactively, verify the cookies, and update the Actions secret."""
    with tempfile.TemporaryDirectory(prefix='mowl-strava-') as temp:
        root = Path(temp)
        options = Options()
        options.add_argument(f'--user-data-dir={root / "login"}')
        driver = webdriver.Chrome(options=options)
        try:
            driver.get('https://www.strava.com/login')
            input('Log in to Strava in the browser, then return here and press Enter: ')
            driver.get('https://www.strava.com/dashboard')
            url = urlparse(driver.current_url)
            if url.scheme != 'https' or url.hostname != 'www.strava.com' or url.path != '/dashboard':
                raise RuntimeError('Strava login could not be verified; secret was not changed')
            cookies = [c for c in driver.get_cookies()
                       if c.get('domain', '').lstrip('.') in ('strava.com', 'www.strava.com')]
        finally:
            driver.quit()
        if not cookies:
            raise RuntimeError('No Strava cookies found; secret was not changed')
        cookie_file = root / 'cookies.json'
        cookie_file.touch(mode=0o600)
        cookie_file.write_text(json.dumps(cookies))
        print('Verifying the restored session before updating GitHub...')
        restore_session(root / 'verification', cookie_file)
        subprocess.run(['gh', 'secret', 'set', 'MOWL_STRAVA_SESSION'],
                       input=cookie_file.read_bytes(), check=True)
        print('GitHub Actions Strava session updated.')


if __name__ == '__main__':
    if len(sys.argv) == 2 and sys.argv[1] == 'renew':
        renew_session()
    elif len(sys.argv) == 4 and sys.argv[1] == 'restore':
        restore_session(sys.argv[2], sys.argv[3])
    else:
        raise SystemExit('Usage: strava_browser_cookies.py renew | restore PROFILE FILE')
