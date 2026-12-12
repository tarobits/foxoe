"""Check deployment translation coverage, formatting parameters and language selection."""
import ast
import json
from pathlib import Path
import re

from deploy import i18n


def test_deployment_catalogs_cover_calls_and_preserve_parameters():
    """Require matching catalog keys and placeholders for every deployment translation call."""
    root = Path(__file__).parents[1]
    catalog = json.loads((root / 'deploy/locales.json').read_text())
    assert catalog['en'].keys() == catalog['de'].keys()
    for key in catalog['en']:
        assert set(re.findall(r'\{\w+\}', catalog['en'][key])) == set(re.findall(r'\{\w+\}', catalog['de'][key]))
    for filename in ('manage.py', 'setup_system.py'):
        tree = ast.parse((root / 'deploy' / filename).read_text())
        for call in ast.walk(tree):
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == 'tr':
                assert isinstance(call.args[0], ast.Constant)
                assert call.args[0].value in catalog['en']


def test_language_precedence_and_recovery(monkeypatch):
    """Prefer explicit language flags and recover predictably from unsupported locales."""
    try:
        monkeypatch.setenv('LANG', 'de_DE.UTF-8')
        monkeypatch.setenv('LC_MESSAGES', 'en_US.UTF-8')
        monkeypatch.setenv('LC_ALL', 'de_DE.UTF-8')
        i18n.configure([])
        assert i18n.tr('interrupted') == 'unterbrochen'
        i18n.configure(['--language', 'en'])
        assert i18n.tr('interrupted') == 'interrupted'
        i18n.configure(['--language=de'])
        assert i18n.tr('interrupted') == 'unterbrochen'
    finally:
        i18n.configure(['--language=en'])
