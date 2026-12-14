#!/usr/bin/env python3
"""Run GNSS ArraySim ZCU102 hardware checks once after a fresh PL boot."""
import argparse
import csv
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parent
if not (ROOT / "capture_tone.py").exists():
    sys.path.insert(0, str(ROOT.parent / "zcu102"))
from capture_tone import Window


def rows(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--skip-tone", action="store_true",
                        help="use when PL has already run the tone generator")
    parser.add_argument("--skip-prn", action="store_true",
                        help="use when PL has already run the PRN generator")
    args = parser.parse_args()
    if os.geteuid() != 0 or not Path("/dev/mem").exists():
        parser.error("run as root on the target with /dev/mem available")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    report = {"utc": datetime.now(timezone.utc).isoformat(), "tests": {}}

    def run(name, script, options):
        source = ROOT / script
        if not source.exists():
            source = ROOT.parent / "zcu102" / script
        result = subprocess.run([sys.executable, str(source), *options],
                                capture_output=True, text=True, timeout=30,
                                check=False)
        (args.output_dir / f"{name}.log").write_text(
            result.stdout + result.stderr, encoding="utf-8")
        report["tests"][name] = {"pass": result.returncode == 0,
                                 "exit_code": result.returncode}
        if result.returncode:
            raise RuntimeError(f"{name} failed; see {name}.log")

    try:
        if not args.skip-tone:
            tone = args.output_dir / "tone.csv"
            run("tone", "capture_tone.py", ["--samples", "128",
                "--amplitude-raw", "4096", "--phase-step", "42949673",
                "--phase-start", "0", "--tolerance-lsb", "8",
                "--sample-rate-hz", "100000000", "--output", str(tone)])
            assert len(rows(tone)) == 128

        if not args.skip-prn:
            chips = args.output_dir / "chips.csv"
            chips.write_text("127,0\n-127,0\n0,127\n0,-127\n", encoding="utf-8")
            prn = args.output_dir / "prn.csv"
            run("prn", "capture_prn.py", ["--chips-csv", str(chips),
                "--samples", "64", "--sample-step", "1", "--fs-hz", "100000000",
                "--output", str(prn)])
            data = rows(prn)
            assert len(data) == 64
            expected = ((16384, 0), (-16384, 0), (0, 16384), (0, -16384))
            error = max(max(abs(int(row["i_raw"]) - expected[index % 4][0]),
                            abs(int(row["q_raw"]) - expected[index % 4][1]))
                        for index, row in enumerate(data))
            report["tests"]["prn"]["max_error_lsb"] = error
            if error > 8:
                raise AssertionError(f"PRN reference mismatch: {error} LSB")

        gaussian = args.output_dir / "gaussian.csv"
        run("gaussian", "capture_gaussian.py", ["--samples", "1024",
            "--amplitude-raw", "4096", "--seed", "0x12345678",
            "--output", str(gaussian)])
        data = rows(gaussian)
        assert len(data) == 1024
        values = [complex(float(row["i_value"]), float(row["q_value"]))
                  for row in data]
        mean = sum(values) / len(values)
        rms = math.sqrt(sum(abs(value) ** 2 for value in values) / len(values))
        report["tests"]["gaussian"].update(mean_i=mean.real, mean_q=mean.imag,
                                             rms=rms)
        # This only detects a stuck/empty stream; statistical quality needs
        # longer, independent testing (the source repo reports correlation faults).
        if not 0.01 < rms < 1.0:
            raise AssertionError(f"Gaussian stream RMS outside smoke range: {rms}")

        fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
        try:
            arraygen = Window(fd, 0x87090000)
            try:
                mode = arraygen.read(0x10) & 0xFF
                report["tests"]["arraygen_registers"] = {
                    "pass": True, "mode": mode,
                    "scope": "AXI-Lite readback only; beam suite is run separately"}
            finally:
                arraygen.close()
        finally:
            os.close(fd)
        report["tests"]["arraygen_datapath"] = {
            "pass": None, "status": "SKIP: run capture_beam.py --mode suite after PL reset"}
    except (AssertionError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        report["error"] = str(exc)
        print(f"FAIL: {exc}", file=sys.stderr)
    finally:
        (args.output_dir / "report.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if "error" in report:
        return 1
    print(f"PASS: hardware smoke checks; report: {args.output_dir / 'report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
