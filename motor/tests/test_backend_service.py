"""M25-3B link service tests against FakeMotorDevice (no HTTP layer)."""

from __future__ import annotations

import time
from collections.abc import Iterator

import pytest

from omni_motor.backend.errors import MotorError
from omni_motor.backend.service import MotorService
from omni_motor.protocol import Fault, Result
from omni_motor.testing.fake_device import FakeMotorDevice
from omni_motor.transport import FakeMotorTransport, PortBusyError, list_fake_ports


class _Harness:
    def __init__(self, *, save_calib: bool = False) -> None:
        self._save_calib = save_calib
        self.transports: list[FakeMotorTransport] = []
        self.events: list[dict] = []
        self.service = MotorService(
            transport_factory=self._factory,
            ports_provider=list_fake_ports,
            transport_mode="fake",
            on_event=self.events.append,
        )

    def _factory(self, _port: str, _baud: int) -> FakeMotorTransport:
        transport = FakeMotorTransport(
            FakeMotorDevice(save_calib=self._save_calib)
        )
        self.transports.append(transport)
        return transport

    @property
    def device(self) -> FakeMotorDevice:
        return self.transports[0].device

    def close(self) -> None:
        self.service.shutdown()


@pytest.fixture
def harness() -> Iterator[_Harness]:
    h = _Harness()
    try:
        yield h
    finally:
        h.close()


def test_connect_identity_status_calibration_and_params(harness: _Harness) -> None:
    service = harness.service
    assert service.list_ports()[0]["device"] == "FAKE"
    snapshot = service.connect("FAKE", 460800)
    assert snapshot["connection"]["connected"] is True
    assert snapshot["connection"]["mode"] == "fake"
    assert snapshot["info"]["proto_major"] == 1
    assert snapshot["info"]["board"] == "irdt_v1.3"
    assert snapshot["info"]["motor"] == "d2208"
    assert snapshot["info"]["capabilities"] == 0x37
    assert snapshot["status"]["mode"] == 0
    assert snapshot["status"]["state"] == 0
    assert snapshot["status"]["calibrated"] == 1
    assert snapshot["calib"]["valid"] == 1
    assert snapshot["calib"]["direction"] == -1
    assert snapshot["telemetry"]["rate_hz"] == 0

    params = service.get_all_params()
    assert len(params) == 22
    by_id = {item["id"]: item for item in params}
    assert by_id[0x0010]["name"] == "SPEED_KP"
    assert by_id[0x0010]["access"] == "RW"
    assert by_id[0x0010]["value"] == pytest.approx(0.075, rel=1e-6)
    assert by_id[0x0001]["access"] == "RO"
    assert by_id[0x0013]["minimum"] == pytest.approx(0.01)
    assert by_id[0x0013]["maximum"] == pytest.approx(0.30)

    assert service.set_param(0x0010, 0.1) == pytest.approx(0.1, rel=1e-6)
    assert service.get_param(0x0010) == pytest.approx(0.1, rel=1e-6)
    with pytest.raises(MotorError) as read_only:
        service.set_param(0x0001, 8.0)
    assert read_only.value.code == int(Result.EPERM)
    with pytest.raises(MotorError) as out_of_range:
        service.set_param(0x0013, 0.5)
    assert out_of_range.value.code == int(Result.ERANGE)
    with pytest.raises(MotorError) as missing:
        service.get_param(0x9999)
    assert missing.value.code == int(Result.ENOENT)
    with pytest.raises(MotorError) as bad_param:
        service.set_param(0x0024, 0.0)
    assert bad_param.value.code == int(Result.ERANGE)  # type: ignore[attr-defined]

    assert any(event["type"] == "log" for event in harness.events)
    assert any(event["type"] == "status" for event in harness.events)
    entries = service.get_logs(500)
    assert any(entry["msg_name"] == "GET_STATUS" for entry in entries)
    assert all(entry["msg_name"] != "TELEMETRY_EVENT" for entry in entries)


def test_connect_busy_maps_to_ebusy() -> None:
    def busy_factory(_port: str, _baud: int) -> FakeMotorTransport:
        raise PortBusyError("COM23 正被 bus (pid 123, serial) 占用")

    service = MotorService(
        transport_factory=busy_factory,
        ports_provider=list_fake_ports,
        transport_mode="serial",
    )
    try:
        with pytest.raises(MotorError) as busy:
            service.connect("COM23", 460800)
        assert busy.value.code == int(Result.EBUSY)
        assert busy.value.http_status == 409
        assert "bus" in busy.value.message
        assert service.connected is False
    finally:
        service.shutdown()


def test_apply_params_stops_on_first_failure() -> None:
    h = _Harness()
    try:
        h.service.connect("FAKE")
        ok = h.service.apply_params([(0x0010, 0.08), (0x0011, 1.5)])
        assert ok["ok"] is True
        assert [item["ok"] for item in ok["results"]] == [True, True]
        assert h.service.get_param(0x0010) == pytest.approx(0.08, rel=1e-6)

        failed = h.service.apply_params([(0x0012, 40.0), (0x0013, 0.9)])
        assert failed["ok"] is False
        assert len(failed["results"]) == 2
        assert failed["results"][0]["ok"] is True
        assert failed["results"][1]["ok"] is False
        assert failed["results"][1]["error"]["code"] == int(Result.ERANGE)
        # The valid first change was applied; the invalid second one was not.
        assert h.service.get_param(0x0012) == pytest.approx(40.0, rel=1e-6)
        assert h.service.get_param(0x0013) == pytest.approx(0.25, rel=1e-6)
    finally:
        h.close()


def test_control_state_machine_keepalive_and_disconnect(harness: _Harness) -> None:
    service = harness.service
    service.connect("FAKE")
    with pytest.raises(MotorError) as missing_target:
        service.set_mode("CURRENT")
    assert missing_target.value.code == int(Result.EPERM)
    with pytest.raises(MotorError) as over_limit:
        service.enable("CURRENT", 0.5)
    assert over_limit.value.code == int(Result.ERANGE)
    assert service.get_status().mode == 0

    status = service.enable("CURRENT", 0.02)
    assert status.mode == 2
    assert status.state == 2
    assert status.iq_ref == pytest.approx(0.02, rel=1e-6)
    status = service.set_target("CURRENT", 0.03)
    assert status.iq_ref == pytest.approx(0.03, rel=1e-6)
    with pytest.raises(MotorError) as wrong_mode:
        service.set_target("SPEED", 1.0)
    assert wrong_mode.value.code == int(Result.EINVAL)
    with pytest.raises(MotorError) as switch_while_run:
        service.set_mode("SPEED")
    assert switch_while_run.value.code == int(Result.EPERM)

    # Firmware link timeout is 500 ms; backend must keep the link alive.
    time.sleep(0.65)
    status = service.get_status()
    assert status.mode == 2
    assert status.state == 2
    diagnostics = service.diagnostics()
    assert diagnostics["ack_count"] > 0
    assert diagnostics["requests_tx"] > 0

    status = service.stop()
    assert status.mode == 0
    assert status.iq_ref == 0.0
    assert service.enable("CURRENT", 0.02).mode == 2
    assert harness.device.mode == 2
    service.disconnect()
    assert service.connected is False
    assert harness.device.mode == 0  # disconnect sends STOP
    with pytest.raises(MotorError) as disconnected:
        service.get_status()
    assert disconnected.value.code == int(Result.ENODEV)
    with pytest.raises(MotorError) as not_connected:
        service.enable("CURRENT", 0.02)
    assert not_connected.value.code == int(Result.ENODEV)
    # A new connection can be opened after disconnect.
    snapshot = service.connect("FAKE", 460800)
    assert snapshot["connection"]["connected"] is True
    service.disconnect()
    assert service.connected is False


def test_binary_telemetry_events_and_disable(harness: _Harness) -> None:
    service = harness.service
    service.connect("FAKE")
    harness.events.clear()
    config = service.set_telemetry(50, 0xFFFF)
    assert config == {"rate_hz": 50, "mask": 0xFFFF, "format": 0}
    time.sleep(0.28)
    telemetry = [
        event["frame"]
        for event in harness.events
        if event["type"] == "telemetry"
    ]
    assert len(telemetry) >= 5
    for frame in telemetry:
        assert frame["mask"] == 0xFFFF
        assert len(frame["values"]) == 16
        assert frame["values"][11] == pytest.approx(11.66, abs=1e-5)

    with pytest.raises(MotorError) as budget:
        service.set_telemetry(500, 0xFFFF)
    assert budget.value.code == int(Result.ERANGE)
    # Old 50 Hz config must still be in effect after a rejected request.
    assert service.snapshot()["telemetry"]["rate_hz"] == 50
    assert service.set_telemetry(0, 0)["rate_hz"] == 0
    time.sleep(0.05)
    harness.events.clear()
    time.sleep(0.16)
    assert not [
        event for event in harness.events if event["type"] == "telemetry"
    ]

    entries = service.get_logs(500)
    assert any(
        entry["direction"] == "RX" and entry["msg_name"] == "SET_TELEMETRY"
        for entry in entries
    )
    assert all(entry["msg_name"] != "TELEMETRY_EVENT" for entry in entries)


def test_fault_clear_and_calibration_capability() -> None:
    h = _Harness()
    try:
        service = h.service
        service.connect("FAKE")
        with pytest.raises(MotorError) as unsupported:
            service.calibration_save()
        assert unsupported.value.code == int(Result.ENOTSUP)
        h.device.inject_fault(int(Fault.OVERCURRENT))
        status = service.get_status()
        assert status.state == 5
        assert status.faults == int(Fault.OVERCURRENT)
        with pytest.raises(MotorError) as blocked:
            service.set_mode("CURRENT")
        assert blocked.value.code == int(Result.EPERM)
        h.device.fault_clear_safe = False
        with pytest.raises(MotorError) as unsafe:
            service.clear_fault()
        assert unsafe.value.code == int(Result.EBUSY)
        h.device.fault_clear_safe = True
        status = service.clear_fault()
        assert status.mode == 0
        assert status.state == 0
        assert status.faults == 0

        savable = _Harness(save_calib=True)
        try:
            savable.service.connect("FAKE")
            assert (
                savable.service.snapshot()["info"]["capabilities"] & 0x08
            ) == 0x08
            savable.service.calibration_save()
            savable.service.enable("CURRENT", 0.02)
            with pytest.raises(MotorError) as run_save:
                savable.service.calibration_save()
            assert run_save.value.code == int(Result.EPERM)
        finally:
            savable.close()
    finally:
        h.close()
