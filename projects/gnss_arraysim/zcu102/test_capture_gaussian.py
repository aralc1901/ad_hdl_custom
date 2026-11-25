"""Gaussian reference, comparison and MMIO protocol tests; no board required."""

import contextlib
import csv
import io
import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, call, patch

import capture_gaussian as gaussian


class GaussianComparisonTests(unittest.TestCase):
    def test_lfsr_feedback_taps_and_shift(self):
        vectors = {0: 0, 1: 0x80000000, 2: 1, 4: 0x80000002,
                   8: 0x80000004, 32: 0x80000010, 0xFFFFFFFF: 0x7FFFFFFF,
                   0xACE1: 0x5670, 0x29A7: 0x800014D3}
        for start, expected in vectors.items():
            with self.subTest(start=start):
                self.assertEqual(gaussian.lfsr_step(start), expected)

    def test_reference_matches_original_cpp_golden_samples(self):
        # Exported from jam_gaussian_reference in the original test bench:
        # data_t(0.2), seed 0x12345678, 4096 samples.
        golden = {
            0: (complex(0.23385164845565942, 0.28056122300047598),
                0x091A2B3C, 0x23B08196),
            1: (complex(-0.14690888925099774, -0.068798905165268182),
                0x848D159E, 0x91D840CB),
            1023: (complex(-0.12859521646045566, -0.07006617001588426),
                   0x95B8456D, 0x945394B8),
            1024: (complex(-0.054734069131503874, 0.21485467277569203),
                   0x4ADC22B6, 0x4A29CA5C),
            4095: (complex(0.19968069169760305, -0.12110642304123688),
                   0x416EF34D, 0xE9C98241),
        }
        reference = gaussian.GaussianReference(3276, 0x12345678)
        for index in range(4096):
            ideal = reference.next_sample()
            if index in golden:
                expected, lfsr1, lfsr2 = golden[index]
                self.assertLess(abs(ideal - expected), 2e-15)
                self.assertEqual((reference.lfsr1, reference.lfsr2), (lfsr1, lfsr2))

    def test_continuation_and_reseed(self):
        seed = 0x12345678
        full = gaussian.GaussianReference(3276, seed)
        expected = [full.next_sample() for _ in range(4096)]
        reference = gaussian.GaussianReference(3276, seed)
        actual = []
        for _ in range(4):
            actual.extend(reference.next_sample() for _ in range(1024))
            reference = gaussian.GaussianReference(3276, 0, reference.lfsr1, reference.lfsr2)
        self.assertEqual(actual, expected)
        self.assertEqual((reference.lfsr1, reference.lfsr2), (full.lfsr1, full.lfsr2))
        restarted = gaussian.GaussianReference(3276, seed)
        self.assertEqual([restarted.next_sample() for _ in range(1024)], expected[:1024])

    def test_zero_uniform_guard_does_not_change_lfsr_state(self):
        reference = gaussian.GaussianReference(3276, 0, 0, 0)
        expected = (3276 / 16384) * math.sqrt(32 * math.log(2))
        for _ in range(2):
            ideal = reference.next_sample()
            self.assertAlmostEqual(ideal.real, expected)
            self.assertEqual(ideal.imag, 0)
            self.assertEqual((reference.lfsr1, reference.lfsr2), (0, 0))
        # This nonzero seed makes the second LFSR zero in the C++ core too.
        reference = gaussian.GaussianReference(3276, 0x55555555)
        self.assertEqual(reference.next_sample().imag, 0)
        self.assertEqual(reference.lfsr2, 0)

    def test_negative_and_zero_amplitude_preserve_sequence(self):
        positive = gaussian.GaussianReference(3276, 0x12345678)
        negative = gaussian.GaussianReference(-3276, 0x12345678)
        zero = gaussian.GaussianReference(0, 0x12345678)
        for _ in range(8):
            self.assertEqual(positive.next_sample(), -negative.next_sample())
            self.assertEqual(zero.next_sample(), 0j)
            self.assertEqual((zero.lfsr1, zero.lfsr2), (positive.lfsr1, positive.lfsr2))

    def test_tolerance_against_unquantized_ideal(self):
        # After advancing these states, u1=1/4 and u2=0: the ideal raw I is
        # 1000*sqrt(log(4)) = 1177.410... . floor(ideal)-3 must fail.
        for raw, accepted in [(1174, False), (1175, True)]:
            reference = gaussian.GaussianReference(1000, 0, 0x80000000, 0)
            row = gaussian.comparison_rows([raw], reference, 3)[0]
            self.assertAlmostEqual(row["error_i_lsb"], raw - 1000 * math.sqrt(math.log(4)))
            self.assertEqual(row["within_tolerance"], accepted)
        for raw, accepted in [(3, True), (4, False)]:
            reference = gaussian.GaussianReference(0, 1)
            self.assertEqual(gaussian.comparison_rows([raw], reference, 3)[0]["within_tolerance"],
                             accepted)

    def test_offline_cli_pass_fail_and_saved_evidence(self):
        # Actual DUT outputs exported from the C++ test bench with HLS libraries.
        samples = [(3831, 4596), (-2407, -1128), (-828, 3717), (-1395, -1739)]
        with tempfile.TemporaryDirectory() as directory:
            source, output = (Path(directory) / name for name in ("csim.csv", "comparison.csv"))
            for corrupt in (False, True):
                with self.subTest(corrupt=corrupt):
                    with source.open("w", newline="", encoding="utf-8") as stream:
                        writer = csv.writer(stream)
                        writer.writerow(["sample", "word_hex", "i_raw", "q_raw"])
                        for index, (i, q) in enumerate(samples):
                            if corrupt and index == 1:
                                i += 8
                            word = (i & 0xFFFF) | ((q & 0xFFFF) << 16)
                            writer.writerow([index, f"0x{word:08x}", i, q])
                    argv = ["capture_gaussian.py", "--input-csv", str(source), "--samples", "4",
                            "--amplitude-raw", "3276", "--seed", "0x12345678",
                            "--output", str(output)]
                    stdout = io.StringIO()
                    with patch("sys.argv", argv), contextlib.redirect_stdout(stdout), \
                            patch.object(gaussian, "capture_words") as capture:
                        if corrupt:
                            with self.assertRaises(SystemExit) as failure:
                                gaussian.main()
                            self.assertEqual(failure.exception.code, 1)
                        else:
                            gaussian.main()
                        capture.assert_not_called()
                    self.assertIn("jam_gaussian: FAIL" if corrupt else "jam_gaussian: PASS",
                                  stdout.getvalue())
                    self.assertIn("Next --seed 0 --lfsr1-start", stdout.getvalue())
                    self.assertIn("complex RMS", stdout.getvalue())
                    with output.open(newline="", encoding="utf-8") as stream:
                        rows = list(csv.DictReader(stream))
                    self.assertEqual(len(rows), 4)
                    self.assertEqual(rows[1]["within_tolerance"], str(not corrupt))
                    self.assertEqual(rows[0]["lfsr1"], "0x091a2b3c")

    def test_continued_capture_uses_known_states_and_programs_seed_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "continued.csv"
            argv = ["capture_gaussian.py", "--samples", "1", "--amplitude-raw", "3276",
                    "--seed", "0", "--lfsr1-start", "0x95b8456d", "--lfsr2-start",
                    "0x945394b8", "--output", str(output)]
            stdout = io.StringIO()
            with patch("sys.argv", argv), contextlib.redirect_stdout(stdout), \
                    patch.object(gaussian, "capture_words",
                                 return_value=([0x0DC0FC7F], 0x0801, 6)) as capture:
                gaussian.main()
            self.assertIn("jam_gaussian: PASS", stdout.getvalue())
            self.assertEqual(capture.call_args.args[0].seed, 0)
            with output.open(newline="", encoding="utf-8") as stream:
                row = next(csv.DictReader(stream))
            self.assertEqual(row["lfsr1"], "0x4adc22b6")
            self.assertEqual(row["lfsr2"], "0x4a29ca5c")

    def test_invalid_parameters_rejected_before_hardware(self):
        common = ["capture_gaussian.py", "--samples", "1", "--amplitude-raw", "3276",
                  "--seed", "0x12345678"]
        cases = [(["--seed", "0"], "requires both"),
                 (["--seed", "0", "--lfsr1-start", "1"], "requires both"),
                 (["--lfsr1-start", "1", "--lfsr2-start", "2"], "require --seed 0"),
                 (["--seed", "0", "--lfsr1-start", "-1", "--lfsr2-start", "0"], "unsigned"),
                 (["--seed", "0x100000000"], "unsigned"),
                 (["--amplitude-raw", "32768"], "signed 16-bit"),
                 (["--timeout", "nan"], "finite"),
                 (["--timeout", "0"], "positive"),
                 (["--tolerance-lsb", "-1"], "nonnegative"),
                 (["--samples", "4096"], "1..1024")]
        for options, error in cases:
            with self.subTest(options=options), patch("sys.argv", common + options), \
                    patch.object(gaussian, "capture_words") as capture:
                with self.assertRaisesRegex(SystemExit, error):
                    gaussian.main()
                capture.assert_not_called()

    def test_hardware_protocol_programs_seed_amplitude_and_capture(self):
        generator, bram, gpio = MagicMock(), MagicMock(), MagicMock()
        generator.read.side_effect = [0x4, 0x6]
        gpio.read.side_effect = [0x1000, 0x0802]
        bram.read.side_effect = [0x80007FFF, 0x0000FFFF]
        args = SimpleNamespace(samples=2, amplitude_raw=-4096, seed=0x12345678, timeout=1)
        with patch.object(gaussian, "Window", side_effect=[generator, bram, gpio]), \
                patch.object(gaussian.os, "open", return_value=42), \
                patch.object(gaussian.os, "close") as close:
            words, state, hls_status = gaussian.capture_words(args)
        self.assertEqual(words, [0x80007FFF, 0x0000FFFF])
        self.assertEqual((state, hls_status), (0x0802, 0x6))
        self.assertEqual(generator.write.call_args_list,
                         [call(0, 0), call(0x10, 2), call(0x18, 0xF000),
                          call(0x20, 0x12345678), call(0, 1)])
        self.assertEqual(gpio.write.call_args_list[-3:],
                         [call(0, 2 << 16), call(0, (2 << 16) | 1), call(0, 2 << 16)])
        for mapping in (generator, bram, gpio):
            mapping.close.assert_called_once()
        close.assert_called_once_with(42)


if __name__ == "__main__":
    unittest.main()
