"""App version for the topbar and the status bar.

The version is hand-bumped in pyproject.toml. The commit and its date are
baked into the image by the deploy workflow (the Docker build has no .git);
a local run asks git instead.
"""
import os
import subprocess
import tomllib
from datetime import datetime

from django.conf import settings


def _git(*args):
    try:
        return subprocess.run(['git', *args], cwd=settings.BASE_DIR, capture_output=True,
                              text=True, timeout=2).stdout.strip()
    except OSError:
        return ''


def _load():
    with open(settings.BASE_DIR / 'pyproject.toml', 'rb') as f:
        version = tomllib.load(f)['project']['version']
    commit = os.environ.get('HARVEST_COMMIT') or _git('rev-parse', 'HEAD')
    raw_date = os.environ.get('HARVEST_COMMIT_DATE') or _git('log', '-1', '--format=%cI')
    try:
        date = datetime.fromisoformat(raw_date)
    except ValueError:
        date = None
    return {'version': version, 'commit': commit, 'date': date}


APP_VERSION = _load()


def app_version(request):
    return {'app_version': APP_VERSION}
