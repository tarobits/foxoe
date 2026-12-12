"""Deployment messages use the same supported languages as the dashboard."""
import json
import os
from pathlib import Path
import re

_catalog = json.loads(Path(__file__).with_name('locales.json').read_text())
_language = 'en'


def configure(arguments):
    """Choose a supported CLI language, preferring explicit arguments over locale variables."""
    global _language
    locale = next((os.environ[key] for key in ('LC_ALL', 'LC_MESSAGES', 'LANG') if os.environ.get(key)), 'en')
    language = re.split('[-_.@]', locale.lower())[0]
    for index, value in enumerate(arguments):
        if value.startswith('--language='):
            language = value.split('=', 1)[1]
        elif value == '--language' and index + 1 < len(arguments):
            language = arguments[index + 1]
    _language = language if language in _catalog else 'en'


def tr(key, **parameters):
    """Format a required catalog key in the configured language; missing keys are errors."""
    return _catalog[_language][key].format(**parameters)
