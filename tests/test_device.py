"""Verify rendering and USB lifecycle with synthetic devices and deterministic thread signals."""
import importlib
import io
import asyncio
import threading

import pytest

from PIL import Image

from foxoe.controller import Controller
from foxoe.device import DeviceWorker, key_image
from foxoe.models import Configuration


class ImmediateLoop(asyncio.AbstractEventLoop):
    """Run callbacks synchronously so worker behavior can be asserted without another thread."""
    def call_soon_threadsafe(self, callback, *args, context=None):
        """Execute the callback immediately and return an asyncio-compatible handle."""
        callback(*args)
        return asyncio.Handle(callback, args, self, context=context)

    def get_debug(self):
        """Disable asyncio debug hooks that would require a running event loop."""
        return False


class NoWaitStop(threading.Event):
    """Replace wall-clock waits with bounded ticks to keep worker tests deterministic."""
    stopped = False
    ticks = 0
    def set(self):
        """Mark the fake stop event without waiting on a real condition variable."""
        self.stopped = True
    def is_set(self):
        """Report whether the simulated worker has been asked to exit."""
        return self.stopped
    def wait(self, timeout=None):
        """Advance a tick and eventually stop an otherwise unbounded worker loop."""
        self.ticks += 1
        if self.ticks > 10: self.set()
        return self.stopped


def test_driver_api_and_recovery_after_failed_write(monkeypatch):
    """Close a failed USB handle and render all keys after rediscovery."""
    manager_module = importlib.import_module('StreamDeck.DeviceManager')
    helper = importlib.import_module('StreamDeck.ImageHelpers.PILHelper')
    # Use the library's real connection method, so API drift is caught.
    device_class = importlib.import_module('StreamDeck.Devices.StreamDeck').StreamDeck
    assert hasattr(device_class, 'connected')
    config = Configuration()
    config.apps[0].icon = None
    config.apps[0].textSize = 32
    controller = Controller(config, 'http://127.0.0.1:8765')
    controller.connect('browser')
    controller.context('browser', 'doc', 'http://127.0.0.1:8765/')
    worker = DeviceWorker(controller, ImmediateLoop())
    worker.stop = NoWaitStop()
    worker.update()
    class Deck:
        """Model a fifteen-key device that can fail its first rendering attempt."""
        def __init__(self, fails):
            """Set the injected write-failure mode and initialize observable device state."""
            self.fails = fails; self.closed = False; self.writes = 0
        def is_visual(self):
            """Advertise a display-equipped device eligible for worker discovery."""
            return True
        def key_count(self):
            """Expose exactly fifteen physical keys, matching the supported device layout."""
            return 15
        def open(self):
            """Satisfy the device-open operation without acquiring a USB resource."""
            pass
        def reset(self):
            """Satisfy device reset without changing the state under test."""
            pass
        def connected(self):
            """Keep the synthetic handle connected until an injected operation fails."""
            return True
        def set_key_callback(self, callback):
            """Retain the worker callback so the test can simulate physical key input."""
            self.callback = callback
        def set_brightness(self, brightness):
            """Require the configured brightness during initial connection and recovery."""
            assert brightness == 65
        def set_key_image(self, index, image):
            """Inject a write failure or compare rendered keys before stopping the worker."""
            self.writes += 1
            if self.fails: raise OSError('test USB failure')
            if index == 0:
                assert image.tobytes() == key_image(config.apps[0].name, False, False, icon=None, text_size=32).tobytes()
            if index == 14: worker.stop.set()
        def close(self):
            """Record that the worker released the device handle."""
            self.closed = True
    first, second = Deck(True), Deck(False)
    calls = 0
    def enumerate_devices(self):
        """Expose the failing device first, then its working replacement with a bounded retry limit."""
        nonlocal calls
        calls += 1
        if calls > 3:
            worker.stop.set()
        return [first if calls == 1 else second]
    monkeypatch.setattr(manager_module.DeviceManager, '_get_transport', staticmethod(lambda name: None))
    monkeypatch.setattr(manager_module.DeviceManager, 'enumerate', enumerate_devices)
    monkeypatch.setattr(helper, 'to_native_key_format', lambda deck, image: image)
    worker.run()
    assert first.closed and second.closed
    assert second.writes == 15


def test_registered_image_is_rendered_at_key_size_and_dimmed():
    """Keep uploaded artwork at device dimensions and darken disabled keys."""
    output = io.BytesIO()
    Image.new('RGBA', (72, 72), (200, 100, 50, 255)).save(output, 'PNG')
    normal = key_image('Print', False, False, output.getvalue())
    disabled = key_image('Print', True, False, output.getvalue())
    assert normal.size == disabled.size == (72, 72)
    dimmed_pixel, normal_pixel = disabled.getpixel((30, 30)), normal.getpixel((30, 30))
    assert isinstance(dimmed_pixel, tuple) and isinstance(normal_pixel, tuple)
    assert dimmed_pixel[0] < normal_pixel[0]


def test_off_sets_zero_brightness_ignores_keys_and_on_restores_latest_layout(monkeypatch):
    """Keep an off device dark and resume with the newest brightness and button generation."""
    manager_module=importlib.import_module('StreamDeck.DeviceManager')
    helper=importlib.import_module('StreamDeck.ImageHelpers.PILHelper')
    controller=Controller(Configuration(),'http://127.0.0.1:8765')
    queue=controller.connect('browser'); controller.context('browser','doc','http://127.0.0.1:8765/')
    controller.set_device_enabled(False)
    worker=DeviceWorker(controller,ImmediateLoop()); worker.update()
    class Deck:
        """Record brightness and image writes across simulated off/on transitions."""
        closed=False
        brightness=[]
        writes=[]
        def is_visual(self):
            """Advertise a display-equipped device eligible for worker discovery."""
            return True
        def key_count(self):
            """Expose exactly fifteen physical keys, matching the supported device layout."""
            return 15
        def open(self):
            """Satisfy the device-open operation without acquiring a USB resource."""
            pass
        def reset(self):
            """Satisfy device reset without changing the state under test."""
            pass
        def connected(self):
            """Keep the synthetic handle connected until an injected operation fails."""
            return True
        def set_key_callback(self, callback):
            """Retain the worker callback so the test can simulate physical key input."""
            self.callback=callback
        def set_brightness(self, value):
            """Append each requested brightness for ordered transition assertions."""
            self.brightness.append(value)
        def set_key_image(self,index,image):
            """Record which physical key slots receive new images."""
            self.writes.append(index)
        def close(self):
            """Record that the worker released the device handle."""
            self.closed=True
    deck=Deck()
    class Stop(NoWaitStop):
        """Drive power changes between worker iterations without sleeping."""
        def wait(self,timeout=None):
            """Advance through off, changed settings and restored input before ending the loop."""
            self.ticks+=1
            if self.ticks==1:
                assert deck.brightness==[0] and not deck.writes
                deck.callback(deck,0,True); assert queue.empty()
                controller.config.brightness=23; worker.update()
            elif self.ticks==2:
                assert deck.brightness==[0,0] and not deck.writes
                controller.set_device_enabled(True); worker.update()
            else:
                assert deck.brightness[-1]==23 and deck.writes==list(range(15))
                deck.callback(deck,0,False); deck.callback(deck,0,True)
                assert queue.get_nowait()['type']=='launch'
                self.set()
            return self.stopped
    stop = Stop()
    worker.stop=stop
    monkeypatch.setattr(manager_module.DeviceManager,'_get_transport',staticmethod(lambda name:None))
    monkeypatch.setattr(manager_module.DeviceManager,'enumerate',lambda self:[deck])
    monkeypatch.setattr(helper,'to_native_key_format',lambda deck,image:image)
    worker.run()
    assert deck.closed and stop.ticks==3


def test_failed_brightness_write_reconnects_without_waking_device(monkeypatch):
    """Recover from a brightness write failure while keeping runtime power disabled."""
    manager=importlib.import_module('StreamDeck.DeviceManager')
    controller=Controller(Configuration(),'http://127.0.0.1:8765')
    controller.set_device_enabled(False)
    worker=DeviceWorker(controller,ImmediateLoop()); worker.stop=NoWaitStop(); worker.update()
    calls=[]
    class Deck:
        """Model replacement devices with an optional brightness transport failure."""
        closed=False
        def __init__(self,fail):
            """Choose whether this device fails its brightness write."""
            self.fail=fail
        def is_visual(self):
            """Advertise a display-equipped device eligible for worker discovery."""
            return True
        def key_count(self):
            """Expose exactly fifteen physical keys, matching the supported device layout."""
            return 15
        def open(self):
            """Satisfy the device-open operation without acquiring a USB resource."""
            pass
        def reset(self):
            """Satisfy device reset without changing the state under test."""
            pass
        def connected(self):
            """Keep the synthetic handle connected until an injected operation fails."""
            return True
        def set_key_callback(self,callback):
            """Accept callback registration; this case injects no physical key events."""
            pass
        def set_brightness(self,value):
            """Record zero brightness and either fail or terminate the successful recovery."""
            calls.append(value)
            if self.fail: raise OSError('synthetic USB failure')
            worker.stop.set()
        def close(self):
            """Record that the worker released the device handle."""
            self.closed=True
    first,second=Deck(True),Deck(False)
    devices=iter([first,second])
    monkeypatch.setattr(manager.DeviceManager,'_get_transport',staticmethod(lambda name:None))
    monkeypatch.setattr(manager.DeviceManager,'enumerate',lambda self:[next(devices)])
    worker.run()
    assert calls==[0,0] and first.closed and second.closed
    assert controller.device_enabled is False and worker.rendered_generation==-1


def test_builtin_icons_are_drawn_and_home_has_a_house_symbol():
    """Distinguish built-in artwork and keep unknown icon names inside the catalog fallback."""
    from PIL import ImageChops
    printer = key_image('Action', False, False, icon='printer')
    window = key_image('Action', False, False, icon='window')
    assert ImageChops.difference(printer, window).getbbox() is not None
    home = key_image('Home', False, True, icon='home')
    blank = key_image('', False, False, icon=None)
    home_colors = home.crop((12, 4, 60, 44)).getcolors(72 * 72)
    blank_colors = blank.getcolors(72 * 72)
    assert home_colors is not None and len(home_colors) > 2
    assert blank_colors is not None and len(blank_colors) == 1
    assert key_image('', False, False, icon='../../secret').tobytes() == key_image('', False, False, icon='window').tobytes()


def test_custom_icons_override_builtin_icons_and_disabled_icons_are_dimmed():
    """Give uploaded images precedence and dim built-in artwork for disabled keys."""
    output = io.BytesIO()
    Image.new('RGBA', (72, 72), (200, 100, 50, 255)).save(output, 'PNG')
    custom = key_image('Print', False, False, output.getvalue(), icon='printer')
    assert custom.getpixel((36, 20)) == (200, 100, 50)
    normal = key_image('', False, False, icon='home')
    disabled = key_image('', True, False, icon='home')
    from PIL import ImageStat
    assert sum(ImageStat.Stat(disabled).sum) < sum(ImageStat.Stat(normal).sum)


def test_generated_icons_cover_browser_sizes_and_all_supported_key_icons():
    """Require generated artwork for browser manifests and every validated icon name."""
    import json
    from pathlib import Path
    from foxoe.device import ICON_NAMES, builtin_icon
    root = Path(__file__).parents[1]
    manifest = json.loads((root / 'extension/manifest.json').read_text())
    for size, filename in manifest['icons'].items():
        with Image.open(root / 'extension' / filename) as icon:
            assert icon.size == (int(size), int(size))
            assert icon.mode == 'RGBA'
            corner = icon.getpixel((0, 0))
            assert isinstance(corner, tuple) and corner[3] == 0
            assert icon.getbbox() is not None
    for name in ICON_NAMES:
        assert builtin_icon(name) is not None, f'Missing generated asset: {name}; run npm run build:icons'
    fox = (root / 'public/foxoe.svg').read_text()
    assert '<text' not in fox and '<rect' not in fox


def test_text_only_sizes_wrap_within_key_and_keep_home_reserved():
    """Keep text within key bounds across sizes, icons and reserved Home styling."""
    from PIL import ImageChops
    small = key_image('42', False, False, icon=None, text_size=8)
    large = key_image('42', False, False, icon=None, text_size=32)
    def bounds(image):
        """Measure painted content against the known solid key background."""
        return ImageChops.difference(image, Image.new('RGB', image.size, '#1f2937')).getbbox()
    a, b = bounds(small), bounds(large)
    assert a is not None and b is not None
    assert b[2] - b[0] > a[2] - a[0]
    assert b[3] - b[1] > a[3] - a[1]
    for icon in (None, 'user', 'arrow-down-tray'):
        for size in (8, 14, 24, 32):
            image = key_image('WWWW Long label\nÄÖÜ 123', False, False, icon=icon, text_size=size)
            box = bounds(image)
            assert box is not None
            assert 4 <= box[0] < box[2] <= 68
            assert 4 <= box[1] < box[3] <= 68
    assert key_image('Home', False, True, icon=None).tobytes() == key_image('Home', False, True, icon='home').tobytes()
    assert key_image('42', True, False, icon=None, text_size=32).tobytes() != large.tobytes()


def test_key_colors_tint_without_mutating_cached_icons_or_uploaded_artwork():
    """Apply independent colors without contaminating cached icons or replacing uploaded pixels."""
    original = key_image('A', False, False, icon='user').tobytes()
    colored = key_image('A', False, False, icon='user', icon_color='#ff0000', text_color='#00ff00', background_color='#0000ff')
    assert colored.getpixel((0, 0)) == (0, 0, 255)
    icon_colors = colored.crop((18, 4, 54, 40)).getcolors(72 * 72)
    text_colors = colored.crop((4, 43, 68, 68)).getcolors(72 * 72)
    assert icon_colors is not None and text_colors is not None
    assert all(isinstance(pixel, tuple) for _, pixel in icon_colors + text_colors)
    assert any(isinstance(pixel, tuple) and pixel[0] > 200 and pixel[1] < 20 for _, pixel in icon_colors)
    assert any(isinstance(pixel, tuple) and pixel[1] > 200 and pixel[0] < 20 for _, pixel in text_colors)
    assert key_image('A', False, False, icon='user').tobytes() == original
    assert key_image('Home', False, True, icon_color='#ff0000', background_color='#000000').tobytes() == key_image('Home', False, True).tobytes()
    png = io.BytesIO()
    artwork = Image.new('RGBA', (72, 72), (0, 0, 0, 0))
    artwork.putpixel((36, 36), (10, 20, 30, 255))
    artwork.save(png, 'PNG')
    custom = key_image('A', False, False, png.getvalue(), icon_color='#ff0000', background_color='#00ff00')
    assert custom.getpixel((36, 36)) == (10, 20, 30)
    assert custom.getpixel((0, 0)) == (0, 255, 0)


def test_long_app_name_shrinks_before_truncating_and_short_label_keeps_size(monkeypatch):
    """Preserve every label character while fitting long names and retaining short-label size."""
    from PIL import ImageDraw
    drawn = []
    original = ImageDraw.ImageDraw.text
    def record(self, xy, text, *args, **kwargs):
        """Observe text and chosen font sizes while delegating to Pillow's real drawing."""
        drawn.append((text, kwargs['font'].size))
        return original(self, xy, text, *args, **kwargs)
    monkeypatch.setattr(ImageDraw.ImageDraw, 'text', record)
    key_image.cache_clear()
    key_image('Label Station', False, False, icon='printer', text_size=32)
    assert ''.join(text for text, _ in drawn).replace(' ', '') == 'LabelStation'
    assert all(8 <= size < 32 for _, size in drawn)
    drawn.clear()
    key_image('42', False, False, icon=None, text_size=32)
    assert drawn == [('42', 32)]
    for label in ('W' * 60, '\n'.join(['Ä'] * 30), 'A very long application name that must remain complete'):
        drawn.clear()
        rendered = key_image(label, False, False, icon='printer', text_size=32)
        assert ''.join(text for text, _ in drawn).replace(' ', '') == label.replace(' ', '').replace('\n', '')
        assert rendered.size == (72, 72)
        assert all('…' not in text for text, _ in drawn)


def test_fractional_font_metrics_render_at_minimum_size_and_recover(monkeypatch):
    """Round fractional layout dimensions and remain usable after invalid renderer requests."""
    from PIL import ImageFont
    original = ImageFont.FreeTypeFont.getbbox

    def fractional_bbox(self, *args, **kwargs):
        """Simulate a tall fractional glyph metric that requires integer image dimensions."""
        left, top, right, bottom = original(self, *args, **kwargs)
        return left, top, right, bottom + 10.5

    key_image.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr(ImageFont.FreeTypeFont, 'getbbox', fractional_bbox)
        for label in ('', 'W' * 60, '\n'.join(['Ä'] * 30)):
            assert key_image(label, False, False, icon=None, text_size=8).size == (72, 72)
    key_image.cache_clear()
    for invalid_size in (7, 33, True, 8.5):
        with pytest.raises(ValueError, match='invalid_text_size'):
            key_image('Invalid', False, False, text_size=invalid_size)
    assert key_image('Recovered', False, False, icon=None, text_size=8).size == (72, 72)
