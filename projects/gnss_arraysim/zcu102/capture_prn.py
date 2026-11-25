#!/usr/bin/env python3
"""Capture PRN I/Q and compare with the ideal model from tb_gnss_prn.cc.

Requires the matching ZCU102 bitstream and /dev/mem access. --input-csv checks
saved samples without hardware. Initial phases apply only after PL reset;
use both reported --*-phase-start values to continue a previous capture.
"""

import argparse
import csv
import math
import os
import struct
import time

from capture_tone import Q_SCALE, Window, read_capture_csv, signed16

PRN_BASE = 0x87060000
BRAM_BASE = 0x87070000
GPIO_BASE = 0x87080000


def float32_bits(value):
    return struct.unpack("<I", struct.pack("<f", value))[0]


def float32(value):
    """Round an operation to the IEEE-754 precision used by the C++ phases."""
    return struct.unpack("<f", struct.pack("<f", value))[0]


TWO_PI = float32(6.283185307179586)


def testbench_chips():
    """The first 1023 chips of the deterministic memory in tb_gnss_prn.cc."""
    chip_i = (127, -127, 63, 0, -64, 91, -128)
    chip_q = (0, 31, -127, 127, -33, -80, 64)
    return [(chip_i[k % 7], chip_q[(k + k // 7) % 7]) for k in range(1023)]


class PrnReference:
    """Port of gnss_prn_reference: float32 state, double-precision modulation.

    Phases describe the state BEFORE the first sample. Unlike the tone NCO,
    the PRN core emits a sample before incrementing either accumulator.
    Keep this object or pass its final phases to continue between captures.
    """

    def __init__(self, chips, sample_step, prn_phase_start, doppler_hz,
                 carrier_phase_start, fs_hz):
        self.chips = chips
        self.length = float32(len(chips))
        self.sample_step = float32(sample_step)
        self.prn_phase = float32(prn_phase_start)
        self.carrier_phase = float32(carrier_phase_start)
        fs = float32(fs_hz)
        doppler = float32(doppler_hz)
        if not 0 < self.sample_step <= self.length or fs <= 0:
            raise ValueError("sample step and fs must remain positive and valid in float32")
        # A float32 update can round to the upper endpoint before wrapping.
        if not 0 <= self.prn_phase <= self.length or not 0 <= self.carrier_phase <= TWO_PI:
            raise ValueError("reference start phases are outside the code/carrier range")
        self.phase_increment = float32(float32(TWO_PI * doppler) / fs)

    def next_sample(self):
        chip_index = int(self.prn_phase) % len(self.chips)
        chip_i, chip_q = (component / 127.0 for component in self.chips[chip_index])
        cosine = math.cos(self.carrier_phase)
        sine = math.sin(self.carrier_phase)
        ideal = complex(chip_i * cosine - chip_q * sine,
                        chip_i * sine + chip_q * cosine)

        self.prn_phase = float32(self.prn_phase + self.sample_step)
        if self.prn_phase >= self.length:
            self.prn_phase = float32(self.prn_phase - self.length)
        self.carrier_phase = float32(self.carrier_phase + self.phase_increment)
        if self.carrier_phase >= TWO_PI:
            self.carrier_phase = float32(self.carrier_phase - TWO_PI)
        elif self.carrier_phase < 0.0:
            self.carrier_phase = float32(self.carrier_phase + TWO_PI)
        return chip_index, ideal


def comparison_rows(words, reference, tolerance_lsb):
    """Keep captured and ideal I/Q together and apply the C++ acceptance limit."""
    rows = []
    for index, word in enumerate(words):
        prn_phase, carrier_phase = reference.prn_phase, reference.carrier_phase
        chip_index, ideal = reference.next_sample()
        i_raw, q_raw = signed16(word), signed16(word >> 16)
        i_value, q_value = i_raw / Q_SCALE, q_raw / Q_SCALE
        error_i = (i_value - ideal.real) * Q_SCALE
        error_q = (q_value - ideal.imag) * Q_SCALE
        rows.append({"sample": index, "word_hex": f"0x{word:08x}",
                     "i_raw": i_raw, "q_raw": q_raw,
                     "i_value": i_value, "q_value": q_value,
                     "chip_index": chip_index, "prn_phase": prn_phase,
                     "carrier_phase": carrier_phase,
                     "i_ref_value": ideal.real, "q_ref_value": ideal.imag,
                     "i_ref_raw": signed16(math.floor(ideal.real * Q_SCALE)),
                     "q_ref_raw": signed16(math.floor(ideal.imag * Q_SCALE)),
                     "error_i_lsb": error_i, "error_q_lsb": error_q,
                     "within_tolerance": (abs(error_i) <= tolerance_lsb and
                                          abs(error_q) <= tolerance_lsb)})
    return rows


def load_chips(path):
    chips = []
    with open(path, newline="", encoding="utf-8") as source:
        for line, row in enumerate(csv.reader(source), 1):
            if not row or row[0].strip().startswith("#"):
                continue
            if len(row) != 2:
                raise ValueError(f"{path}:{line}: expected two columns: i,q")
            try:
                i, q = (int(value.strip(), 0) for value in row)
            except ValueError as exc:
                raise ValueError(f"{path}:{line}: expected signed integer chips") from exc
            if not -128 <= i <= 127 or not -128 <= q <= 127:
                raise ValueError(f"{path}:{line}: chips must be signed 8-bit")
            chips.append((i, q))
    if not 1 <= len(chips) <= 4096:
        raise ValueError("chip count must be in 1..4096")
    return chips


def packed_chip_words(chips):
    """Pack two I/Q int8 chips into each little-endian AXI-Lite word."""
    for index in range(0, len(chips), 2):
        i0, q0 = chips[index]
        word = (i0 & 0xFF) | ((q0 & 0xFF) << 8)
        if index + 1 < len(chips):
            i1, q1 = chips[index + 1]
            word |= ((i1 & 0xFF) << 16) | ((q1 & 0xFF) << 24)
        yield word


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--chips-csv",
                        help="headerless CSV: one signed 8-bit I,Q chip per line")
    source.add_argument("--testbench-chips", action="store_true",
                        help="use the 1023-chip pattern from tb_gnss_prn.cc")
    parser.add_argument("--samples", type=int, default=1024,
                        help="sample count; hardware supports 1..1024 per capture")
    parser.add_argument("--sample-step", type=float, required=True,
                        help="chips advanced per output sample")
    parser.add_argument("--prn-phase-init", type=float, default=0.0,
                        help="initial chip index; effective only after PL reset")
    parser.add_argument("--doppler-hz", type=float, default=0.0)
    parser.add_argument("--carrier-phase-init", type=float, default=0.0,
                        help="initial radians; effective only after PL reset")
    parser.add_argument("--prn-phase-start", type=float,
                        help="persistent code phase before a continued capture; "
                             "reference only, requires --carrier-phase-start")
    parser.add_argument("--carrier-phase-start", type=float,
                        help="persistent carrier phase before a continued capture; "
                             "reference only, requires --prn-phase-start")
    parser.add_argument("--fs-hz", type=float, required=True,
                        help="numeric sample rate passed to HLS (Hz)")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--output", default="prn_capture.csv")
    parser.add_argument("--input-csv",
                        help="compare a saved packed I/Q CSV without /dev/mem; "
                             "supply the original chips, parameters and start phases")
    parser.add_argument("--tolerance-lsb", type=int, default=3,
                        help="maximum component error vs unquantized ideal (default: 3)")
    return parser.parse_args()


def capture_words(args, chips, params):
    """Load chip memory, capture one finite block and return words and status."""
    fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
    # The HLS chip memory occupies offsets 0x2000..0x3fff of the control window.
    prn = bram = gpio = None
    try:
        prn = Window(fd, PRN_BASE, 0x4000)
        bram = Window(fd, BRAM_BASE)
        gpio = Window(fd, GPIO_BASE)
        gpio.write(0x04, 0)
        gpio.write(0x0C, 0xFFFFFFFF)
        gpio.write(0x00, 0)
        prn.write(0x00, 0)  # auto_restart=0
        if not prn.read(0x00) & 0x4:
            raise RuntimeError("PRN generator is not idle; reset/reload the FPGA")

        # Packed memory: chip 2n occupies bits 15:0, chip 2n+1 bits 31:16;
        # within each chip I occupies bits 7:0 and Q bits 15:8.
        for word_index, word in enumerate(packed_chip_words(chips)):
            prn.write(0x2000 + 4 * word_index, word)

        prn.write(0x10, args.samples)
        prn.write(0x18, len(chips))
        for offset, value in zip((0x20, 0x28, 0x30, 0x38, 0x40), params):
            prn.write(offset, value)

        control = args.samples << 16
        gpio.write(0x00, control)
        gpio.write(0x00, control | 1)
        gpio.write(0x00, control)
        state = gpio.read(0x08)
        if state & 0x6000 or not state & 0x1000:
            raise RuntimeError(f"capture did not arm: status=0x{state:08x}")

        prn.write(0x00, 1)
        deadline = time.monotonic() + args.timeout
        while True:
            state = gpio.read(0x08)
            if state & 0x6000:
                raise RuntimeError(f"capture error: status=0x{state:08x}")
            if state & 0x0800:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"capture timed out: status=0x{state:08x}")
            time.sleep(0.001)
        if (state & 0x7FF) != args.samples:
            raise RuntimeError(f"count mismatch: status=0x{state:08x}")
        words = [bram.read(4 * index) for index in range(args.samples)]
        hls_status = prn.read(0x00)
        return words, state, hls_status
    finally:
        for window in (prn, bram, gpio):
            if window is not None:
                window.close()
        os.close(fd)


def main():
    args = parse_args()
    try:
        chips = testbench_chips() if args.testbench_chips else load_chips(args.chips_csv)
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.samples < 1 or (not args.input_csv and args.samples > 1024):
        raise SystemExit("--samples must be positive; hardware captures support 1..1024")
    if args.tolerance_lsb < 0:
        raise SystemExit("--tolerance-lsb must be nonnegative")
    if (args.prn_phase_start is None) != (args.carrier_phase_start is None):
        raise SystemExit("provide both --prn-phase-start and --carrier-phase-start")
    prn_start = (args.prn_phase_init if args.prn_phase_start is None
                 else args.prn_phase_start)
    carrier_start = (args.carrier_phase_init if args.carrier_phase_start is None
                     else args.carrier_phase_start)
    numeric = (args.sample_step, args.prn_phase_init, args.doppler_hz,
               args.carrier_phase_init, args.fs_hz, args.timeout, prn_start, carrier_start)
    if not all(math.isfinite(value) for value in numeric):
        raise SystemExit("all floating-point arguments must be finite")
    if not 0 < args.sample_step <= len(chips):
        raise SystemExit("--sample-step must be in (0, chip count]")
    if not 0 <= args.prn_phase_init < len(chips):
        raise SystemExit("--prn-phase-init must be in [0, chip count)")
    if not 0 <= args.carrier_phase_init < 2 * math.pi:
        raise SystemExit("--carrier-phase-init must be in [0, 2*pi)")
    if args.fs_hz <= 0 or args.timeout <= 0 or abs(args.doppler_hz) > args.fs_hz:
        raise SystemExit("require positive fs/timeout and |doppler| <= fs")
    try:
        params = [float32_bits(value) for value in
                  (args.sample_step, args.prn_phase_init, args.doppler_hz,
                   args.carrier_phase_init, args.fs_hz)]
        reference = PrnReference(chips, args.sample_step, prn_start, args.doppler_hz,
                                 carrier_start, args.fs_hz)
    except (OverflowError, struct.error) as exc:
        raise SystemExit("a parameter or phase increment is outside float32 range") from exc
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    if args.input_csv:
        if os.path.realpath(args.input_csv) == os.path.realpath(args.output):
            raise SystemExit("--output must differ from --input-csv")
        try:
            words = read_capture_csv(args.input_csv, args.samples)
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
    else:
        words, state, hls_status = capture_words(args, chips, params)

    rows = comparison_rows(words, reference, args.tolerance_lsb)
    with open(args.output, "w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)

    failures = [row for row in rows if not row["within_tolerance"]]
    max_error = max(max(abs(row["error_i_lsb"]), abs(row["error_q_lsb"])) for row in rows)
    for row in failures[:16]:
        print(f"FAIL sample {row['sample']} (chip {row['chip_index']}): "
              f"actual=({row['i_value']:.9g}, {row['q_value']:.9g}), "
              f"ideal=({row['i_ref_value']:.9g}, {row['q_ref_value']:.9g}), "
              f"error=({row['error_i_lsb']:.6f}, {row['error_q_lsb']:.6f}) LSB")
    print(f"gnss_prn: {'FAIL' if failures else 'PASS'} "
          f"({len(rows)} samples, {len(failures)} failures, "
          f"tolerance {args.tolerance_lsb} LSB, max component error {max_error:.6f} LSB)")
    print("Reference: tb_gnss_prn.cc ideal model (float32 phases, double modulation)")
    if args.prn_phase_start is None:
        print("Reference starts at --prn-phase-init/--carrier-phase-init; "
              "valid for the first PRN run after PL reset")
    print(f"Next --prn-phase-start {reference.prn_phase:.17g} "
          f"--carrier-phase-start {reference.carrier_phase:.17g}")
    if args.input_csv:
        print(f"Offline comparison of {len(words)} PRN samples from {args.input_csv}; "
              f"saved to {args.output}; no hardware accessed")
    else:
        print(f"Captured {len(words)} PRN samples to {args.output}; "
              f"capture status=0x{state:08x}, HLS status=0x{hls_status:08x}")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
