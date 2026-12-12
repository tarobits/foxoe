"""Keep runtime validation and public schemas intact during typing changes."""
import pytest
from pydantic import TypeAdapter, ValidationError

from foxoe.models import (
    ICON_NAMES, Application, Button, Icon, IconAction, KeyPreview,
    Widget, WidgetContent, WidgetItem,
)
from foxoe.registration import Manifest


def test_icon_type_keeps_the_complete_catalog_enum_and_rejects_nonmembers():
    """Keep catalog validation strict and its public JSON Schema enumeration complete."""
    adapter = TypeAdapter(Icon)
    assert adapter.json_schema() == {'enum': sorted(ICON_NAMES), 'type': 'string'}
    for name in ICON_NAMES:
        assert adapter.validate_python(name) == name
    for invalid in ('', ' user ', '../../secret', 'https://evil.test/icon', '__proto__', 1, True, b'user', [], {}):
        with pytest.raises(ValidationError) as error:
            adapter.validate_python(invalid)
        assert error.value.errors()[0]['type'] == 'literal_error'
    assert adapter.validate_python('user') == 'user'


@pytest.mark.parametrize('model,payload', [
    (Application, {'id': 'app', 'name': 'App', 'url': 'https://example.test'}),
    (Button, {'id': 'action', 'label': 'Action'}),
    (KeyPreview, {}),
    (IconAction, {'target': 'icon'}),
    (Manifest, {'id': 'app', 'name': 'App', 'url': 'https://example.test'}),
    (Widget, {'id': 'widget', 'kind': 'icon'}),
    (WidgetItem, {'id': 'item', 'kind': 'icon'}),
])
def test_icon_fields_preserve_nullable_enums_and_round_trip(model, payload):
    """Verify every icon-bearing model keeps nullability, enum metadata and serialization."""
    schema = model.model_json_schema()['properties']['icon']
    assert schema['anyOf'] == [
        {'enum': sorted(ICON_NAMES), 'type': 'string'}, {'type': 'null'},
    ]
    for value in (None, 'foxoe', 'user'):
        result = model.model_validate({**payload, 'icon': value})
        assert model.model_validate_json(result.model_dump_json()).icon == value
    with pytest.raises(ValidationError):
        model.model_validate({**payload, 'icon': '../../secret'})


def test_widget_kinds_keep_layout_at_the_top_level_only():
    """Allow composed dashboard widgets while rejecting recursively nested layout items."""
    content_kinds = ['clock', 'text', 'value', 'list', 'icon']
    for model in (WidgetContent, WidgetItem):
        assert model(id='content').kind == 'value'
        assert model.model_json_schema()['properties']['kind']['enum'] == content_kinds
        for kind in content_kinds:
            assert model.model_validate({'id': 'content', 'kind': kind}).kind == kind
        with pytest.raises(ValidationError):
            model.model_validate({'id': 'content', 'kind': 'layout'})
    assert Widget(id='widget').kind == 'value'
    assert Widget.model_json_schema()['properties']['kind']['enum'] == [*content_kinds, 'layout']
    with pytest.raises(ValidationError):
        Widget.model_validate({'id': 'widget', 'kind': 'layout', 'items': [{'id': 'nested', 'kind': 'layout'}]})
    widget = Widget(id='widget', kind='layout', items=[WidgetItem(id='child', kind='text')])
    assert Widget.model_validate_json(widget.model_dump_json()) == widget
