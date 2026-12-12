"""Keep key appearance validation and live updates consistent with saved launcher settings."""
import pytest
from pydantic import ValidationError

from foxoe.models import Application, Button, Configuration
from foxoe.controller import Controller


def test_null_icon_and_text_size_survive_launcher_and_live_updates():
    """Preserve text-only keys while rejecting invalid updates without changing the layout."""
    app = Application(id='app', name='Text', url='https://example.test', icon=None, textSize=24)
    controller = Controller(Configuration(apps=[app]), 'http://127.0.0.1:8765')
    controller.connect('browser')
    controller.context('browser', 'home', 'http://127.0.0.1:8765/')
    launcher = controller.buttons()[0]
    assert launcher is not None
    assert launcher['icon'] is None
    assert launcher['textSize'] == 24
    controller.context('browser', 'doc', app.url)
    controller.layout('browser', 'doc', 'show', {'id': 'main', 'buttons': [{'id': 'a', 'label': '42', 'icon': None, 'textSize': 32}]})
    before = controller.state()
    for changes in [{'textSize': 0}, {'textSize': 33}, {'textSize': True}, {'textSize': '20'}, {'icon': '../../secret'}, {'icon': ''}]:
        with pytest.raises(ValidationError):
            controller.layout('browser', 'doc', 'update', {'id': 'a', 'changes': changes})
        assert controller.state() == before
    controller.layout('browser', 'doc', 'update', {'id': 'a', 'changes': {'icon': 'user', 'textSize': 8}})
    action, home = controller.buttons()[0], controller.buttons()[14]
    assert action is not None and home is not None
    assert action['icon'] == 'user'
    assert action['textSize'] == 8
    assert home['icon'] == 'home'


@pytest.mark.parametrize('size', [None, True, False, 7, 33, -100, 1e10, 14.5, '14', {}, []])
def test_invalid_text_sizes_rejected(size):
    """Reject coercible, fractional and out-of-range font sizes on apps and actions."""
    with pytest.raises(ValidationError):
        Button(id='a', label='A', textSize=size)
    with pytest.raises(ValidationError):
        Application(id='app', name='App', url='https://example.test', textSize=size)


def test_omitted_style_preserves_defaults():
    """Retain the window icon and fourteen-pixel text when no style is supplied."""
    button = Button(id='a', label='A')
    assert button.icon == 'window'
    assert button.textSize == 14


@pytest.mark.parametrize('field', ['iconColor', 'textColor', 'backgroundColor'])
def test_color_validation_and_atomic_updates(field):
    """Accept full hex colors and clearing while preserving state after malformed updates."""
    app = Application.model_validate({'id': 'app', 'name': 'App', 'url': 'https://example.test', field: '#12aBcF'})
    controller = Controller(Configuration(apps=[app]), 'http://127.0.0.1:8765')
    controller.connect('browser')
    controller.context('browser', 'home', 'http://127.0.0.1:8765/')
    launcher = controller.buttons()[0]
    assert launcher is not None and launcher[field] == '#12aBcF'
    controller.context('browser', 'doc', app.url)
    controller.layout('browser', 'doc', 'show', {'id': 'main', 'buttons': [{'id': 'a', 'label': 'A', field: '#123456'}]})
    before = controller.state()
    for invalid in ['red', '#fff', '#12345678', 'url(https://evil.test)', '#gggggg', '', 0, True, []]:
        with pytest.raises(ValidationError):
            controller.layout('browser', 'doc', 'update', {'id': 'a', 'changes': {field: invalid}})
        assert controller.state() == before
    controller.layout('browser', 'doc', 'update', {'id': 'a', 'changes': {field: None}})
    action = controller.buttons()[0]
    assert action is not None and action[field] is None
