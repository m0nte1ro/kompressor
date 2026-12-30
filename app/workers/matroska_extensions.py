"""Inspect Matroska HDR headers and opaque BlockAdditional payloads without decoding.

FFmpeg streamhash covers packet payload, but not Matroska BlockAdditionMapping
(dvcC/dvvC and other codec extensions) or necessarily opaque BlockAdditional
bytes. Audit those separately by stable TrackUID, not renumbered track number.
See https://www.matroska.org/technical/elements.html and
https://www.matroska.org/technical/block_additional_mappings.html.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
import math
import struct
from typing import BinaryIO

from app.services.errors import Conflict

SEGMENT = 0x18538067
TRACKS = 0x1654AE6B
CLUSTER = 0x1F43B675
TRACK_ENTRY = 0xAE
BLOCK_GROUP = 0xA0
SIMPLE_BLOCK = 0xA3
BLOCK = 0xA1
BLOCK_ADDITIONS = 0x75A1
BLOCK_MORE = 0xA6
MAPPING = 0x41E4
COLOUR = 0x55B0
MASTERING = 0x55D0
# Segment-level elements can terminate an unknown-size Cluster.
LEVEL_ONE = {0x114D9B74, 0x1549A966, TRACKS, CLUSTER, 0x1C53BB6B,
             0x1941A469, 0x1043A770, 0x1254C367, SEGMENT, 0x1A45DFA3}
GLOBAL = {0xEC, 0xBF}  # Void / CRC-32: not semantic metadata.
COLOUR_DEFAULTS = {0x55B1: 2, 0x55B2: 0, 0x55B7: 0, 0x55B8: 0,
                   0x55B9: 0, 0x55BA: 2, 0x55BB: 2}


def _invalid(message: str) -> Conflict:
    return Conflict("Matroska extension validation: " + message)


def _read(f: BinaryIO, size: int, end: int) -> bytes:
    if size < 0 or f.tell() + size > end:
        raise _invalid("element exceeds its parent.")
    data = f.read(size)
    if len(data) != size:
        raise _invalid("truncated element.")
    return data


def _vint(f: BinaryIO, end: int, *, identifier: bool = False) -> tuple[int, bool]:
    first = _read(f, 1, end)[0]
    if first == 0:
        raise _invalid("invalid EBML variable-length integer.")
    width = 9 - first.bit_length()
    if identifier and width > 4:
        raise _invalid("invalid EBML element ID.")
    tail = _read(f, width - 1, end)
    value = int.from_bytes(bytes([first if identifier else first & (0xFF >> width)]) + tail, "big")
    return value, not identifier and value == (1 << (7 * width)) - 1


@dataclass(frozen=True)
class Element:
    id: int
    start: int
    end: int
    unknown: bool = False


def _element(f: BinaryIO, end: int) -> Element:
    eid, _ = _vint(f, end, identifier=True)
    size, unknown = _vint(f, end)
    start = f.tell()
    if not unknown and start + size > end:
        raise _invalid("element size exceeds its parent.")
    return Element(eid, start, end if unknown else start + size, unknown)


def _children(f: BinaryIO, end: int):
    while f.tell() < end:
        elem = _element(f, end)
        if elem.unknown:
            raise _invalid("unexpected unknown-sized nested element.")
        yield elem
        f.seek(elem.end)


def _uint(f: BinaryIO, elem: Element) -> int:
    size = elem.end - elem.start
    if size > 8:
        raise _invalid("oversized integer.")
    return int.from_bytes(_read(f, size, elem.end), "big")


def _digest(f: BinaryIO, end: int, check: Callable[[], None]) -> str:
    digest = sha256()
    while f.tell() < end:
        check()
        digest.update(_read(f, min(1024 * 1024, end - f.tell()), end))
    return digest.hexdigest()


def _mapping(f: BinaryIO, end: int, check: Callable[[], None]) -> tuple:
    # Normalize integer encodings and child order; binary configuration is exact.
    fields = {}
    for elem in _children(f, end):
        if elem.id in GLOBAL or elem.id == 0x41A4:  # human-readable mapping name
            continue
        if elem.id in fields:
            raise _invalid("duplicate block addition mapping field.")
        fields[elem.id] = (_uint(f, elem) if elem.id in (0x41F0, 0x41E7)
                           else _digest(f, elem.end, check))
    fields.setdefault(0x41E7, 0)
    return tuple(sorted(fields.items()))


def _colour(f: BinaryIO, end: int, check: Callable[[], None], *, mastering=False) -> dict:
    values = {}
    for elem in _children(f, end):
        if elem.id in GLOBAL:
            continue
        if elem.id in values:
            raise _invalid("duplicate colour metadata field.")
        if elem.id == MASTERING and not mastering:
            values[elem.id] = _colour(f, elem.end, check, mastering=True)
        elif mastering and 0x55D1 <= elem.id <= 0x55DA:
            width = elem.end - elem.start
            if width not in (0, 4, 8):
                raise _invalid("invalid mastering metadata float.")
            value = struct.unpack(">f" if width == 4 else ">d",
                                  _read(f, width, elem.end))[0] if width else 0.0
            if not math.isfinite(value):
                raise _invalid("invalid mastering metadata value.")
            values[elem.id] = value
        elif not mastering and 0x55B1 <= elem.id <= 0x55BD:
            value = _uint(f, elem)
            if value != COLOUR_DEFAULTS.get(elem.id):
                values[elem.id] = value
        else:
            values[elem.id] = _digest(f, elem.end, check)
    return values


@dataclass
class TrackAudit:
    number: int
    uid: int
    mappings: tuple = ()
    colour: dict = field(default_factory=dict)
    # Digest a sequence of (block ordinal, packet bytes, additions).
    additions_count: int = 0
    additions_hash: str = ""


def _track(f: BinaryIO, end: int, check: Callable[[], None]) -> TrackAudit:
    number = uid = None
    mappings = []
    colour = {}
    for elem in _children(f, end):
        if elem.id == 0xD7:
            number = _uint(f, elem)
        elif elem.id == 0x73C5:
            uid = _uint(f, elem)
        elif elem.id == MAPPING:
            mappings.append(_mapping(f, elem.end, check))
        elif elem.id == 0xE0:  # Video
            for child in _children(f, elem.end):
                if child.id == COLOUR:
                    colour = _colour(f, child.end, check)
    if not number or not uid:
        raise _invalid("missing TrackNumber or TrackUID.")
    return TrackAudit(number, uid, tuple(sorted(mappings, key=repr)), colour)


def _block(f: BinaryIO, elem: Element) -> tuple[int, int, int]:
    # All-one VINT_DATA is reserved only for EBML Element Data Size, not
    # a Block's TrackNumber (RFC 9559 section 10 / RFC 8794 section 6.2).
    # In particular, 0xFF is track 127. Declared track identity is checked
    # after scanning the Segment, independently of the VINT encoding.
    number, _ = _vint(f, elem.end)
    if not number:
        raise _invalid("invalid block track number.")
    _read(f, 3, elem.end)  # signed relative timecode and flags; may be re-muxed.
    return number, f.tell(), elem.end


def _additions(f: BinaryIO, end: int, check: Callable[[], None]) -> list[tuple[int, str]]:
    result = []
    for more in _children(f, end):
        if more.id != BLOCK_MORE:
            if more.id not in GLOBAL:
                raise _invalid("unknown BlockAdditions field.")
            continue
        add_id, digest = 1, None
        for elem in _children(f, more.end):
            if elem.id == 0xEE:
                add_id = _uint(f, elem)
            elif elem.id == 0xA5:
                if digest is not None:
                    raise _invalid("duplicate BlockAdditional payload.")
                digest = _digest(f, elem.end, check)
            elif elem.id not in GLOBAL:
                raise _invalid("unknown BlockMore field.")
        if not add_id or digest is None or any(i == add_id for i, _ in result):
            raise _invalid("invalid BlockAdditional record.")
        result.append((add_id, digest))
    return sorted(result)


def _cluster(f: BinaryIO, cluster: Element, counts: dict, hashes: dict,
             check: Callable[[], None]) -> None:
    while f.tell() < cluster.end:
        check()
        offset = f.tell()
        elem = _element(f, cluster.end)
        if cluster.unknown and elem.id in LEVEL_ONE:
            f.seek(offset)
            return
        if elem.unknown:
            raise _invalid("unexpected unknown-sized cluster child.")
        block = None
        additions = []
        if elem.id == SIMPLE_BLOCK:
            block = _block(f, elem)
        elif elem.id == BLOCK_GROUP:
            for child in _children(f, elem.end):
                if child.id == BLOCK:
                    if block is not None:
                        raise _invalid("duplicate Block in BlockGroup.")
                    block = _block(f, child)
                elif child.id == BLOCK_ADDITIONS:
                    additions.extend(_additions(f, child.end, check))
            if block is None:
                raise _invalid("missing Block in BlockGroup.")
        if block is not None:
            number, start, end = block
            counts[number] += 1
            if additions:
                f.seek(start)
                packet = _digest(f, end, check)
                # Same bytes on a different frame are not equivalent. Block
                # ordinals are per track, independent of interleaving and cues.
                digest, count = hashes.get(number, (sha256(), 0))
                digest.update(repr((counts[number], packet, sorted(additions))).encode("ascii") + b"\n")
                hashes[number] = digest, count + len(additions)
        f.seek(elem.end)


def inspect_extensions(path: Path, check: Callable[[], None] = lambda: None) -> dict[int, TrackAudit]:
    """Bounded-memory audit of track colour, DV config and every BlockAdditional.

    Cluster payload without additions is skipped, including unselected tracks;
    the caller separately verifies demuxed packet data. Unknown-size Segment and
    Cluster elements are supported. Any malformed/ambiguous audit fails closed.
    """
    tracks = {}
    counts = defaultdict(int)
    hashes = {}
    with path.open("rb") as f:
        end = f.seek(0, 2)
        f.seek(0)
        segment = None
        while f.tell() < end:
            elem = _element(f, end)
            if elem.id == SEGMENT:
                segment = elem
                break
            if elem.unknown:
                raise _invalid("unknown-sized element before Segment.")
            f.seek(elem.end)
        if segment is None:
            raise _invalid("missing Segment.")
        while f.tell() < segment.end:
            check()
            elem = _element(f, segment.end)
            if elem.id == CLUSTER:
                _cluster(f, elem, counts, hashes, check)
                continue
            if elem.unknown:
                raise _invalid("unexpected unknown-sized Segment child.")
            if elem.id == TRACKS:
                for child in _children(f, elem.end):
                    if child.id == TRACK_ENTRY:
                        track = _track(f, child.end, check)
                        if track.number in tracks or any(t.uid == track.uid for t in tracks.values()):
                            raise _invalid("duplicate track identity.")
                        tracks[track.number] = track
            elif elem.id in (SEGMENT, 0x1A45DFA3):
                raise _invalid("multiple Matroska segments are not supported.")
            f.seek(elem.end)
        while f.tell() < end:
            elem = _element(f, end)
            if elem.unknown or elem.id not in GLOBAL:
                raise _invalid("unexpected data after Segment.")
            f.seek(elem.end)
    if not tracks or not set(counts) <= set(tracks):
        raise _invalid("missing track identity for a media block.")
    for number, (digest, count) in hashes.items():
        tracks[number].additions_count = count
        tracks[number].additions_hash = digest.hexdigest()
    return {t.uid: t for t in tracks.values()}


def extension_errors(source: dict[int, TrackAudit], output: dict[int, TrackAudit],
                     retained_uids: list[int]) -> list[str]:
    errors = []
    if len(set(retained_uids)) != len(retained_uids) or set(output) != set(retained_uids):
        return ["Matroska output TrackUID set differs from retained tracks."]
    for uid in retained_uids:
        old, new = source.get(uid), output.get(uid)
        if old is None or new is None:
            errors.append(f"Missing Matroska audit for track UID {uid}.")
            continue
        # A muxer may populate previously omitted container colour fields from
        # unchanged codec signalling. Explicit original fields must survive.
        if any(new.colour.get(k) != v for k, v in old.colour.items()):
            errors.append(f"HDR colour/mastering metadata changed for track UID {uid}.")
        if old.mappings != new.mappings:
            errors.append(f"Dolby Vision/codec block addition mapping changed for track UID {uid}.")
        if (old.additions_count, old.additions_hash) != (new.additions_count, new.additions_hash):
            errors.append(f"Matroska BlockAdditional payload or frame association changed for track UID {uid}.")
    return errors
