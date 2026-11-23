"""Numerical and offline CLI checks; no FPGA or HLS installation required."""

import contextlib
import csv
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capture_tone as tone


class ToneComparisonTests(unittest.TestCase):
    def test_increment_before_sample_wrap_and_negative_amplitude(self):
        samples = list(tone.jam_tone_reference(4, 8192, 0x40000000, 0))
        self.assertEqual([phase for phase, _ in samples],
                         [0x40000000, 0x80000000, 0xC0000000, 0])
        for (_, actual), expected in zip(samples, [0.5j, -0.5, -0.5j, 0.5]):
            self.assertAlmostEqual(abs(actual - expected), 0, places=14)
        phase, actual = next(tone.jam_tone_reference(1, -8192, 16, 0xFFFFFFF0))
        self.assertEqual(phase, 0)
        self.assertEqual(actual, -0.5)

    def test_continuity_across_capture_boundaries(self):
        full = list(tone.jam_tone_reference(4096, 13107, 107374182, 0))
        chunks = []
        phase = 0
        for _ in range(4):
            chunk = list(tone.jam_tone_reference(1024, 13107, 107374182, phase))
            chunks.extend(chunk)
            phase = chunk[-1][0]
        self.assertEqual(chunks, full)
        self.assertEqual(phase, 1717985280)

    def test_tolerance_uses_unquantized_ideal(self):
        # At pi/4 the ideal components are 4096/sqrt(2) = 2896.3093757 LSB.
        # 2893 is within 3 LSB of floor(ideal), but fails the C++ ideal test.
        word = (2896 << 16) | 2893
        row = tone.comparison_rows([word], 4096, 0x20000000, 0, 3)[0]
        self.assertEqual(row["i_ref_raw"], 2896)
        self.assertAlmostEqual(row["error_i_lsb"], -3.309375740099, places=9)
        self.assertFalse(row["within_tolerance"])
        row = tone.comparison_rows([(2896 << 16) | 2894], 4096, 0x20000000, 0, 3)[0]
        self.assertTrue(row["within_tolerance"])
        # Exactly 3 LSB is accepted; 4 LSB is rejected.
        for error, accepted in [(3, True), (4, False)]:
            row = tone.comparison_rows([8192 + error], 8192, 0, 0, 3)[0]
            self.assertEqual(row["within_tolerance"], accepted)

    @staticmethod
    def write_csv(path, samples):
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["sample", "word_hex", "i_raw", "q_raw"])
            for index, (i_raw, q_raw) in enumerate(samples):
                word = ((q_raw & 0xFFFF) << 16) | (i_raw & 0xFFFF)
                writer.writerow([index, f"0x{word:08x}", i_raw, q_raw])

    def test_offline_cli_pass_fail_and_saved_evidence(self):
        samples = [(0, 8192), (-8192, 0), (0, -8192), (8192, 0)]
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "capture.csv"
            output = Path(directory) / "comparison.csv"
            for corrupt in (False, True):
                with self.subTest(corrupt=corrupt):
                    self.write_csv(source, [(8, 8192), *samples[1:]] if corrupt else samples)
                    argv = ["capture_tone.py", "--input-csv", str(source), "--samples", "4",
                            "--amplitude-raw", "8192", "--phase-step", "0x40000000",
                            "--phase-start", "0", "--output", str(output)]
                    stdout = io.StringIO()
                    with patch("sys.argv", argv), contextlib.redirect_stdout(stdout), \
                            patch.object(tone, "capture_words", side_effect=AssertionError("hardware accessed")):
                        if corrupt:
                            with self.assertRaises(SystemExit) as failure:
                                tone.main()
                            self.assertEqual(failure.exception.code, 1)
                        else:
                            tone.main()
                    self.assertIn("jam_tone: FAIL" if corrupt else "jam_tone: PASS",
                                  stdout.getvalue())
                    with output.open(newline="", encoding="utf-8") as stream:
                        rows = list(csv.DictReader(stream))
                    self.assertEqual(len(rows), 4)
                    self.assertEqual(rows[0]["within_tolerance"], str(not corrupt))
                    self.assertAlmostEqual(float(rows[0]["q_ref_value"]), 0.5)

    def test_csv_rejects_missing_samples_and_inconsistent_packing(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "capture.csv"
            self.write_csv(source, [(-1, -2)])
            self.assertEqual(tone.read_capture_csv(source, 1), [0xFFFEFFFF])
            with self.assertRaisesRegex(ValueError, "expected 2 samples, found 1"):
                tone.read_capture_csv(source, 2)
            source.write_text("sample,word_hex,i_raw,q_raw\n0,0xfffeffff,1,-2\n",
                              encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "packed word and I/Q disagree"):
                tone.read_capture_csv(source, 1)


if __name__ == "__main__":
    unittest.main()
