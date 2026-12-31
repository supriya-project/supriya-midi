import os
import platform
import subprocess
import sys
import textwrap
from typing import Any
from unittest import mock

import pytest

from supriya_midi import MidiIn, MidiOut, RtMidiAPI, RtMidiError, RtMidiErrorType

from .conftest import TESTED_APIS


def test_MidiIn_default_error_callback(midi_in: MidiIn) -> None:
    with pytest.raises(RtMidiError):
        midi_in.open_port(midi_in.get_port_count() + 1)


def test_MidiOut_default_error_callback(midi_out: MidiOut) -> None:
    with pytest.raises(RtMidiError):
        midi_out.open_port(midi_out.get_port_count() + 1)


@pytest.mark.parametrize("data", [None, 42, "foo bar"])
def test_MidiIn_set_error_callback(midi_in: MidiIn, data: Any) -> None:
    error_callback = mock.Mock()
    midi_in.set_error_callback(error_callback, data=data)
    midi_in.open_port(midi_in.get_port_count() + 1)
    expected_error_type = (
        RtMidiErrorType.NO_DEVICES_FOUND
        if os.environ.get("CI")
        else RtMidiErrorType.INVALID_PARAMETER
    )
    assert error_callback.mock_calls == [
        mock.call(
            expected_error_type,
            mock.ANY,
            data,
        )
    ]


@pytest.mark.parametrize("data", [None, 42, "foo bar"])
def test_MidiOut_set_error_callback(midi_out: MidiOut, data: Any) -> None:
    error_callback = mock.Mock()
    midi_out.set_error_callback(error_callback, data=data)
    midi_out.open_port(midi_out.get_port_count() + 1)
    expected_error_type = (
        RtMidiErrorType.NO_DEVICES_FOUND
        if os.environ.get("CI") and platform.system() == "Darwin"
        else RtMidiErrorType.INVALID_PARAMETER
    )
    assert error_callback.mock_calls == [
        mock.call(
            expected_error_type,
            mock.ANY,
            data,
        )
    ]


def test_MidiIn_cancel_error_callback(midi_in: MidiIn) -> None:
    error_callback = mock.Mock()
    midi_in.set_error_callback(error_callback)
    midi_in.cancel_error_callback()
    with pytest.raises(RtMidiError):
        midi_in.open_port(midi_in.get_port_count() + 1)
    assert error_callback.mock_calls == []


def test_MidiOut_cancel_error_callback(midi_out: MidiOut) -> None:
    error_callback = mock.Mock()
    midi_out.set_error_callback(error_callback)
    midi_out.cancel_error_callback()
    with pytest.raises(RtMidiError):
        midi_out.open_port(midi_out.get_port_count() + 1)
    assert error_callback.mock_calls == []


def test_MidiIn_default_error_callback_raises_every_time(midi_in: MidiIn) -> None:
    for _ in range(3):
        with pytest.raises(RtMidiError):
            midi_in.open_port(midi_in.get_port_count() + 1)
        assert not midi_in.is_port_open


def test_MidiOut_default_error_callback_raises_every_time(midi_out: MidiOut) -> None:
    for _ in range(3):
        with pytest.raises(RtMidiError):
            midi_out.open_port(midi_out.get_port_count() + 1)
        assert not midi_out.is_port_open


@pytest.mark.skipif(
    RtMidiAPI.LINUX_ALSA not in TESTED_APIS, reason="Only ALSA reports overruns."
)
def test_error_callback_raising_on_input_thread() -> None:
    """
    An exception raised on RtMidi's own thread is reported, not fatal.
    """
    script = """
        import sys
        import threading
        from supriya_midi import MidiIn, MidiOut, RtMidiAPI

        reported = threading.Event()

        def unraisablehook(unraisable):
            print(unraisable.exc_value)
            reported.set()

        sys.unraisablehook = unraisablehook
        name = "RtMidi Overrun"
        midi_in = MidiIn(RtMidiAPI.LINUX_ALSA, name)
        # The input thread waits here, so the messages after the first pile up.
        midi_in.set_callback(lambda message, timestamp, data: reported.wait(0.1))
        midi_in.open_virtual_port("in")
        midi_out = MidiOut(RtMidiAPI.LINUX_ALSA)
        ports = midi_out.get_ports()
        midi_out.open_port(next(i for i, port in enumerate(ports) if name in port))
        midi_out.set_error_callback(lambda *args: None)
        for _ in range(10_000):
            midi_out.send_message([0x90, 60, 1])
        assert reported.wait(10)
        midi_in.cancel_callback()
        print("still running")
    """
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "overrun" in result.stdout
    assert "still running" in result.stdout
