"""ArrayGen numerical models, CSV integrity and acceptance criteria; no FPGA."""

import contextlib
import csv
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import arraygen_reference as arraygen
import export_arraygen_tb as exporter


class ArrayGenTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def write(self, name, rows):
        path = self.root / name
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
        return path

    @staticmethod
    def main_stimulus(index=0, x=(3, -2), weights=((1, 0), (0, 1), (-1, 0), (0.5, -0.5))):
        row = {"sample": index, "x_i": x[0], "x_q": x[1], "mode": 0, "output_scale": 1}
        row.update(zip(arraygen.weight_columns(), [part for weight in weights for part in weight]))
        return row

    @staticmethod
    def jam_stimulus(index=0, step=0, amplitude=1000, weights=None):
        row = {"sample": index, "phase_start": 0, "phase_step": step, "amplitude_raw": amplitude}
        values = weights if weights is not None else [1024, 0] * 4
        row.update(zip([name + "_raw" for name in arraygen.weight_columns()], values))
        return row

    @staticmethod
    def capture(index, values, kind):
        word = sum((value & 0xFFFF) << (16 * component) for component, value in enumerate(values))
        return {"sample": index, "word_hex": hex(word),
                **dict(zip(arraygen.capture_columns(kind), values))}

    def test_main_complex_multiply_and_cpu_truncation(self):
        stimulus = self.write("stimulus.csv", [self.main_stimulus()])
        self.assertEqual(arraygen.main_reference(stimulus), [[3, -2, 2, 3, -3, 2, 0, -2]])
        # C++ truncates a negative weight toward zero, unlike AP_TRN in the DUT.
        row = self.main_stimulus(weights=[(1.0006, -0.5006)] * 4)
        stimulus = self.write("fractional.csv", [row])
        self.assertEqual(arraygen.main_reference(stimulus), [[2, -3] * 4])

    def test_original_cpp_exported_samples(self):
        # Captured from the unmodified test benches via temporary CSV hooks.
        weights = [(1.3876372575759888, 0.38492396473884583),
                   (-3.6139199733734131, 0.91803944110870361),
                   (-1.0193551778793335, -2.0113973617553711),
                   (-0.1345350593328476, 1.8174681663513184)]
        stimulus = self.write("main_cpp.csv", [self.main_stimulus(x=(-11, 13), weights=weights)])
        self.assertEqual(arraygen.main_reference(stimulus),
                         [[-20, 13, 27, -57, 37, 8, -22, -21]])
        stimulus = self.write("jam_cpp.csv", [self.jam_stimulus(
            step=107374182, amplitude=14745,
            weights=[-356, 960, 1023, 0, -356, -961, 1023, -1])])
        expected = arraygen.jam_reference(stimulus)
        actual = [self.capture(0, [-7224, 14548, -2898, 14551], "jam")]
        self.assertTrue(all(row["within_tolerance"] for row in
                            arraygen.compare(actual, expected, "jam", 3)))

    def test_main_weight_and_dac_clipping(self):
        row = self.main_stimulus(x=(2047, 2047), weights=[(100, 100)] * 4)
        stimulus = self.write("clipped.csv", [row])
        self.assertEqual(arraygen.main_reference(stimulus), [[0, 32767] * 4])
        row.update(x_i=-2048, x_q=-2048)
        stimulus = self.write("negative.csv", [row])
        self.assertEqual(arraygen.main_reference(stimulus), [[0, -32768] * 4])

    def test_main_refuses_unknown_scale_mode_or_adc_wrap(self):
        for changes in ({"mode": 1}, {"output_scale": 2}, {"x_i": 2048},
                        {"x_q": -2049}, {"x_i": 1.5}, {"w0_re": "nan"}):
            with self.subTest(changes=changes):
                row = self.main_stimulus()
                row.update(changes)
                with self.assertRaises(ValueError):
                    arraygen.main_reference(self.write("invalid.csv", [row]))

    def test_jam_nco_advances_before_sample_and_wraps(self):
        weights = [1024, 0, 0, 1024, -1024, 0, 0, -1024]
        stimulus = self.write("jam.csv", [self.jam_stimulus(n, 0x40000000, 16384, weights)
                                           for n in range(4)])
        expected = [[0, -16384, 0, 16384], [-16384, 0, 16384, 0],
                    [0, 16384, 0, -16384], [16384, 0, -16384, 0]]
        for actual, ideal in zip(arraygen.jam_reference(stimulus), expected):
            for value, reference in zip(actual, ideal):
                self.assertAlmostEqual(value, reference, places=9)

    def test_jam_output_clips_and_retains_fractional_reference(self):
        stimulus = self.write("jam.csv", [self.jam_stimulus(
            amplitude=16384, weights=[2048, 0, -2048, 0, 32767, 0, -32768, 0])])
        self.assertEqual(arraygen.jam_reference(stimulus), [[32767, -32768, 32767, -32768]])
        rows = [self.jam_stimulus(0, 0x20000000)]
        values = arraygen.jam_reference(self.write("fractional.csv", rows))[0]
        self.assertAlmostEqual(values[0], 707.1067811865476)

    def test_snapshot_width_signedness_and_count(self):
        values = [-32768, 32767, -1, 2, -3, 4, -5, 6]
        path = self.write("capture.csv", [self.capture(0, values, "main")])
        self.assertEqual(len(arraygen.load_capture(path, "main", 1)), 1)
        with self.assertRaisesRegex(ValueError, "expected 2 snapshots"):
            arraygen.load_capture(path, "main", 2)
        corrupt = self.capture(0, values, "main")
        corrupt["ch2_q_raw"] = 9
        with self.assertRaisesRegex(ValueError, "disagree"):
            arraygen.load_capture(self.write("corrupt.csv", [corrupt]), "main", 1)
        corrupt = self.capture(0, values[:4], "jam")
        corrupt["word_hex"] = hex(1 << 64)
        with self.assertRaisesRegex(ValueError, "64 bits"):
            arraygen.load_capture(self.write("wide.csv", [corrupt]), "jam", 1)

    def test_indices_empty_csv_and_jam_configuration_change(self):
        row = self.main_stimulus(index=1)
        with self.assertRaisesRegex(ValueError, "consecutive"):
            arraygen.main_reference(self.write("index.csv", [row]))
        path = self.write("empty.csv", [self.main_stimulus()])
        path.write_text(path.read_text().splitlines()[0] + "\n")
        with self.assertRaisesRegex(ValueError, "empty"):
            arraygen.main_reference(path)
        rows = [self.jam_stimulus(), self.jam_stimulus(index=1, amplitude=2000)]
        with self.assertRaisesRegex(ValueError, "constant parameters"):
            arraygen.jam_reference(self.write("changed.csv", rows))

    def test_main_cli_uses_cpp_aggregate_rmse_for_both_components(self):
        stimulus = self.write("stimulus.csv", [self.main_stimulus(n, x=(0, 0)) for n in range(2)])
        for component, error, passed in [(0, 11, True), (0, 31, False), (1, 31, False)]:
            with self.subTest(component=component, error=error):
                values = [0] * 8
                values[component] = error
                actual = self.write("actual.csv", [self.capture(0, values, "main"),
                                                    self.capture(1, [0] * 8, "main")])
                output = self.root / "comparison.csv"
                argv = ["capture_arraygen_main.py", "--stimulus-csv", str(stimulus),
                        "--input-csv", str(actual), "--output", str(output)]
                stdout = io.StringIO()
                with patch("sys.argv", argv), contextlib.redirect_stdout(stdout):
                    if passed:
                        arraygen.run("main")
                    else:
                        with self.assertRaises(SystemExit) as failure:
                            arraygen.run("main")
                        self.assertEqual(failure.exception.code, 1)
                self.assertIn("tb_main: PASS" if passed else "tb_main: FAIL", stdout.getvalue())
                with output.open(newline="") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual(len(rows), 16)
                self.assertEqual(rows[component]["within_tolerance"], "False")

    def test_jam_cli_threshold_and_failed_csv_preserved(self):
        stimulus = self.write("stimulus.csv", [self.jam_stimulus()])
        for error, passed in [(3, True), (4, False)]:
            actual = self.write("actual.csv", [self.capture(0, [1000 + error, 1000, 1000, 1000], "jam")])
            output = self.root / "comparison.csv"
            argv = ["capture_arraygen_jam.py", "--stimulus-csv", str(stimulus),
                    "--input-csv", str(actual), "--output", str(output)]
            stdout = io.StringIO()
            with patch("sys.argv", argv), contextlib.redirect_stdout(stdout):
                if passed:
                    arraygen.run("jam")
                else:
                    with self.assertRaises(SystemExit) as failure:
                        arraygen.run("jam")
                    self.assertEqual(failure.exception.code, 1)
            self.assertTrue(output.exists())
            self.assertIn("tb_jam_gen: PASS" if passed else "tb_jam_gen: FAIL", stdout.getvalue())

    def test_no_fake_hardware_access_or_input_overwrite(self):
        for kind in ("main", "jam"):
            with self.subTest(kind=kind), patch("sys.argv", ["capture", "--stimulus-csv", "unused.csv"]), \
                    contextlib.redirect_stderr(io.StringIO()), patch.object(arraygen, "read_csv") as reader:
                with self.assertRaises(SystemExit) as failure:
                    arraygen.run(kind)
                self.assertEqual(failure.exception.code, 2)
                reader.assert_not_called()
        source = self.root / "capture.csv"
        source.write_text("untouched\n")
        argv = ["capture", "--stimulus-csv", "unused.csv", "--input-csv", str(source),
                "--output", str(source)]
        with patch("sys.argv", argv), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                arraygen.run("main")
        self.assertEqual(source.read_text(), "untouched\n")

    def test_export_refuses_writes_in_original_source_tree(self):
        source = self.root / "original"
        for output in (source, source / "exports"):
            args = SimpleNamespace(source_dir=source, output_dir=output)
            with self.assertRaisesRegex(ValueError, "outside"):
                exporter.export(args)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            exporter.insert_once("changed source", "missing marker", "new code")


if __name__ == "__main__":
    unittest.main()
