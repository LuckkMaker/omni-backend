"""Constants shared by the M25 FOC runtime protocol v1."""

from enum import IntEnum

PROTOCOL_MAGIC = 0x4D4F
PROTOCOL_VERSION = 1
HEADER_SIZE = 10
CRC_SIZE = 2
MAX_PAYLOAD = 256
MAX_FRAME = HEADER_SIZE + MAX_PAYLOAD + CRC_SIZE

FRAME_MAGIC = b"OM"


class Flags(IntEnum):
    """Frame flags (bit0 response, bit1 event)."""

    REQUEST = 0x00
    RESPONSE = 0x01
    EVENT = 0x02


class MsgId(IntEnum):
    """Request/response and event message ids."""

    PING = 0x0001
    GET_INFO = 0x0002
    GET_STATUS = 0x0003
    SET_MODE = 0x0004
    SET_TARGET = 0x0005
    GET_PARAM = 0x0006
    SET_PARAM = 0x0007
    CLEAR_FAULT = 0x0008
    CALIB_GET = 0x0009
    CALIB_SAVE = 0x000A
    SET_TELEMETRY = 0x000B
    TRACE_ARM = 0x0020
    TRACE_READ = 0x0021
    TRACE_ABORT = 0x0022
    TRACE_STATUS = 0x0023
    TELEMETRY_EVENT = 0x0100


class Result(IntEnum):
    """Wire result codes: 0 or negative errno values fixed by the contract."""

    OK = 0
    EPERM = -1
    ENOENT = -2
    EIO = -5
    ENOMEM = -12
    EBUSY = -16
    ENODEV = -19
    EINVAL = -22
    ERANGE = -34
    ENOTSUP = -95


class Mode(IntEnum):
    """Control modes (wire mode values)."""

    STOP = 0
    OPENLOOP = 1
    CURRENT = 2
    SPEED = 3
    POSITION = 4


class RunState(IntEnum):
    """Effective runtime states reported by GET_STATUS."""

    STOP = 0
    ALIGN = 1
    RUN_CURRENT = 2
    RUN_SPEED = 3
    RUN_POSITION = 4
    FAULT = 5


class Capability(IntEnum):
    """GET_INFO capabilities bitmap."""

    CURRENT = 1 << 0
    SPEED = 1 << 1
    POSITION = 1 << 2
    SAVE_CALIB = 1 << 3
    LIVE_TELEMETRY = 1 << 4
    TRACE = 1 << 5
    OPENLOOP = 1 << 6


MODE_CAPABILITY = {
    Mode.CURRENT: Capability.CURRENT,
    Mode.SPEED: Capability.SPEED,
    Mode.POSITION: Capability.POSITION,
}

RUN_STATE_FOR_MODE = {
    Mode.CURRENT: RunState.RUN_CURRENT,
    Mode.SPEED: RunState.RUN_SPEED,
    Mode.POSITION: RunState.RUN_POSITION,
}


class Fault(IntEnum):
    """Latched protection fault bits (applies to status.faults and channel 14)."""

    VBUS_OV = 1 << 0
    VBUS_UV = 1 << 1
    MOTOR_OT = 1 << 2
    DRIVER_OT = 1 << 3
    OVERCURRENT = 1 << 4
    ENCODER = 1 << 5
    ADC_LOST = 1 << 6
    OVERSPEED = 1 << 7
    WATCHDOG = 1 << 8
    ESTOP = 1 << 9
    POSITION = 1 << 10


class TraceState(IntEnum):
    """TRACE_STATUS.state values."""

    IDLE = 0
    ARMED = 1
    CAPTURING = 2
    DONE = 3


TELEMETRY_FORMAT_BINARY = 0
TELEMETRY_FORMAT_JUSTFLOAT = 1
TELEMETRY_RATE_MAX_HZ = 500
JUSTFLOAT_MAX_RATE_HZ = 200
JUSTFLOAT_CHANNELS = 16
JUSTFLOAT_TAIL = b"\x00\x00\x80\x7f"
JUSTFLOAT_FRAME_SIZE = 4 * JUSTFLOAT_CHANNELS + len(JUSTFLOAT_TAIL)
MAX_TELEMETRY_BYTES_PER_S = 35000
CHANNEL_COUNT = 16
CHANNEL_MASK_ALL = (1 << CHANNEL_COUNT) - 1
TRACE_MAX_CHANNELS = 8
TRACE_MAX_PAYLOAD_SAMPLES = 61
TRACE_SAMPLE_PERIOD_MS = 0.05
TRACE_NOMINAL_RATE_HZ = 20000
