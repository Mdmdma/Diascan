"""Tests for the Arduino-autodetect path (VID filter + PING probe)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from diascan.transport import (
    KNOWN_USB_VIDS,
    ArduinoCandidate,
    autodetect_arduino,
    list_arduino_ports,
)


def _fake_port(device, *, vid=None, pid=None, product=None,
               description="n/a", manufacturer=None):
    """Build a stand-in for serial.tools.list_ports.ListPortInfo."""
    return SimpleNamespace(
        device=device,
        vid=vid, pid=pid,
        product=product,
        description=description,
        manufacturer=manufacturer,
    )


@pytest.fixture
def fake_comports(monkeypatch):
    """Replace list_ports.comports() with a programmable fake."""
    ports: list = []

    def install(new_ports):
        ports[:] = new_ports

    def fake():
        return list(ports)

    from serial.tools import list_ports
    monkeypatch.setattr(list_ports, "comports", fake)
    return install


def test_list_arduino_ports_filters_motherboard_fakes(fake_comports):
    """The /dev/ttyS* entries on a real Linux box have no VID; reject them."""
    fake_comports([
        _fake_port("/dev/ttyS0"),
        _fake_port("/dev/ttyS1"),
        _fake_port("/dev/ttyACM0", vid=0x2341, pid=0x0043,
                   product="Arduino Uno",
                   manufacturer="Arduino (www.arduino.cc)"),
    ])
    found = list_arduino_ports()
    assert len(found) == 1
    assert found[0].device == "/dev/ttyACM0"
    assert "Arduino Uno" in found[0].label


def test_list_arduino_ports_recognises_clones(fake_comports):
    """CH340 / FTDI / CP210x clones should also pass the VID filter."""
    fake_comports([
        _fake_port("/dev/ttyUSB0", vid=0x1A86, pid=0x7523,
                   description="USB Serial"),
        _fake_port("/dev/ttyUSB1", vid=0x0403, pid=0x6001,
                   product="FT232R USB UART"),
        _fake_port("/dev/ttyUSB2", vid=0x10C4, pid=0xEA60,
                   product="CP2102 USB to UART Bridge Controller"),
    ])
    devices = sorted(c.device for c in list_arduino_ports())
    assert devices == ["/dev/ttyUSB0", "/dev/ttyUSB1", "/dev/ttyUSB2"]


def test_list_arduino_ports_rejects_unknown_vid(fake_comports):
    """A random USB-serial device (e.g. a 3D printer's STM32) is not ours."""
    fake_comports([
        _fake_port("/dev/ttyACM0", vid=0x0483, pid=0x5740,
                   product="STM32 Virtual COM Port"),
    ])
    assert list_arduino_ports() == []


def test_known_vids_includes_arduino_official():
    assert 0x2341 in KNOWN_USB_VIDS
    assert 0x2A03 in KNOWN_USB_VIDS


@pytest.mark.asyncio
async def test_autodetect_returns_none_when_no_candidates(fake_comports):
    fake_comports([_fake_port("/dev/ttyS0")])  # only motherboard fake
    assert await autodetect_arduino() is None


@pytest.mark.asyncio
async def test_autodetect_single_candidate_without_probe(fake_comports):
    """probe=False is the fast path used on page load: trust the VID
    filter when there's exactly one candidate."""
    fake_comports([
        _fake_port("/dev/ttyACM0", vid=0x2341, pid=0x0043,
                   product="Arduino Uno"),
    ])
    found = await autodetect_arduino(probe=False)
    assert isinstance(found, ArduinoCandidate)
    assert found.device == "/dev/ttyACM0"


@pytest.mark.asyncio
async def test_autodetect_probes_when_multiple_candidates(
    fake_comports, monkeypatch,
):
    """With two candidates, PING-probe each. The first that answers wins."""
    fake_comports([
        _fake_port("/dev/ttyACM0", vid=0x2341, pid=0x0043),
        _fake_port("/dev/ttyACM1", vid=0x1A86, pid=0x7523),
    ])
    probed: list[str] = []

    async def fake_probe(device, **_kwargs):
        probed.append(device)
        return device == "/dev/ttyACM1"  # second port hosts our firmware

    monkeypatch.setattr(
        "diascan.transport.probe_port", fake_probe,
    )
    found = await autodetect_arduino()
    assert found is not None
    assert found.device == "/dev/ttyACM1"
    # Probed in deterministic order until first hit.
    assert probed[0] == "/dev/ttyACM0"


@pytest.mark.asyncio
async def test_autodetect_returns_none_when_no_probe_answers(
    fake_comports, monkeypatch,
):
    fake_comports([
        _fake_port("/dev/ttyACM0", vid=0x2341, pid=0x0043),
        _fake_port("/dev/ttyACM1", vid=0x1A86, pid=0x7523),
    ])

    async def fake_probe(device, **_kwargs):
        return False

    monkeypatch.setattr("diascan.transport.probe_port", fake_probe)
    assert await autodetect_arduino() is None
