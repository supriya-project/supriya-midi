"""
RtMidi waits in some calls: for its input thread, or until a message is out.
Other Python threads, and the callbacks on RtMidi's threads, must run meanwhile.
"""

import subprocess
import sys
import textwrap
import threading
import time

import pytest

from supriya_midi import MidiIn, MidiOut, RtMidiAPI

from .conftest import IN_PORT_NAME


@pytest.mark.parametrize("ending", ["midi_in.close_port()", "del midi_in"])
def test_ending_input_while_callback_waits_for_gil(api: RtMidiAPI, ending: str) -> None:
    if api == RtMidiAPI.WINDOWS_MM:
        pytest.skip(f"API {api} does not support virtual ports.")
    # In a process of its own, since a deadlock can't be interrupted.
    script = f"""
        from supriya_midi import MidiIn, MidiOut, RtMidiAPI

        api = RtMidiAPI({int(api)})
        midi_in = MidiIn(api, "RtMidi GIL")
        midi_in.set_callback(lambda message, timestamp, data: None)
        midi_out = MidiOut(api)
        ports_before = midi_out.get_ports()
        midi_in.open_virtual_port("in")
        ports = midi_out.get_ports()
        midi_out.open_port(next(i for i, p in enumerate(ports) if p not in ports_before))
        for _ in range(1000):
            midi_out.send_message([0x90, 60, 1])
        {ending}
        print("ended")
    """
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        capture_output=True,
        check=False,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "ended" in result.stdout


def test_cancelling_callback_while_it_waits_for_gil(api: RtMidiAPI) -> None:
    if api == RtMidiAPI.WINDOWS_MM:
        pytest.skip(f"API {api} does not support virtual ports.")
    # In a process of its own, since it crashed.
    script = f"""
        import time
        from supriya_midi import MidiIn, MidiOut, RtMidiAPI

        api = RtMidiAPI({int(api)})
        midi_in = MidiIn(api, "RtMidi GIL")
        midi_out = MidiOut(api)
        ports_before = midi_out.get_ports()
        midi_in.open_virtual_port("in")
        ports = midi_out.get_ports()
        midi_out.open_port(next(i for i, p in enumerate(ports) if p not in ports_before))
        for _ in range(300):
            midi_in.set_callback(lambda message, timestamp, data: None, object())
            for _ in range(5):
                midi_out.send_message([0x90, 60, 1])
            midi_in.cancel_callback()
            junk = [bytearray(16) for _ in range(200)]
            time.sleep(0.001)
        print("ended")
    """
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        capture_output=True,
        check=False,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "ended" in result.stdout


def test_other_threads_run_while_sending(
    api: RtMidiAPI, midi_in: MidiIn, midi_out: MidiOut
) -> None:
    if api != RtMidiAPI.UNIX_JACK:
        pytest.skip("Only JACK makes a sender wait without a MIDI device.")
    ports_before = midi_out.get_ports()
    midi_in.open_virtual_port(IN_PORT_NAME)
    ports = midi_out.get_ports()
    midi_out.open_port(next(i for i, p in enumerate(ports) if p not in ports_before))
    longest_send = longest_pause = 0.0
    sending = threading.Event()
    sending.set()

    def watch() -> None:
        nonlocal longest_pause
        last = time.perf_counter()
        while sending.is_set():
            time.sleep(0.0005)
            now = time.perf_counter()
            longest_pause = max(longest_pause, now - last)
            last = now

    thread = threading.Thread(target=watch)
    thread.start()
    sysex = [0xF0, *[1] * 400, 0xF7]
    for _ in range(300):
        start = time.perf_counter()
        midi_out.send_message(sysex)
        longest_send = max(longest_send, time.perf_counter() - start)
    sending.clear()
    thread.join()
    if longest_send < 0.01:
        pytest.skip("JACK took all messages at once.")
    assert longest_pause < longest_send / 2


def test_sending_from_several_threads(api: RtMidiAPI, midi_out: MidiOut) -> None:
    if api == RtMidiAPI.WINDOWS_MM:
        pytest.skip(f"API {api} does not support virtual ports.")
    midi_in = MidiIn(api, "RtMidi Threads", queue_size_limit=10_000)
    midi_in.ignore_types(sysex=False)
    ports_before = midi_out.get_ports()
    midi_in.open_virtual_port(IN_PORT_NAME)
    ports = midi_out.get_ports()
    midi_out.open_port(next(i for i, p in enumerate(ports) if p not in ports_before))
    sysexes = [[0xF0, *[number] * (50 * number), 0xF7] for number in range(1, 6)]
    start = threading.Barrier(len(sysexes), timeout=5)

    def send(sysex: list[int]) -> None:
        for _ in range(50):
            start.wait()
            midi_out.send_message(sysex)

    threads = [
        threading.Thread(target=send, args=(sysex,), daemon=True) for sysex in sysexes
    ]
    for thread in threads:
        thread.start()
    received = []
    deadline = time.monotonic() + 10
    while len(received) < 250 and time.monotonic() < deadline:
        if event := midi_in.get_message():
            received.append(event[0])
        else:
            time.sleep(0.001)
    for thread in threads:
        thread.join(10)
    assert sorted(received) == sorted(sysexes * 50)


def test_changing_callback_while_messages_arrive(api: RtMidiAPI) -> None:
    if api == RtMidiAPI.WINDOWS_MM:
        pytest.skip(f"API {api} does not support virtual ports.")
    # In a process of its own, since a mistake here can crash it.
    script = f"""
        import threading
        import time
        from supriya_midi import MidiIn, MidiOut, RtMidiAPI

        api = RtMidiAPI({int(api)})
        midi_in = MidiIn(api, "RtMidi GIL")
        midi_out = MidiOut(api)
        ports_before = midi_out.get_ports()
        midi_in.open_virtual_port("in")
        ports = midi_out.get_ports()
        midi_out.open_port(next(i for i, p in enumerate(ports) if p not in ports_before))
        end = time.monotonic() + 1.5
        wrong = []

        def send() -> None:
            while time.monotonic() < end:
                for _ in range(20):
                    midi_out.send_message([0x90, 60, 1])
                time.sleep(0.0005)

        def read() -> None:
            while time.monotonic() < end:
                midi_in.get_message()

        threads = [threading.Thread(target=target) for target in (send, read, read)]
        for thread in threads:
            thread.start()
        while time.monotonic() < end:
            token = object()

            def callback(message, timestamp, data, token=token) -> None:
                if data is not token:
                    wrong.append(data)

            midi_in.set_callback(callback, token)
            midi_in.set_error_callback(lambda *args: None, object())
            if token.__hash__() % 3:
                midi_in.cancel_callback()
        for thread in threads:
            thread.join()
        midi_in.close_port()
        assert not wrong
        print("ended")
    """
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        capture_output=True,
        check=False,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "ended" in result.stdout
