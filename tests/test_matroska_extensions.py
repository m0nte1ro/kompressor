"""Binary EBML tests: opaque HDR/DV extension bytes must survive remux.

These small structural fixtures are not valid Dolby Vision playback samples;
they prove that the audit catches loss/change of the binary fields and their
association with individual video blocks, including dual video tracks.
"""
from pathlib import Path
import struct
import pytest

from app.services.errors import Conflict
from app.workers.matroska_extensions import inspect_extensions, extension_errors


def element(eid, data, *, unknown=False):
    key = eid.to_bytes((eid.bit_length() + 7) // 8, "big")
    for n in range(1, 9):
        if len(data) < (1 << (7 * n)) - 1:
            size = ((1 << (7 * n)) | len(data)).to_bytes(n, "big")
            break
    return key + (b"\xff" if unknown else size) + data


def integer(eid, value):
    return element(eid, value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big"))


def mapping(fourcc, data, value=2):
    return element(0x41E4, integer(0x41F0, value)
                   + integer(0x41E7, int.from_bytes(fourcc, "big"))
                   + element(0x41ED, data))


def track(number, uid, *, config=b"\x01\x00\x0e\x2f\x10", hdr=True, luminance=1000., extra=True):
    video = b""
    if hdr:
        video = element(0xE0, element(0x55B0,
                        integer(0x55BA, 16) + integer(0x55BB, 9)
                        + element(0x55D0, element(0x55D9, struct.pack(">d", luminance)))))
    return element(0xAE, integer(0xD7, number) + integer(0x73C5, uid)
                   + (mapping(b"dvcC", config) + mapping(b"hvcE", b"enhancement configuration", 3)
                      if extra else b"") + video)


def block(number, payload=b"same HEVC base layer", *, add=None):
    value = bytes([0x80 | number]) + b"\x00\x00\x00" + payload
    if add is None:
        return element(0xA3, value)
    return element(0xA0, element(0xA1, value) + element(0x75A1,
                   element(0xA6, integer(0xEE, 3) + element(0xA5, add))))


def write_mkv(path, *, number=1, config=b"\x01\x00\x0e\x2f\x10",
              add=b"opaque FEL/RPU payload", luminance=1000., remove_subtitle=False,
              move_addition=False, change_base=False, unknown=False, omit_mapping=False):
    tracks = track(number, 101, config=config, luminance=luminance, extra=not omit_mapping)
    tracks += track(number+1, 102, hdr=False, extra=False)  # second video / enhancement track
    if not remove_subtitle:
        tracks += track(number+2, 103, hdr=False, extra=False)
    first = block(number, b"changed base layer" if change_base else b"same HEVC base layer",
                  add=add if not move_addition else None)
    second = block(number, add=add if move_addition else None)
    cluster = first + block(number+1, b"separate enhancement track") + second
    if not remove_subtitle:
        cluster += block(number+2, b"subtitle")
    payload = element(0x1654AE6B, tracks) + element(0x1F43B675, cluster, unknown=unknown)
    payload += element(0x1F43B675, block(number, b"next frame"))
    path.write_bytes(element(0x1A45DFA3, b"") + element(0x18538067, payload, unknown=unknown))
    return inspect_extensions(path)


def test_extension_audit_accepts_renumbering_subtitle_removal_and_unknown_sizes(tmp_path):
    source = write_mkv(tmp_path / "source.mkv", unknown=True)
    output = write_mkv(tmp_path / "output.mkv", number=4, remove_subtitle=True)
    assert source[101].additions_count == 1
    assert len(source[101].mappings) == 2
    assert not extension_errors(source, output, [101, 102])


@pytest.mark.parametrize("change,expected", [
    ({"config": b"changed profile configuration"}, "mapping changed"),
    ({"omit_mapping": True}, "mapping changed"),
    ({"add": b"different enhancement payload"}, "BlockAdditional"),
    ({"add": None}, "BlockAdditional"),
    ({"move_addition": True}, "BlockAdditional"),
    ({"change_base": True}, "BlockAdditional"),
    ({"luminance": 4000.}, "mastering metadata changed"),
])
def test_extension_audit_rejects_lost_or_changed_hdr_dv_fields(tmp_path, change, expected):
    source = write_mkv(tmp_path / "source.mkv")
    output = write_mkv(tmp_path / "output.mkv", remove_subtitle=True, **change)
    assert expected in " ".join(extension_errors(source, output, [101, 102]))


def test_extension_audit_rejects_missing_second_video_track(tmp_path):
    source = write_mkv(tmp_path / "source.mkv")
    output = write_mkv(tmp_path / "output.mkv", remove_subtitle=True)
    output.pop(102)
    assert "TrackUID" in " ".join(extension_errors(source, output, [101, 102]))


def test_extension_audit_rejects_truncation_and_honours_cancel(tmp_path):
    path = tmp_path / "source.mkv"
    write_mkv(path)
    def cancel():
        raise RuntimeError("cancelled")
    with pytest.raises(RuntimeError, match="cancelled"):
        inspect_extensions(path, cancel)
    path.write_bytes(path.read_bytes()[:-3])
    with pytest.raises(Conflict, match="Matroska extension validation"):
        inspect_extensions(path)
