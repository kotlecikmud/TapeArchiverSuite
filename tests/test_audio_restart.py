"""Playing pauses the listener and reloads audio.  python tests/test_audio_restart.py"""
import os
import sys
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PySide6.QtWidgets import QApplication

from tapearch.gui.main_window import MainWindow

if __name__ == "__main__":
    calls = []
    sys.modules["sounddevice"] = types.SimpleNamespace(
        _terminate=lambda: calls.append("off"), _initialize=lambda: calls.append("on"))
    player = types.SimpleNamespace(stream=None)
    window = types.SimpleNamespace(
        maps=types.SimpleNamespace(player=player, reader=None),
        encode=types.SimpleNamespace(player=types.SimpleNamespace(stream=None)),
        decode=types.SimpleNamespace(pause=lambda: calls.append("pause")))
    window.writing = lambda: MainWindow.writing(window)
    MainWindow.reset_audio(window)
    assert calls == ["pause", "off", "on"], calls
    player.stream = object()        # something is playing: listen off, no reload
    assert window.writing()
    MainWindow.reset_audio(window)
    assert calls == ["pause", "off", "on", "pause"], calls

    app = QApplication([])
    from tapearch.gui.decode_tab import DecodeTab
    from tapearch.tapemap import TapeLibrary
    import tempfile
    tab = DecodeTab(TapeLibrary(os.path.join(tempfile.mkdtemp(), "t.json")))
    started = []
    tab.start, tab.always = started.append, True
    tab.writing = lambda: True
    tab.keep_listening()
    assert not started
    tab.writing = lambda: False
    tab.keep_listening()
    assert started == [None]
    print("failures: 0")
