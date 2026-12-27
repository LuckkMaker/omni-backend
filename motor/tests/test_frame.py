"""Frame/CRC/parser contract vectors and resynchronisation tests."""

from __future__ import annotations

import struct

import pytest

from omni_motor.protocol import (
    Flags,
    FrameParser,
    ProtocolError,
    crc16_ccitt_false,
    decode_frame,
    decode_status,
    encode_frame,
    parse_response,
    split_response,
)
from omni_motor.protocol.messages import build_get_info, build_ping, build_set_mode
from omni_motor.protocol.constants import Mode, MsgId


def test_crc16_ccitt_false_reference_vector() -> None:
    assert crc16_ccitt_false(b"123456789") == 0x29B1


def test_contract_request_vectors() -> None:
    assert build_ping(1).encode() == bytes.fromhex(
        "4F 4D 01 00 01 00 01 00 00 00 F9 45"
    )
    assert build_get_info(2).encode() == bytes.fromhex(
        "4F 4D 01 00 02 00 02 00 00 00 C5 10"
    )
    assert build_set_mode(3, Mode.CURRENT).encode() == bytes.fromhex(
        "4F 4D 01 00 03 00 04 00 01 00 02 A7 B5"
    )


def test_contract_set_mode_ack_vector() -> None:
    # Contract §1 ACK vector: 14-byte frame (header len=2, result=0).
    raw = bytes.fromhex("4F 4D 01 01 03 00 04 00 02 00 00 00 E3 46")
    frame = decode_frame(raw)
    assert frame.flags == int(Flags.RESPONSE)
    assert frame.seq == 3
    assert frame.msg_id == int(MsgId.SET_MODE)
    assert parse_response(frame) == (0, b"")
    assert encode_frame(0x01, 3, 0x0004, b"\x00\x00") == raw


GET_STATUS_EXAMPLE_HEX = """
4F 4D 01 01 04 00 03 00 3E 00 00 00 02 02 01 00 00 00 00 00 00 00 00 00 00
00 00 00 8F C2 F5 3C 00 00 00 00 8F C2 F5 3C 00 00 00 00 00 00 00 00 5C 8F
3A 41 00 00 00 00 00 00 A8 41 00 00 00 00 00 00 00 00 85 EB 91 3E 51 16
"""


def test_contract_get_status_example() -> None:
    raw = bytes.fromhex(GET_STATUS_EXAMPLE_HEX)
    frame = decode_frame(raw)
    assert frame.flags == int(Flags.RESPONSE)
    assert frame.seq == 4
    assert frame.msg_id == int(MsgId.GET_STATUS)
    result, data = parse_response(frame)
    assert result == 0
    status = decode_status(data)
    assert status.mode == 2
    assert status.state == 2
    assert status.calibrated == 1
    assert status.faults == 0
    assert status.iq == pytest.approx(0.03, abs=1e-6)
    assert status.iq_ref == pytest.approx(0.03, abs=1e-6)
    assert status.vbus_v == pytest.approx(11.66, abs=1e-5)
    assert status.driver_c == pytest.approx(21.0, abs=1e-5)
    assert status.vq == pytest.approx(0.285, abs=1e-4)
    assert status.encode() == data


def test_decode_frame_rejects_bad_input() -> None:
    with pytest.raises(ProtocolError):
        decode_frame(b"")
    with pytest.raises(ProtocolError):
        decode_frame(b"XX" + bytes(10))
    good = build_ping(1).encode()
    bad_crc = good[:-1] + bytes([good[-1] ^ 0xFF])
    with pytest.raises(ProtocolError):
        decode_frame(bad_crc)
    with pytest.raises(ProtocolError):
        encode_frame(0, 1, 1, b"\x00" * 257)


def test_parser_byte_by_byte_and_coalesced() -> None:
    first = build_ping(1).encode()
    second = build_get_info(2).encode()
    third = build_set_mode(3, Mode.CURRENT).encode()
    parser = FrameParser()
    frames = []
    for byte in first:
        frames.extend(parser.feed(bytes([byte])))
    assert len(frames) == 1
    assert frames[0] == build_ping(1)
    frames = parser.feed(second + third)
    assert frames == [build_get_info(2), build_set_mode(3, Mode.CURRENT)]
    assert parser.frames_parsed == 3
    assert parser.buffered_bytes == 0


def test_parser_resyncs_after_crc_error_and_garbage() -> None:
    valid = build_set_mode(3, Mode.CURRENT).encode()
    corrupted = bytearray(build_ping(1).encode())
    corrupted[-1] ^= 0x55
    parser = FrameParser()
    frames = parser.feed(b"\xAA\x55OM\x00" + bytes(corrupted) + valid)
    assert frames == [build_set_mode(3, Mode.CURRENT)]
    assert parser.crc_errors == 1
    assert parser.discarded_bytes > 0


def test_parser_split_magic_and_length_error() -> None:
    valid = build_ping(7).encode()
    parser = FrameParser()
    assert parser.feed(b"\x01O") == []
    frames = parser.feed(valid[1:])
    assert frames == [build_ping(7)]
    # A fake header claiming a payload length larger than 256 must not stall.
    bad = struct.pack("<HBBHHH", 0x4D4F, 1, 0, 9, 1, 257)
    parser2 = FrameParser()
    frames2 = parser2.feed(bad + valid)
    assert frames2 == [build_ping(7)]
    assert parser2.length_errors >= 1


def test_split_response_requires_result() -> None:
    assert split_response(b"\x00\x00abc") == (0, b"abc")
    assert split_response(b"\x9f\xff") == (-97, b"")
    with pytest.raises(ProtocolError):
        split_response(b"\x00")
