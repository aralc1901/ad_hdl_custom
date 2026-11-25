"""References and CSV comparison for the two distinct ArrayGen test benches.

All output values are signed integer DAC counts, not Q2.14 I/Q samples.
There is currently no ArrayGen acquisition path in system_bd.tcl.
"""

import argparse
import csv
import math
import os
import struct

from capture_tone import signed16

N_ANTS = 4


def float32(value):
    return struct.unpack("<f", struct.pack("<f", value))[0]


def clip(value, minimum, maximum):
    return max(minimum, min(maximum, value))


def read_csv(path, columns):
    with open(path, newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        if not set(columns).issubset(reader.fieldnames or []):
            raise ValueError(f"{path}: required columns: {', '.join(columns)}")
        rows = list(reader)
    if not rows:
        raise ValueError(f"{path}: empty CSV")
    for index, row in enumerate(rows):
        if int(row["sample"]) != index:
            raise ValueError(f"{path}: sample indices must be consecutive from zero")
    return rows


def finite_float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("all stimulus values must be finite")
    return result


def weight_columns():
    return [f"w{ant}_{part}" for ant in range(N_ANTS) for part in ("re", "im")]


def main_reference(path):
    """The CPU reference in tb_main.cc, including its float32 arithmetic.

    The original test uses mode=0, output_scale=1 and DIFFERENT AXI weights
    for every sample. Its random stimuli must be exported from Armadillo;
    another random generator or seed does not recreate that matrix.
    """
    rows = read_csv(path, ["sample", "x_i", "x_q", "mode", "output_scale", *weight_columns()])
    expected = []
    for row in rows:
        if int(row["mode"]) != 0 or finite_float(row["output_scale"]) != 1.0:
            raise ValueError("tb_main CPU reference supports mode=0 and output_scale=1 only")
        x_i, x_q = (finite_float(row[name]) for name in ("x_i", "x_q"))
        if not all(value == math.trunc(value) and -2048 <= value <= 2047
                   for value in (x_i, x_q)):
            raise ValueError("tb_main inputs must be signed 12-bit integers")
        values = []
        for ant in range(N_ANTS):
            weights = []
            for part in ("re", "im"):
                value = float32(finite_float(row[f"w{ant}_{part}"]))
                value = clip(value, -31.9990234375, 31.9990234375)
                weights.append(math.trunc(float32(value * 1024.0)) / 1024.0)
            w_i, w_q = weights
            real = float32(float32(x_i * w_i) - float32(x_q * w_q))
            imag = float32(float32(x_i * w_q) + float32(x_q * w_i))
            values.extend(math.trunc(clip(value, -32768, 32767)) for value in (real, imag))
        expected.append(values)
    return expected


def jam_reference(path):
    """Independent analytic reference for the inputs of tb_jam_gen.cc.

    That test bench only prints the DUT output. It has no ideal comparator.
    Use its programmed Q2.14 amplitude and Q6.10 weights with an ideal NCO,
    then clip to the signed DAC range. Retain fractional DAC counts for
    comparison; the configurable tolerance covers internal quantization.
    """
    columns = ["sample", "phase_start", "phase_step", "amplitude_raw",
               *[name + "_raw" for name in weight_columns()]]
    rows = read_csv(path, columns)
    expected = []
    configuration = None
    for index, row in enumerate(rows):
        start, step, amplitude = (int(row[name], 0) for name in
                                  ("phase_start", "phase_step", "amplitude_raw"))
        weights = [int(row[name + "_raw"], 0) for name in weight_columns()]
        if not 0 <= start <= 0xFFFFFFFF or not 0 <= step <= 0xFFFFFFFF:
            raise ValueError("jam_gen phases must be unsigned 32-bit integers")
        if any(not -32768 <= value <= 32767 for value in [amplitude, *weights]):
            raise ValueError("jam_gen amplitude and weight words must be signed 16-bit")
        current = (start, step, amplitude, *weights)
        if configuration is not None and current != configuration:
            raise ValueError("jam_gen stimulus must describe one run with constant parameters")
        configuration = current
        phase = (start + (index + 1) * step) & 0xFFFFFFFF
        angle = phase * ((2.0 * math.acos(-1.0)) / 4294967296.0)
        # amplitude_raw already supplies the conversion to DAC counts (2^14).
        real, imag = amplitude * math.cos(angle), amplitude * math.sin(angle)
        expected.append([clip(real * weights[2 * ant] / 1024.0 -
                              imag * weights[2 * ant + 1] / 1024.0, -32768, 32767)
                         for ant in range(N_ANTS)])
    return expected


def capture_columns(kind):
    if kind == "main":
        return [f"ch{ant}_{part}_raw" for ant in range(N_ANTS) for part in ("i", "q")]
    return [f"ch{ant}_raw" for ant in range(N_ANTS)]


def load_capture(path, kind, count):
    columns = capture_columns(kind)
    rows = read_csv(path, ["sample", "word_hex", *columns])
    if len(rows) != count:
        raise ValueError(f"{path}: expected {count} snapshots, found {len(rows)}")
    for index, row in enumerate(rows):
        word = int(row["word_hex"], 16)
        if not 0 <= word < (1 << (16 * len(columns))):
            raise ValueError(f"{path}: word width exceeds {16 * len(columns)} bits")
        for component, name in enumerate(columns):
            if int(row[name]) != signed16(word >> (16 * component)):
                raise ValueError(f"{path}: packed word and {name} disagree at sample {index}")
    return rows


def compare(captures, expected, kind, tolerance):
    rows = []
    for index, (capture, ideal) in enumerate(zip(captures, expected)):
        for component, (name, reference) in enumerate(zip(capture_columns(kind), ideal)):
            actual = int(capture[name])
            error = actual - reference
            rows.append({"sample": index, "antenna": component // 2 if kind == "main" else component,
                         "component": ("i", "q")[component % 2] if kind == "main" else "real",
                         "word_hex": capture["word_hex"], "actual_raw": actual,
                         "reference_raw": reference, "error_lsb": error,
                         "within_tolerance": abs(error) <= tolerance})
    return rows


def run(kind):
    description = ("Compare tb_main four-antenna I/Q snapshots against its CPU reference"
                   if kind == "main" else
                   "Compare tb_jam_gen four real DAC channels against an analytic reference")
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--stimulus-csv", required=True,
                        help="exact test-bench inputs exported by export_arraygen_tb.py")
    parser.add_argument("--input-csv", help="actual HW or C-simulation snapshots in the documented format")
    parser.add_argument("--output", default=f"arraygen_{kind}_comparison.csv")
    if kind == "main":
        parser.add_argument("--rmse-limit", type=float, default=10.0,
                            help="limit for real AND imaginary RMSE in DAC counts; C++ default: 10")
    else:
        parser.add_argument("--tolerance-lsb", type=float, default=3.0,
                            help="per-channel limit in DAC counts; new criterion, default: 3")
    args = parser.parse_args()
    if args.input_csv is None:
        parser.error("hardware capture is not wired in the current FPGA design: fp_arraygen has "
                     "ap_start=0 and no FIFO input/output capture; jam_gen_loop is not instantiated. "
                     "Supply --input-csv from an actual acquisition or C-simulation")
    limit = args.rmse_limit if kind == "main" else args.tolerance_lsb
    if not math.isfinite(limit) or limit < 0:
        parser.error("comparison limit must be finite and nonnegative")
    if os.path.realpath(args.output) in {os.path.realpath(args.input_csv),
                                       os.path.realpath(args.stimulus_csv)}:
        parser.error("--output must differ from input and stimulus files")
    try:
        expected = main_reference(args.stimulus_csv) if kind == "main" else jam_reference(args.stimulus_csv)
        captures = load_capture(args.input_csv, kind, len(expected))
        rows = compare(captures, expected, kind, limit)
    except (OSError, ValueError, TypeError, OverflowError, struct.error) as exc:
        parser.error(str(exc))
    with open(args.output, "w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    if kind == "main":
        errors = {part: [row["error_lsb"] for row in rows if row["component"] == part]
                  for part in ("i", "q")}
        rmses = {part: math.sqrt(sum(value * value for value in values) / len(values))
                 for part, values in errors.items()}
        passed = all(value <= limit for value in rmses.values())
        print(f"tb_main: {'PASS' if passed else 'FAIL'}; RMSE I={rmses['i']:.6f}, "
              f"Q={rmses['q']:.6f}; limit {limit:g} DAC counts")
        print("Verdict uses aggregate RMSE as in C++; within_tolerance is a per-component diagnostic")
    else:
        passed = all(row["within_tolerance"] for row in rows)
        print(f"tb_jam_gen: {'PASS' if passed else 'FAIL'}; limit {limit:g} DAC counts per channel")
        print("Analytic reference and acceptance limit added here; original tb_jam_gen only prints samples")
    maximum = max(abs(row["error_lsb"]) for row in rows)
    print(f"{len(captures)} snapshots, 4 antennas; max error {maximum:.6f} DAC counts; saved to {args.output}")
    print("CSV comparison only; no hardware accessed")
    if not passed:
        for row in [row for row in rows if not row["within_tolerance"]][:16]:
            print(f"FAIL sample {row['sample']}, antenna {row['antenna']} {row['component']}: "
                  f"actual={row['actual_raw']}, ideal={row['reference_raw']}, error={row['error_lsb']}")
        raise SystemExit(1)
