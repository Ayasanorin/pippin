#!/usr/bin/env python3
"""Reads the packet dump from PIPPIN_H264_DUMP and rebuilds an Annex B stream.

The dump records what an H.264 offer actually put on the wire, so this exists
to answer three questions before a depacketizer is written: does the host
answer a 123-only offer at all, how does Apple packet H.264 (aggregation,
fragmentation, where the parameter sets ride), and is the result something a
hardware decoder on this machine accepts.

    h264-dump-info.py DUMP [-o out.264] [--max-frames N]

Records are big-endian: timestamp(4) ssrc(4) seq(2) marker(1) length(4)
payload. Every record is payload type 123; the recorder writes no others.
"""

import argparse
import struct
import sys
from collections import Counter

HEADER = struct.Struct(">IIHBI")
START_CODE = b"\x00\x00\x00\x01"

# ITU-T H.264 Table 7-1, plus RFC 6184's packet types and the reserved type a
# Mac reuses for an MP4 sample description.
NAL_IDR = 5
NAL_SPS = 7
NAL_PPS = 8
NAL_SAMPLE_DESCRIPTION = 18
NAL_STAP_A = 24
NAL_FU_A = 28
NAMES = {
    1: "slice", 2: "slice_a", 3: "slice_b", 4: "slice_c", 5: "IDR", 6: "SEI",
    7: "SPS", 8: "PPS", 9: "AUD", 10: "end_of_seq", 11: "end_of_stream",
    12: "filler", 13: "SPS_ext", 18: "sample_description", 19: "code_slice_prefix",
    20: "concealment", 24: "stap_a", 25: "stap_b", 26: "mtap16", 27: "mtap24",
    28: "fu_a", 29: "fu_b",
}
PICTURE_TYPES = (1, 2, 3, 4, 5)


def nal_type(nal):
    return nal[0] & 0x1F


def read_records(path):
    """Yields (ssrc, timestamp, seq, marker, payload) in file order."""
    with open(path, "rb") as fh:
        while True:
            head = fh.read(HEADER.size)
            if len(head) < HEADER.size:
                if head:
                    print("h264-dump-info: short record at the end of the file", file=sys.stderr)
                return
            ts, ssrc, seq, marker, length = HEADER.unpack(head)
            payload = fh.read(length)
            if len(payload) < length:
                print(f"h264-dump-info: truncated payload at seq {seq}", file=sys.stderr)
                return
            yield ssrc, ts, seq, bool(marker), payload


def parameter_sets_in_sample_description(payload):
    """The NAL units of an avcC box (ISO/IEC 14496-15, 5.3.3.1) in `payload`."""
    at = payload.find(b"avcC", 4)
    if at < 4:
        return []
    size = int.from_bytes(payload[at - 4:at], "big")
    end = len(payload) if size < 8 else min(len(payload), at - 4 + size)
    pos = at + 4
    units = []

    def take(count):
        """Reads `count` length-prefixed NAL units; False if the box lies."""
        nonlocal pos
        for _ in range(count):
            if pos + 2 > end:
                return False
            length = int.from_bytes(payload[pos:pos + 2], "big")
            pos += 2
            if length < 1 or pos + length > end:
                return False
            units.append(payload[pos:pos + length])
            pos += length
        return True

    # configurationVersion, profile, compatibility, level, lengthSizeMinusOne.
    pos += 5
    if pos >= end:
        return []
    sps_count = payload[pos] & 0x1F
    pos += 1
    if not take(sps_count) or pos >= end:
        return units
    pps_count = payload[pos]
    pos += 1
    take(pps_count)
    return units


def depacketize(payloads):
    """One access unit's payloads, in sequence order, into NAL units.

    Returns (units, incomplete), where `incomplete` counts a fragment left
    open by a lost packet.
    """
    units, incomplete = [], 0
    fragment = None
    for payload in payloads:
        if not payload:
            continue
        kind = nal_type(payload)
        if kind == NAL_SAMPLE_DESCRIPTION:
            units.extend(parameter_sets_in_sample_description(payload))
        elif kind == NAL_STAP_A:
            pos = 1
            while pos + 2 <= len(payload):
                length = int.from_bytes(payload[pos:pos + 2], "big")
                pos += 2
                if length < 1 or pos + length > len(payload):
                    break
                units.append(payload[pos:pos + length])
                pos += length
        elif kind == NAL_FU_A:
            if len(payload) < 3:
                continue
            header = payload[1]
            start, end, inner = header & 0x80, header & 0x40, header & 0x1F
            if start:
                # The indicator's forbidden and priority bits, the type from FU.
                fragment = bytearray([payload[0] & 0xE0 | inner])
                fragment += payload[2:]
            elif fragment is not None:
                fragment += payload[2:]
            else:
                incomplete += 1
                continue
            if fragment is not None and end:
                units.append(bytes(fragment))
                fragment = None
        elif 1 <= kind <= 23:
            if fragment is None:
                units.append(payload)
    if fragment is not None:
        incomplete += 1
    return units, incomplete


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("dump")
    ap.add_argument("-o", "--annexb", help="write the rebuilt stream here")
    ap.add_argument("--max-frames", type=int, default=400,
                    help="pictures to write, 0 for all (default 400)")
    args = ap.parse_args()

    records = list(read_records(args.dump))
    if not records:
        print(f"{args.dump}: nothing recorded. A 123-only offer was answered with "
              "HEVC, so the host ignored it; look in the session log for "
              '"the host answered with payload type".')
        return 1

    # An access unit is one RTP timestamp on one SSRC.
    aus = {}
    for ssrc, ts, seq, marker, payload in records:
        aus.setdefault((ssrc, ts), []).append((seq, marker, payload))

    packet_types, unit_types, written = Counter(), Counter(), 0
    keyframes, pictures, without_picture, spoiled, lost_fragments = 0, 0, 0, 0, 0
    out = bytearray() if args.annexb else None
    gaps = 0

    for (ssrc, ts), packets in aus.items():
        anchor = packets[0][0]
        packets.sort(key=lambda p: (p[0] - anchor) & 0xFFFF)
        for seq, _marker, payload in packets:
            if payload:
                packet_types[nal_type(payload)] += 1
        units, incomplete = depacketize([p for _s, _m, p in packets])
        lost_fragments += incomplete
        for unit in units:
            unit_types[nal_type(unit)] += 1
        has_picture = any(nal_type(u) in PICTURE_TYPES for u in units)
        if not has_picture:
            without_picture += 1
            continue
        pictures += 1
        types_in_au = {nal_type(u) for u in units}
        is_key = {NAL_IDR, NAL_SPS, NAL_PPS} <= types_in_au
        keyframes += is_key
        if out is not None and (args.max_frames == 0 or written < args.max_frames):
            for unit in units:
                out += START_CODE + unit
            written += 1

    per_ssrc = {}
    for ssrc, _ts, seq, _m, _p in records:
        last = per_ssrc.get(ssrc)
        if last is not None and (seq - last) & 0xFFFF > 1:
            gaps += 1
        per_ssrc[ssrc] = seq

    def names(counter):
        return ", ".join(f"{NAMES.get(k, f'?{k}')}x{v}"
                         for k, v in sorted(counter.items(), key=lambda kv: -kv[1]))

    ssrcs = sorted({r[0] for r in records})
    print(f"records       : {len(records)} on {len(ssrcs)} SSRC(s): "
          + ", ".join(f"{s:#010x}" for s in ssrcs))
    print(f"access units    : {len(aus)} ({pictures} with a picture, {keyframes} keyframes, "
          f"{without_picture} without one)")
    print(f"lost fragments  : {lost_fragments}, sequence gaps: {gaps}")
    print(f"packet first NAL: {names(packet_types)}")
    print(f"nal units       : {names(unit_types)}")
    if out is not None:
        with open(args.annexb, "wb") as fh:
            fh.write(out)
        print(f"annex b         : {args.annexb} ({written} pictures, {len(out)} bytes)")
        print(f"next            : ffprobe -show_entries stream=profile,pix_fmt,width,height,level {args.annexb}")
        print(f"                : ffmpeg -hwaccel vaapi -hwaccel_output_format vaapi -i {args.annexb} -f null -")
    return 0


if __name__ == "__main__":
    sys.exit(main())
