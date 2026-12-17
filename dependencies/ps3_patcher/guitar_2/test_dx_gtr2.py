#!/usr/bin/python3
"""
Tests for dx_gtr2.c, the Guitar 2 chart copy routine.

    python3 test_dx_gtr2.py

Builds the routine and checks it against the implementation in this file:
  - on hand-made MIDI files that cover each rule
  - on every MIDI under _ark
  - on randomly damaged files
  - as PowerPC code, the form the game patch uses, run under qemu
It also checks that the PowerPC code is self contained, and writes that code
out as the hex words a patch needs when asked to:

    python3 test_dx_gtr2.py --words dx_gtr2_words.txt

Needs gcc. The PowerPC parts need powerpc64-linux-gnu-gcc and qemu-ppc64 and
are reported as skipped without them.
"""
import argparse
import ctypes
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
SOURCE = HERE / "dx_gtr2.c"
HARNESS = HERE / "dx_gtr2_harness.c"

GUITAR = b"PART GUITAR"
COPY = b"PART DXGTR2"

# The routine's code must be usable as a bare block of instructions.
PPC_FLAGS = [
    "-O2", "-mcpu=cell", "-mno-altivec", "-mno-vsx", "-ffreestanding", "-fno-builtin",
    "-fno-tree-loop-distribute-patterns", "-fno-jump-tables",
    "-fno-asynchronous-unwind-tables", "-fno-stack-protector", "-Wall", "-Wextra", "-Werror",
]
PPC_CC = "powerpc64-linux-gnu-gcc"
PPC_OBJDUMP = "powerpc64-linux-gnu-objdump"
PPC_OBJCOPY = "powerpc64-linux-gnu-objcopy"
QEMU = "qemu-ppc64"
RED_ZONE = 288  # bytes below the stack pointer a leaf function may use


# ---------------------------------------------------------------------------
# Reference implementation
# ---------------------------------------------------------------------------

def read_vlq(data, pos):
    """Reads a MIDI variable length quantity. Returns (value, next position) or None."""
    value = 0
    for _ in range(4):
        if pos >= len(data):
            return None
        byte = data[pos]
        pos += 1
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            return value, pos
    return None


def track_name(track):
    """A track's tick 0 name event as (text, offset of the text), or None."""
    pos = 0
    while True:
        if track[pos:pos + 1] != b"\x00":
            return None
        pos += 1
        status = track[pos:pos + 1]
        pos += 1
        if status == b"\xff":
            kind = track[pos:pos + 1]
            pos += 1
            if not kind:
                return None
        elif status in (b"\xf0", b"\xf7"):
            kind = b"\x00"
        else:
            return None
        got = read_vlq(track, pos)
        if got is None:
            return None
        length, pos = got
        if length > len(track) - pos:
            return None
        if kind == b"\x03":
            return track[pos:pos + length], pos
        if kind == b"\x2f":
            return None
        pos += length


def expected(midi):
    """What the routine should turn `midi` into, or None if it should leave it alone."""
    if len(midi) < 14 or midi[:4] != b"MThd":
        return None
    header_len, fmt, ntrks = struct.unpack(">IHH", midi[4:12])
    if header_len != 6 or fmt != 1 or not 0 < ntrks < 0x7FFF:
        return None
    tracks = []
    pos = 14
    for _ in range(ntrks):
        if len(midi) - pos < 8 or midi[pos:pos + 4] != b"MTrk":
            return None
        (length,) = struct.unpack(">I", midi[pos + 4:pos + 8])
        if length > len(midi) - pos - 8:
            return None
        tracks.append(midi[pos:pos + 8 + length])
        pos += 8 + length
    found = [track_name(t[8:]) for t in tracks]
    names = [name[0] if name else None for name in found]
    if COPY in names or GUITAR not in names:
        return None
    index = names.index(GUITAR)
    source = tracks[index]
    at = 8 + found[index][1]
    copy = source[:at] + COPY + source[at + len(GUITAR):]
    if pos + len(copy) > 0xFFFFFFFF:
        return None
    return midi[:10] + struct.pack(">H", ntrks + 1) + midi[12:pos] + copy


# ---------------------------------------------------------------------------
# Building and calling the routine
# ---------------------------------------------------------------------------

def run(cmd, **kwargs):
    return subprocess.run([str(c) for c in cmd], check=True, **kwargs)


class Native:
    """The routine built for this machine and called in-process."""

    def __init__(self, build_dir):
        lib = build_dir / "dx_gtr2.so"
        run(["gcc", "-O2", "-shared", "-fPIC", "-Wall", "-Wextra", "-Werror", "-o", lib, SOURCE])
        self.fn = ctypes.CDLL(str(lib)).dx_gtr2
        self.fn.restype = ctypes.c_uint32
        self.fn.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32]

    def call(self, midi, capacity):
        """Returns (return value, the buffer afterwards)."""
        buf = ctypes.create_string_buffer(bytes(midi), max(len(midi), capacity) + 1)
        ret = self.fn(buf, len(midi), capacity)
        return ret, buf.raw[:max(len(midi), capacity)]


def check_native(native, midi, label):
    """Checks the routine against the reference for one file, every way of calling it."""
    want = expected(midi)
    ret, after = native.call(midi, 0)
    assert after == midi, f"{label}: changed the file when only asked for the length"
    if want is None:
        assert ret == 0, f"{label}: expected to be left alone, got length {ret}"
        ret, after = native.call(midi, len(midi) * 2 + 64)
        assert ret == 0 and after[:len(midi)] == midi, f"{label}: copied when given room"
        return None
    assert ret == len(want), f"{label}: length {ret}, expected {len(want)}"
    ret, after = native.call(midi, len(want) - 1)
    assert ret == len(want) and after[:len(midi)] == midi, f"{label}: changed a file that did not fit"
    for capacity in (len(want), len(want) + 100, max(len(want), len(midi) * 2)):
        ret, after = native.call(midi, capacity)
        assert ret == len(want), f"{label}: length {ret} at capacity {capacity}"
        assert after[:len(want)] == want, f"{label}: wrong result at capacity {capacity}"
    assert expected(want) is None
    ret, after = native.call(want, len(want) * 2)
    assert ret == 0 and after[:len(want)] == want, f"{label}: copied twice"
    return want


# ---------------------------------------------------------------------------
# Hand-made files
# ---------------------------------------------------------------------------

def meta(kind, payload, delta=b"\x00"):
    return delta + b"\xff" + bytes([kind]) + bytes([len(payload)]) + payload


END = meta(0x2F, b"")
NOTES = b"\x00\x90\x60\x64\x83\x60\x80\x60\x40"  # a green gem on expert


def track(*events):
    body = b"".join(events)
    return b"MTrk" + struct.pack(">I", len(body)) + body


def named(name, *events):
    return track(meta(3, name), *events, END)


def midi_file(*tracks, fmt=1, count=None):
    count = len(tracks) if count is None else count
    return b"MThd" + struct.pack(">IHHH", 6, fmt, count, 480) + b"".join(tracks)


def synthetic_cases():
    tempo = named(b"song", meta(0x51, b"\x07\xa1\x20"))
    guitar = named(GUITAR, NOTES)
    bass = named(b"PART BASS", NOTES)
    usual = midi_file(tempo, guitar, bass)
    copied = [
        ("usual", usual),
        ("guitar last", midi_file(tempo, bass, guitar)),
        ("guitar only", midi_file(guitar)),
        ("two guitar tracks, first is copied",
         midi_file(tempo, guitar, named(GUITAR, NOTES, NOTES))),
        ("other events before the name",
         midi_file(tempo, track(meta(0x21, b"\x00"), b"\x00\xf0\x02\x7e\xf7", meta(3, GUITAR), NOTES, END))),
        ("junk after the last track is overwritten", usual + b"junk" * 50),
        ("short junk after the last track", usual + b"x"),
        ("empty guitar track", midi_file(tempo, named(GUITAR))),
        ("name length in two bytes",
         midi_file(tempo, track(b"\x00\xff\x03\x80\x0b" + GUITAR, NOTES, END))),
        ("same words in a text event after the name",
         midi_file(tempo, named(GUITAR, meta(1, GUITAR), NOTES))),
        ("same words in a text event before the name",
         midi_file(tempo, track(meta(1, GUITAR), meta(3, GUITAR), NOTES, END))),
    ]
    left_alone = [
        ("empty", b""),
        ("not a midi", b"RIFF" + b"\x00" * 60),
        ("header only", usual[:14]),
        ("no guitar", midi_file(tempo, bass)),
        ("already copied", midi_file(tempo, guitar, named(COPY, NOTES))),
        ("already copied, copy first", midi_file(tempo, named(COPY, NOTES), guitar)),
        ("format 0", midi_file(guitar, fmt=0)),
        ("header counts more tracks than exist", midi_file(tempo, guitar, count=3)),
        ("header counts no tracks", midi_file(tempo, guitar, count=0)),
        ("guitar beyond the counted tracks", midi_file(tempo, bass, guitar, count=2)),
        ("cut inside the guitar track", usual[:len(usual) - len(bass) - 3]),
        ("track length runs past the end", usual[:-1]),
        ("unknown chunk between tracks", midi_file(tempo, b"XFIH" + struct.pack(">I", 2) + b"ab", guitar, count=3)),
        ("header length not 6", b"MThd" + struct.pack(">IHHH", 8, 1, 2, 480) + b"\0\0" + tempo + guitar),
        ("name after tick 0", midi_file(tempo, track(meta(3, GUITAR, delta=b"\x10"), NOTES, END))),
        ("name after a note", midi_file(tempo, track(NOTES, meta(3, GUITAR), END))),
        ("lower case name", midi_file(tempo, named(b"part guitar", NOTES))),
        ("longer name", midi_file(tempo, named(b"PART GUITAR COOP", NOTES))),
        ("shorter name", midi_file(tempo, named(b"PART GUITA", NOTES))),
        ("name as a text event", midi_file(tempo, track(meta(1, GUITAR), NOTES, END))),
        ("name runs past the track", midi_file(tempo, track(b"\x00\xff\x03\x0b" + GUITAR[:6]))),
        ("name length never ends", midi_file(tempo, track(b"\x00\xff\x03\x80\x80\x80\x80\x0b" + GUITAR, END))),
    ]
    return copied, left_alone


def test_synthetic(native):
    copied, left_alone = synthetic_cases()
    for label, midi in copied:
        want = check_native(native, midi, label)
        assert want is not None, f"{label}: expected a copy"
        # the result must read as the same file plus one track named for the copy
        assert struct.unpack(">H", want[10:12])[0] == struct.unpack(">H", midi[10:12])[0] + 1
        assert want.count(COPY) == 1, label
    for label, midi in left_alone:
        assert check_native(native, midi, label) is None, f"{label}: expected to be left alone"
    # every cut of a good file must be handled, and only the whole file copied
    usual = copied[0][1]
    for cut in range(len(usual)):
        assert check_native(native, usual[:cut], f"usual cut at {cut}") is None
    return len(copied) + len(left_alone) + len(usual)


# ---------------------------------------------------------------------------
# Real files and damaged files
# ---------------------------------------------------------------------------

def repo_midis():
    return sorted((REPO / "_ark").rglob("*.mid"))


def test_repo(native, paths):
    results = {}
    for path in paths:
        midi = path.read_bytes()
        want = check_native(native, midi, str(path))
        results[str(path)] = (0, 0) if want is None else (len(want), zlib.crc32(want))
    return results


def damage(midi, rng):
    data = bytearray(midi)
    choice = rng.randrange(5)
    if choice == 0:
        return bytes(data[:rng.randrange(len(data) + 1)])
    if choice == 1:
        for _ in range(rng.randrange(1, 5)):
            data[rng.randrange(len(data))] ^= 1 << rng.randrange(8)
    elif choice == 2:
        for _ in range(rng.randrange(1, 5)):
            data[rng.randrange(min(len(data), 64))] = rng.randrange(256)
    elif choice == 3:
        at = rng.randrange(len(data) - 3)
        value = rng.randrange(len(data) * 2) if rng.randrange(3) else rng.randrange(1 << 32)
        data[at:at + 4] = struct.pack(">I", value)
    else:  # damage a track's first bytes, where its length and name are
        starts = [m.start() for m in re.finditer(b"MTrk", midi)]
        at = rng.choice(starts) + rng.randrange(24)
        if at < len(data):
            data[at] = rng.randrange(256)
    return bytes(data)


def test_damaged(native, seeds, iterations):
    rng = random.Random(20261218)
    copied = 0
    for i in range(iterations):
        midi = damage(rng.choice(seeds), rng)
        if check_native(native, midi, f"damaged file {i}") is not None:
            copied += 1
    return copied


def test_asan(build_dir, seed_file, iterations):
    exe = build_dir / "harness_asan"
    run(["gcc", "-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
         "-Wall", "-Wextra", "-Werror", "-o", exe, SOURCE, HARNESS])
    return run([exe, "fuzz", seed_file, iterations, 7], capture_output=True, text=True).stdout.strip()


# ---------------------------------------------------------------------------
# PowerPC
# ---------------------------------------------------------------------------

def build_ppc_object(build_dir):
    obj = build_dir / "dx_gtr2_ppc.o"
    run([PPC_CC, "-c", *PPC_FLAGS, "-o", obj, SOURCE])
    return obj


def check_ppc_code(obj):
    """The code must not depend on where it is loaded or on anything outside itself."""
    relocs = run([PPC_OBJDUMP, "-r", "-j", ".text", obj], capture_output=True, text=True).stdout
    assert "R_PPC" not in relocs, f"code has relocations:\n{relocs}"
    sections = run([PPC_OBJDUMP, "-h", obj], capture_output=True, text=True).stdout
    for name in (".rodata", ".data", ".bss", ".toc", ".sdata", ".sbss"):
        match = re.search(rf"\s{re.escape(name)}\S*\s+([0-9a-f]+)\s", sections)
        assert match is None or int(match.group(1), 16) == 0, f"code needs a {name} section"
    listing = run([PPC_OBJDUMP, "-d", "-j", ".text", obj], capture_output=True, text=True).stdout
    deepest = 0
    count = 0
    for line in listing.splitlines():
        match = re.match(r"\s*[0-9a-f]+:\s+(?:[0-9a-f]{2} ){4}\s*(\S+)\s*(.*)", line)
        if not match:
            continue
        count += 1
        op, args = match.groups()
        assert not re.fullmatch(r"bl|bla|bctrl?|blrl|ba|sc|mtlr|mflr", op), f"calls out: {line.strip()}"
        assert not re.search(r"\br2\b", args), f"uses the TOC register: {line.strip()}"
        if re.search(r"\br1\b", args):
            # the only allowed use of the stack pointer: saving registers just below it
            save = re.fullmatch(r"r\d+,(-\d+)\(r1\)", args)
            assert save and op in ("std", "ld"), f"moves or uses the stack pointer: {line.strip()}"
            deepest = max(deepest, -int(save.group(1)))
    assert deepest <= RED_ZONE, f"uses {deepest} bytes below the stack pointer"
    return count, deepest


def write_words(obj, build_dir, out_path):
    raw = build_dir / "dx_gtr2_ppc.bin"
    run([PPC_OBJCOPY, "-O", "binary", "-j", ".text", obj, raw])
    code = raw.read_bytes()
    assert len(code) % 4 == 0
    lines = [f"0x{offset:04X}: 0x{struct.unpack('>I', code[offset:offset + 4])[0]:08X}"
             for offset in range(0, len(code), 4)]
    Path(out_path).write_text("\n".join(lines) + "\n")
    return len(code)


def test_ppc(build_dir, paths, native_results, seed_file):
    exe = build_dir / "harness_ppc"
    routine = build_dir / "dx_gtr2_ppc_static.o"
    run([PPC_CC, "-c", *PPC_FLAGS, "-o", routine, SOURCE])
    run([PPC_CC, "-static", "-O1", "-Wall", "-Wextra", "-Werror", "-o", exe, routine, HARNESS])
    listing = build_dir / "midis.txt"
    listing.write_text("".join(f"{p}\n" for p in paths))
    out = run([QEMU, exe, "list", listing], capture_output=True, text=True).stdout
    seen = 0
    for line in out.splitlines():
        length, crc, path = line.split(" ", 2)
        assert (int(length), int(crc)) == native_results[path], f"PowerPC result differs: {path}"
        seen += 1
    assert seen == len(paths), f"PowerPC build handled {seen} of {len(paths)} files"
    fuzz = run([QEMU, exe, "fuzz", seed_file, 20000, 11], capture_output=True, text=True).stdout.strip()
    return seen, fuzz


def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--words", metavar="FILE",
                        help="write the PowerPC code as big-endian hex words, one instruction per line")
    parser.add_argument("--damaged", type=int, default=200000,
                        help="how many randomly damaged files to try (default: %(default)s)")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        build_dir = Path(tmp)
        native = Native(build_dir)

        print(f"hand-made files: {test_synthetic(native)} ok")

        paths = repo_midis()
        results = test_repo(native, paths)
        copied = sum(1 for length, _ in results.values() if length)
        print(f"MIDIs under _ark: {len(paths)} ok, {copied} got a copy, {len(paths) - copied} left alone")

        copied_cases, _ = synthetic_cases()
        seeds = [midi for _, midi in copied_cases]
        seeds += [p.read_bytes() for p in paths[:: max(1, len(paths) // 6)] if p.stat().st_size < 60000][:4]
        still = test_damaged(native, seeds, args.damaged)
        print(f"damaged files: {args.damaged} ok, {still} still got a copy")

        seed_file = build_dir / "seed.mid"
        seed_file.write_bytes(copied_cases[0][1])
        print(f"memory checks (AddressSanitizer): {test_asan(build_dir, seed_file, 200000)}")

        if not (shutil.which(PPC_CC) and shutil.which(PPC_OBJDUMP)):
            print(f"SKIPPED PowerPC checks: {PPC_CC} not found")
            return 0 if not args.words else 1
        obj = build_ppc_object(build_dir)
        count, deepest = check_ppc_code(obj)
        print(f"PowerPC code: {count} instructions, self contained, "
              f"{deepest} bytes used below the stack pointer")
        if args.words:
            size = write_words(obj, build_dir, args.words)
            print(f"wrote {size // 4} words to {args.words}")
        if not shutil.which(QEMU):
            print(f"SKIPPED running the PowerPC code: {QEMU} not found")
            return 0
        seen, fuzz = test_ppc(build_dir, paths, results, seed_file)
        print(f"PowerPC code under qemu: {seen} MIDIs match, {fuzz}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
