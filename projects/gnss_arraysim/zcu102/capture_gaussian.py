#!/usr/bin/env python3
"""Capture Gaussian I/Q and compare with the ideal model in tb_jam_gaussian.cc.

Requires the matching ZCU102 bitstream and /dev/mem access. --input-csv checks
saved samples without hardware. A nonzero seed restarts both LFSRs; seed=0
continues them and requires their known states before this capture.
"""

import argparse
import csv
import math
import os
import time

from capture_tone import Q_SCALE, Window, read_capture_csv, signed16

GAUSSIAN_BASE = 0x87030000
BRAM_BASE = 0x87040000
GPIO_BASE = 0x87050000
UINT32_MASK = 0xFFFFFFFF


def lfsr_step(state):
    """Advance the 32-bit LFSR with feedback taps at bits 0, 2, 3 and 5."""
    feedback = (state ^ (state >> 2) ^ (state >> 3) ^ (state >> 5)) & 1
    return ((state >> 1) | (feedback << 31)) & UINT32_MASK


class GaussianReference:
    """Port of jam_gaussian_reference: integer LFSRs and double Box-Muller.

    The amplitude is the actual programmed Q2.14 value, as in the C++ call
    amplitude.to_double(). LFSRs advance before generating each sample.
    Keep this object, or supply both final states with seed=0, to continue.
    """

    def __init__(self, amplitude_raw, seed, lfsr1_start=None, lfsr2_start=None):
        if not -32768 <= amplitude_raw <= 32767:
            raise ValueError("--amplitude-raw must be a signed 16-bit integer")
        if not 0 <= seed <= UINT32_MASK:
            raise ValueError("--seed must be an unsigned 32-bit integer")
        if seed != 0:
            if lfsr1_start is not None or lfsr2_start is not None:
                raise ValueError("--lfsr1-start/--lfsr2-start require --seed 0; "
                                 "a nonzero seed resets both states")
            self.lfsr1 = seed
            self.lfsr2 = seed ^ 0x55555555
        else:
            if lfsr1_start is None or lfsr2_start is None:
                raise ValueError("--seed 0 requires both --lfsr1-start and --lfsr2-start; "
                                 "use the states reported by the previous capture")
            if not 0 <= lfsr1_start <= UINT32_MASK or not 0 <= lfsr2_start <= UINT32_MASK:
                raise ValueError("LFSR start states must be unsigned 32-bit integers")
            self.lfsr1, self.lfsr2 = lfsr1_start, lfsr2_start
        self.scale = (amplitude_raw / Q_SCALE) / math.sqrt(2.0)
        self.two_pi = 2.0 * math.acos(-1.0)

    def next_sample(self):
        self.lfsr1 = lfsr_step(self.lfsr1)
        self.lfsr2 = lfsr_step(self.lfsr2)
        # Protect log(0) without changing the persistent LFSR state.
        u1 = (1 if self.lfsr1 == 0 else self.lfsr1) / 4294967296.0
        u2 = self.lfsr2 / 4294967296.0
        radius = math.sqrt(-2.0 * math.log(u1)) * self.scale
        angle = self.two_pi * u2
        return complex(radius * math.cos(angle), radius * math.sin(angle))


def comparison_rows(words, reference, tolerance_lsb):
    """Apply the C++ per-component tolerance against unquantized ideal I/Q."""
    rows = []
    for index, word in enumerate(words):
        ideal = reference.next_sample()
        i_raw, q_raw = signed16(word), signed16(word >> 16)
        i_value, q_value = i_raw / Q_SCALE, q_raw / Q_SCALE
        error_i = (i_value - ideal.real) * Q_SCALE
        error_q = (q_value - ideal.imag) * Q_SCALE
        rows.append({"sample": index, "word_hex": f"0x{word:08x}",
                     "i_raw": i_raw, "q_raw": q_raw,
                     "i_value": i_value, "q_value": q_value,
                     "lfsr1": f"0x{reference.lfsr1:08x}",
                     "lfsr2": f"0x{reference.lfsr2:08x}",
                     "i_ref_value": ideal.real, "q_ref_value": ideal.imag,
                     # Quantized columns are for inspection, not the verdict.
                     "i_ref_raw": signed16(math.floor(ideal.real * Q_SCALE)),
                     "q_ref_raw": signed16(math.floor(ideal.imag * Q_SCALE)),
                     "error_i_lsb": error_i, "error_q_lsb": error_q,
                     "within_tolerance": (abs(error_i) <= tolerance_lsb and
                                          abs(error_q) <= tolerance_lsb)})
    return rows


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1024,
                        help="sample count; hardware supports 1..1024 per capture")
    parser.add_argument("--amplitude-raw", type=lambda s: int(s, 0), required=True,
                        help="signed Q2.14 integer, e.g. 4096 for 0.25")
    parser.add_argument("--seed", type=lambda s: int(s, 0), required=True,
                        help="32-bit seed; nonzero restarts, 0 continues known LFSR states")
    parser.add_argument("--lfsr1-start", type=lambda s: int(s, 0),
                        help="LFSR1 before this run; reference only, requires --seed 0")
    parser.add_argument("--lfsr2-start", type=lambda s: int(s, 0),
                        help="LFSR2 before this run; reference only, requires --seed 0")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--output", default="gaussian_capture.csv")
    parser.add_argument("--input-csv",
                        help="compare a saved packed I/Q CSV without /dev/mem; "
                             "supply the original amplitude, seed or start states")
    parser.add_argument("--tolerance-lsb", type=int, default=3,
                        help="maximum component error vs unquantized ideal (default: 3)")
    return parser.parse_args()


def capture_words(args):
    """Configure one finite hardware capture and return packed words and status."""
    fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
    windows = []
    try:
        for address in (GAUSSIAN_BASE, BRAM_BASE, GPIO_BASE):
            windows.append(Window(fd, address))
        gaussian, bram, gpio = windows
        gpio.write(0x04, 0x00000000)  # channel 1: output
        gpio.write(0x0C, 0xFFFFFFFF)  # channel 2: input
        gpio.write(0x00, 0)

        gaussian.write(0x00, 0)  # auto_restart=0
        if not gaussian.read(0x00) & 0x4:
            raise RuntimeError("Gaussian generator is not idle; reset/reload the FPGA")
        gaussian.write(0x10, args.samples)
        gaussian.write(0x18, args.amplitude_raw & 0xFFFF)
        gaussian.write(0x20, args.seed)

        control = args.samples << 16
        gpio.write(0x00, control)
        gpio.write(0x00, control | 1)  # ARM rising edge
        gpio.write(0x00, control)
        state = gpio.read(0x08)
        if state & 0x6000 or not state & 0x1000:
            raise RuntimeError(f"capture did not arm: status=0x{state:08x}")

        gaussian.write(0x00, 1)  # ap_start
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
        hls_status = gaussian.read(0x00)  # ap_done is clear-on-read
        return words, state, hls_status
    finally:
        for window in windows:
            window.close()
        os.close(fd)


def main():
    args = parse_args()
    if args.samples < 1 or (not args.input_csv and args.samples > 1024):
        raise SystemExit("--samples must be positive; hardware captures support 1..1024")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise SystemExit("--timeout must be finite and positive")
    if args.tolerance_lsb < 0:
        raise SystemExit("--tolerance-lsb must be nonnegative")
    try:
        reference = GaussianReference(args.amplitude_raw, args.seed,
                                       args.lfsr1_start, args.lfsr2_start)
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
        words, state, hls_status = capture_words(args)

    rows = comparison_rows(words, reference, args.tolerance_lsb)
    with open(args.output, "w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)

    failures = [row for row in rows if not row["within_tolerance"]]
    max_error = max(max(abs(row["error_i_lsb"]), abs(row["error_q_lsb"])) for row in rows)
    for row in failures[:16]:
        print(f"FAIL sample {row['sample']}: "
              f"actual=({row['i_value']:.9g}, {row['q_value']:.9g}), "
              f"ideal=({row['i_ref_value']:.9g}, {row['q_ref_value']:.9g}), "
              f"error=({row['error_i_lsb']:.6f}, {row['error_q_lsb']:.6f}) LSB")
    print(f"jam_gaussian: {'FAIL' if failures else 'PASS'} "
          f"({len(rows)} samples, {len(failures)} failures, "
          f"tolerance {args.tolerance_lsb} LSB, max component error {max_error:.6f} LSB)")
    print("Reference: tb_jam_gaussian.cc ideal double-precision Box-Muller model")
    print(f"Next --seed 0 --lfsr1-start 0x{reference.lfsr1:08x} "
          f"--lfsr2-start 0x{reference.lfsr2:08x}")

    samples = [complex(row["i_value"], row["q_value"]) for row in rows]
    mean = sum(samples) / len(samples)
    rms = math.sqrt(sum(abs(sample) ** 2 for sample in samples) / len(samples))
    if len(samples) > 1:
        lag1 = sum(a.conjugate() * b for a, b in
                   zip(samples, samples[1:])) / (len(samples) - 1)
        print(f"Lag-1 complex correlation: {lag1.real:.6f} + j{lag1.imag:.6f}")
    print(f"Mean I/Q: {mean.real:.6f}, {mean.imag:.6f}; complex RMS: {rms:.6f}; "
          f"programmed |amplitude|: {abs(args.amplitude_raw) / 16384.0:.6f}")
    if args.input_csv:
        print(f"Offline comparison of {len(rows)} Gaussian samples from {args.input_csv}; "
              f"saved to {args.output}; no hardware accessed")
    else:
        print(f"Captured {len(rows)} samples to {args.output}; "
              f"capture status=0x{state:08x}, HLS status=0x{hls_status:08x}")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
