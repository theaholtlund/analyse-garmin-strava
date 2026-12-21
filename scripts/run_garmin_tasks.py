"""Run Todoist task creation with the shared encrypted Garmin session."""
import logging
import os
from pathlib import Path

from cloud_sync_state import CloudState


def main():
    root = Path('outputs/mowl-sync').resolve()
    state = CloudState(root, os.environ['GITHUB_REPOSITORY'], os.environ['GH_TOKEN'], os.environ['MOWL_STATE_KEY'])
    logging.info('Restoring the shared encrypted Garmin session')
    state.restore()
    token_dir = root / 'garmin-tokens'
    token_file = token_dir / 'garmin_tokens.json'
    if not token_file.is_file():
        raise RuntimeError('Encrypted state does not contain Garmin tokens')
    os.environ['GARMINTOKENS'] = str(token_dir)
    previous_token = token_file.read_bytes()

    # Import only after configuring the token store, which config.py reads at import time.
    import garmin_connect

    try:
        garmin_connect.get_api()
        # Persist refreshed tokens before creating any Todoist tasks
        if token_file.read_bytes() != previous_token:
            state.checkpoint()
            previous_token = token_file.read_bytes()
        garmin_connect.main()
    finally:
        # A later API call may refresh the session even if task creation fails
        if token_file.read_bytes() != previous_token:
            state.checkpoint()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    main()
