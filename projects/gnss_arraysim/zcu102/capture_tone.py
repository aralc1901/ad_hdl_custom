#!/usr/bin/env python3
"""Capture a tone and compare it with the ideal model from tb_jam_tone.cc.

Requires a loaded bitstream/XSA-derived Linux setup that exposes the PL AXI
addresses. --input-csv rechecks an existing capture or C-simulation CSV without
accessing hardware. An offline check is not an FPGA test.
"""

import argparse
import csv
import math
import mmap
import os
import struct
import time

TONE_BASE = 0x87000000
BRAM_BASE = 0x87010000
GPIO_BASE = 0x87020000
PAGE_SIZE = 4096
Q_SCALE = 16384.0
PHASE_MASK = 0xFFFFFFFF


class Window:
    def __init__(self, fd, base, size=PAGE_SIZE):
        page_base = base & ~(PAGE_SIZE - 1)
        self.bias = base - page_base
        self.mapping = mmap.mmap(fd, size + self.bias, offset=page_base)

    def read(self, offset):
        return struct.unpack_from("<I", self.mapping, self.bias + offset)[0]

    def write(self, offset, value):
        struct.pack_into("<I", self.mapping, self.bias + offset, value & 0xFFFFFFFF)

    def close(self):
        self.mapping.close()


def signed16(value):
    value &= 0xFFFF
    return value - 0x10000 if value & 0x8000 else value


def jam_tone_reference(n_samples, amplitude_raw, phase_step, phase_start):
    """Port of the independent double-precision C++ test-bench reference.

    Use the programmed Q2.14 amplitude, just as amplitude.to_double() in C++.
    The caller supplies the persistent phase BEFORE this run; increment it
    before each sample and wrap at 32 bits. Do not quantize the ideal output:
    the C++ test compares the DUT directly with this floating-point model.
    """
    amplitude = amplitude_raw / Q_SCALE
    phase_scale = (2.0 * math.acos(-1.0)) / 4294967296.0
    phase = phase_start
    for _ in range(n_samples):
        phase = (phase + phase_step) & PHASE_MASK
        radians = phase * phase_scale
        yield phase, complex(amplitude * math.cos(radians),
                             amplitude * math.sin(radians))


def capture_words(args):
    """Run one finite hardware capture and return packed words and status."""
    fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
    windows = []
    try:
        for address in (TONE_BASE, BRAM_BASE, GPIO_BASE):
            windows.append(Window(fd, address))
        tone, bram, gpio = windows

        # AXI GPIO channel 1 is output; channel 2 is input.
        gpio.write(0x04, 0x00000000)
        gpio.write(0x0C, 0xFFFFFFFF)
        gpio.write(0x00, 0)

        # HLS control: clear auto-restart and require an idle generator.
        tone.write(0x00, 0)
        if not tone.read(0x00) & 0x4:
            raise RuntimeError("tone generator is not idle; reset/reload the FPGA")
        tone.write(0x10, args.samples)
        tone.write(0x18, args.amplitude_raw & 0xFFFF)
        tone.write(0x20, args.phase_step)

        # Arm the sink first. Each AXI write is observed in the 100 MHz domain.
        control = args.samples << 16
        gpio.write(0x00, control)
        gpio.write(0x00, control | 1)
        gpio.write(0x00, control)
        state = gpio.read(0x08)
        if state & 0x6000 or not state & 0x1000:
            raise RuntimeError(f"capture did not arm: status=0x{state:08x}")

        tone.write(0x00, 1)  # ap_start, auto_restart=0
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
        hls_status = tone.read(0x00)  # ap_done is clear-on-read
        return words, state, hls_status
    finally:
        for window in windows:
            window.close()
        os.close(fd)


def read_capture_csv(path, n_samples):
    """Read the shared capture_tone.py / tb_jam_tone.cc packed I/Q format."""
    words = []
    with open(path, newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        required = {"sample", "word_hex", "i_raw", "q_raw"}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError(f"{path}: required CSV columns: {', '.join(sorted(required))}")
        for index, row in enumerate(reader):
            try:
                sample = int(row["sample"])
                word = int(row["word_hex"], 16)
                i_raw, q_raw = int(row["i_raw"]), int(row["q_raw"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{path}: invalid sample at CSV line {reader.line_num}") from exc
            if sample != index or not 0 <= word <= PHASE_MASK:
                raise ValueError(f"{path}: invalid index or word at sample {index}")
            if (i_raw, q_raw) != (signed16(word), signed16(word >> 16)):
                raise ValueError(f"{path}: packed word and I/Q disagree at sample {index}")
            words.append(word)
    if len(words) != n_samples:
        raise ValueError(f"{path}: expected {n_samples} samples, found {len(words)}")
    return words


def comparison_rows(words, amplitude_raw, phase_step, phase_start, tolerance_lsb):
    """Keep actual and ideal samples together; apply the C++ per-component limit."""
    reference = (jam_tone_reference(len(words), amplitude_raw, phase_step, phase_start)
                 if phase_start is not None else None)
    rows = []
    for index, word in enumerate(words):
        i_raw, q_raw = signed16(word), signed16(word >> 16)
        row = {"sample": index, "word_hex": f"0x{word:08x}",
               "i_raw": i_raw, "q_raw": q_raw,
               "i_value": i_raw / Q_SCALE, "q_value": q_raw / Q_SCALE}
        if reference is not None:
            phase, ideal = next(reference)
            # Scaling the double-precision error to LSB preserves the C++
            # criterion abs(actual - ideal) <= 3.0 / 16384.0.
            error_i = (row["i_value"] - ideal.real) * Q_SCALE
            error_q = (row["q_value"] - ideal.imag) * Q_SCALE
            row.update(phase=phase, i_ref_value=ideal.real, q_ref_value=ideal.imag,
                       # Quantized columns are for inspection only.
                       i_ref_raw=signed16(math.floor(ideal.real * Q_SCALE)),
                       q_ref_raw=signed16(math.floor(ideal.imag * Q_SCALE)),
                       error_i_lsb=error_i, error_q_lsb=error_q,
                       within_tolerance=(abs(error_i) <= tolerance_lsb and
                                         abs(error_q) <= tolerance_lsb))
        rows.append(row)
    return rows


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1024,
                        help="sample count; hardware supports 1..1024 per capture")
    parser.add_argument("--amplitude-raw", type=lambda s: int(s, 0), required=True,
                        help="signed Q2.14 integer, e.g. 4096 for 0.25")
    parser.add_argument("--phase-step", type=lambda s: int(s, 0), required=True,
                        help="unsigned 32-bit NCO increment")
    parser.add_argument("--phase-start", type=lambda s: int(s, 0),
                        help="phase accumulator before this run; supply 0 only after reset")
    parser.add_argument("--sample-rate-hz", type=float,
                        help="actual configured sample rate, for frequency reporting")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--output", default="tone_capture.csv")
    parser.add_argument("--input-csv",
                        help="compare an existing hardware/C-sim CSV without /dev/mem; "
                             "requires matching parameters and --phase-start")
    parser.add_argument("--tolerance-lsb", type=int, default=3)
    return parser.parse_args()


def main():
    args = parse_args()
    if args.samples < 1 or (not args.input_csv and args.samples > 1024):
        raise SystemExit("--samples must be positive; hardware captures support 1..1024")
    if not -32768 <= args.amplitude_raw <= 32767:
        raise SystemExit("--amplitude-raw must be a signed 16-bit integer")
    if not 0 <= args.phase_step <= 0xFFFFFFFF:
        raise SystemExit("--phase-step must be an unsigned 32-bit integer")
    if args.phase_start is not None and not 0 <= args.phase_start <= 0xFFFFFFFF:
        raise SystemExit("--phase-start must be an unsigned 32-bit integer")
    if not math.isfinite(args.timeout) or args.timeout <= 0 or args.tolerance_lsb < 0:
        raise SystemExit("timeout must be positive and tolerance must be nonnegative")
    if args.sample_rate_hz is not None and (
            not math.isfinite(args.sample_rate_hz) or args.sample_rate_hz <= 0):
        raise SystemExit("--sample-rate-hz must be positive")

    if args.input_csv:
        if args.phase_start is None:
            raise SystemExit("--input-csv requires --phase-start")
        if os.path.realpath(args.input_csv) == os.path.realpath(args.output):
            raise SystemExit("--output must differ from --input-csv")
        try:
            words = read_capture_csv(args.input_csv, args.samples)
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
    else:
        words, state, hls_status = capture_words(args)

    rows = comparison_rows(words, args.amplitude_raw, args.phase_step,
                           args.phase_start, args.tolerance_lsb)
    with open(args.output, "w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)

    failures = []
    if args.phase_start is not None:
        failures = [row for row in rows if not row["within_tolerance"]]
        max_error = max(max(abs(row["error_i_lsb"]), abs(row["error_q_lsb"]))
                        for row in rows)
        for row in failures[:16]:
            print(f"FAIL sample {row['sample']}: "
                  f"actual=({row['i_value']:.9g}, {row['q_value']:.9g}), "
                  f"ideal=({row['i_ref_value']:.9g}, {row['q_ref_value']:.9g}), "
                  f"error=({row['error_i_lsb']:.6f}, {row['error_q_lsb']:.6f}) LSB")
        print(f"jam_tone: {'FAIL' if failures else 'PASS'} "
              f"({len(rows)} samples, {len(failures)} failures, "
              f"tolerance {args.tolerance_lsb} LSB, max component error {max_error:.6f} LSB)")
        end_phase = (args.phase_start + args.samples * args.phase_step) & PHASE_MASK
        print(f"Reference: tb_jam_tone.cc ideal double-precision model; "
              f"next --phase-start {end_phase}")
    else:
        print("Reference comparison SKIPPED: supply --phase-start "
              "(0 only after PL reset); this run only saves a capture")
    complex_samples = [complex(row["i_value"], row["q_value"]) for row in rows]
    measured_amplitude = sum(abs(sample) for sample in complex_samples) / len(rows)
    print(f"Mean measured complex amplitude: {measured_amplitude:.6f}; "
          f"programmed amplitude magnitude: {abs(args.amplitude_raw) / 16384.0:.6f}")
    if args.sample_rate_hz:
        frequency = args.phase_step * args.sample_rate_hz / 4294967296.0
        cross = sum(a.conjugate() * b for a, b in
                    zip(complex_samples, complex_samples[1:]))
        measured_frequency = (math.atan2(cross.imag, cross.real) *
                              args.sample_rate_hz / (2.0 * math.pi)) if cross else float("nan")
        print(f"Nominal tone frequency: {frequency:.6f} Hz; "
              f"measured frequency: {measured_frequency:.6f} Hz")
    if args.input_csv:
        print(f"Offline comparison of {len(rows)} samples from {args.input_csv}; "
              f"saved to {args.output}; no hardware accessed")
    else:
        print(f"Captured {len(rows)} samples to {args.output}; "
              f"capture status=0x{state:08x}, HLS status=0x{hls_status:08x}")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
