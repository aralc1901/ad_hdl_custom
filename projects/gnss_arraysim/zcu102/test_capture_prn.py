"""PRN reference, capture protocol and comparison tests; no board required."""

import contextlib
import csv
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, call, patch

import capture_prn as prn


class PrnComparisonTests(unittest.TestCase):
    def test_testbench_pattern_and_odd_memory_packing(self):
        chips = prn.testbench_chips()
        self.assertEqual(len(chips), 1023)
        self.assertEqual(chips[:8], [(127, 0), (-127, 31), (63, -127), (0, 127),
                                    (-64, -33), (91, -80), (-128, 64), (127, 31)])
        self.assertEqual(list(prn.packed_chip_words([(127, 0), (-128, 64), (63, -127)])),
                         [0x4080007F, 0x0000813F])

    def test_sample_before_increment_fractional_code_step_and_wrap(self):
        reference = prn.PrnReference([(127, 0), (0, 127), (-128, 64)],
                                     1.25, 0.5, 0, 0, 4e6)
        phases, indices, ideals = [], [], []
        for _ in range(5):
            phases.append(reference.prn_phase)
            index, ideal = reference.next_sample()
            indices.append(index)
            ideals.append(ideal)
        self.assertEqual(phases, [0.5, 1.75, 0, 1.25, 2.5])
        self.assertEqual(indices, [0, 1, 0, 1, 2])
        self.assertEqual(ideals[0], 1 + 0j)
        self.assertEqual(ideals[-1], complex(-128 / 127, 64 / 127))

    def test_positive_and_negative_doppler_wrap(self):
        for doppler, expected in [(1, [1, 1j, -1, -1j]),
                                  (-1, [1, -1j, -1, 1j])]:
            with self.subTest(doppler=doppler):
                reference = prn.PrnReference([(127, 0)], 1, 0, doppler, 0, 4)
                for value in expected:
                    _, ideal = reference.next_sample()
                    self.assertLess(abs(ideal - value), 5e-7)
                    self.assertGreaterEqual(reference.carrier_phase, 0)
                    self.assertLessEqual(reference.carrier_phase, prn.TWO_PI)

    def test_continuation_recreates_persistent_float32_state(self):
        chips = prn.testbench_chips()
        full = prn.PrnReference(chips, 0.25575, 6.5, 2500, 0.37, 4e6)
        expected = [full.next_sample() for _ in range(4096)]
        actual = []
        code_phase, carrier_phase = 6.5, 0.37
        for _ in range(4):
            reference = prn.PrnReference(chips, 0.25575, code_phase, 2500, carrier_phase, 4e6)
            actual.extend(reference.next_sample() for _ in range(1024))
            code_phase, carrier_phase = reference.prn_phase, reference.carrier_phase
        self.assertEqual(actual, expected)
        self.assertEqual((code_phase, carrier_phase), (full.prn_phase, full.carrier_phase))

    def test_reference_matches_original_cpp_golden_samples(self):
        # Exported from the original gnss_prn_reference in tb_gnss_prn.cc,
        # using its 1023 chips and parameters. Later samples expose any
        # accidental change from float32 to double phase accumulation.
        golden = {
            0: (6, complex(-1.1218999050955996, 0.10537144998320741)),
            2: (7, complex(0.8394055234585331, 0.5958023886755945)),
            1023: (268, complex(-0.755369356739487, -0.2688799372536839)),
            2048: (530, complex(-1.227742677479418, 0.0779162675037981)),
            4095: (30, complex(-0.024554954051774214, -0.7067022387777723)),
        }
        reference = prn.PrnReference(prn.testbench_chips(), 0.25575, 6.5, 2500, 0.37, 4e6)
        for index in range(4096):
            chip, ideal = reference.next_sample()
            if index in golden:
                expected_chip, expected_ideal = golden[index]
                self.assertEqual(chip, expected_chip)
                self.assertLess(abs(ideal - expected_ideal), 2e-15)
        self.assertEqual(reference.prn_phase, 31.015789031982422)
        self.assertEqual(reference.carrier_phase, 3.8883121013641357)

    def test_tolerance_against_unquantized_ideal(self):
        # 63/127 is not exactly representable in Q2.14. Quantizing the ideal
        # first would incorrectly accept a value 3 LSB below floor(ideal).
        for raw, accepted in [(8124, False), (8125, True)]:
            reference = prn.PrnReference([(63, 0)], 1, 0, 0, 0, 4e6)
            row = prn.comparison_rows([raw], reference, 3)[0]
            self.assertAlmostEqual(row["error_i_lsb"], raw - 63 * 16384 / 127)
            self.assertEqual(row["within_tolerance"], accepted)
        for raw, accepted in [(16381, True), (16380, False)]:
            reference = prn.PrnReference([(127, 0)], 1, 0, 0, 0, 4e6)
            self.assertEqual(prn.comparison_rows([raw], reference, 3)[0]["within_tolerance"],
                             accepted)

    def test_offline_cli_pass_fail_and_saved_comparison(self):
        samples = [(16384, 0), (-16384, 0), (0, 16384), (0, -16384)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chips, source, output = (root / name for name in
                                     ("chips.csv", "capture.csv", "comparison.csv"))
            chips.write_text("127,0\n-127,0\n0,127\n0,-127\n", encoding="utf-8")
            for corrupt in (False, True):
                with self.subTest(corrupt=corrupt):
                    with source.open("w", newline="", encoding="utf-8") as stream:
                        writer = csv.writer(stream)
                        writer.writerow(["sample", "word_hex", "i_raw", "q_raw"])
                        for index, (i, q) in enumerate(samples):
                            if corrupt and index == 2:
                                q -= 8
                            word = (i & 0xFFFF) | ((q & 0xFFFF) << 16)
                            writer.writerow([index, f"0x{word:08x}", i, q])
                    argv = ["capture_prn.py", "--chips-csv", str(chips), "--input-csv",
                            str(source), "--samples", "4", "--sample-step", "1",
                            "--fs-hz", "4000000", "--output", str(output)]
                    stdout = io.StringIO()
                    with patch("sys.argv", argv), contextlib.redirect_stdout(stdout), \
                            patch.object(prn, "capture_words") as capture:
                        if corrupt:
                            with self.assertRaises(SystemExit) as failure:
                                prn.main()
                            self.assertEqual(failure.exception.code, 1)
                        else:
                            prn.main()
                        capture.assert_not_called()
                    self.assertIn("gnss_prn: FAIL" if corrupt else "gnss_prn: PASS",
                                  stdout.getvalue())
                    self.assertIn("Next --prn-phase-start 0 --carrier-phase-start 0",
                                  stdout.getvalue())
                    with output.open(newline="", encoding="utf-8") as stream:
                        rows = list(csv.DictReader(stream))
                    self.assertEqual(len(rows), 4)
                    self.assertEqual(rows[2]["within_tolerance"], str(not corrupt))
                    self.assertEqual(float(rows[2]["q_ref_value"]), 1)

    def test_invalid_parameters_rejected_before_hardware(self):
        common = ["capture_prn.py", "--testbench-chips", "--samples", "1",
                  "--sample-step", "0.25575", "--fs-hz", "4000000"]
        cases = [(["--prn-phase-start", "1"], "provide both"),
                 (["--prn-phase-start", "-1", "--carrier-phase-start", "0"], "outside"),
                 (["--sample-step", "1e-50"], "remain positive"),
                 (["--fs-hz", "1e-50"], "remain positive"),
                 (["--fs-hz", "3e38", "--doppler-hz", "1e38"], "outside float32"),
                 (["--prn-phase-start", "nan", "--carrier-phase-start", "0"], "finite"),
                 (["--tolerance-lsb", "-1"], "nonnegative"),
                 (["--samples", "4096"], "1..1024")]
        for options, error in cases:
            with self.subTest(options=options), patch("sys.argv", common + options), \
                    patch.object(prn, "capture_words") as capture:
                with self.assertRaisesRegex(SystemExit, error):
                    prn.main()
                capture.assert_not_called()

    def test_continued_capture_uses_reference_phases_and_preserves_init_registers(self):
        with tempfile.TemporaryDirectory() as directory:
            chips, output = (Path(directory) / name for name in ("chips.csv", "out.csv"))
            chips.write_text("127,0\n-127,0\n", encoding="utf-8")
            argv = ["capture_prn.py", "--chips-csv", str(chips), "--samples", "1",
                    "--sample-step", "1", "--fs-hz", "4000000", "--prn-phase-start", "1",
                    "--carrier-phase-start", "0", "--output", str(output)]
            stdout = io.StringIO()
            with patch("sys.argv", argv), contextlib.redirect_stdout(stdout), \
                    patch.object(prn, "capture_words", return_value=([0x0000C000], 0x0801, 6)) as capture:
                prn.main()
            self.assertIn("gnss_prn: PASS", stdout.getvalue())
            with output.open(newline="", encoding="utf-8") as stream:
                row = next(csv.DictReader(stream))
            self.assertEqual(row["chip_index"], "1")
            self.assertEqual(row["i_ref_value"], "-1.0")
            # The start options describe persistent state, not initial registers.
            params = capture.call_args.args[2]
            self.assertEqual(params[1], prn.float32_bits(0))
            self.assertEqual(params[3], prn.float32_bits(0))

    def test_hardware_protocol_loads_chips_and_float_registers(self):
        generator, bram, gpio = MagicMock(), MagicMock(), MagicMock()
        generator.read.side_effect = [0x4, 0x6]
        gpio.read.side_effect = [0x1000, 0x0802]
        bram.read.side_effect = [0x00004000, 0xFFFF8000]
        args = SimpleNamespace(samples=2, timeout=1)
        params = [0x3F000000, 0, 0, 0, 0x4A742400]
        with patch.object(prn, "Window", side_effect=[generator, bram, gpio]) as window, \
                patch.object(prn.os, "open", return_value=42), \
                patch.object(prn.os, "close") as close:
            words, state, hls_status = prn.capture_words(
                args, [(127, 0), (-128, 64), (63, -127)], params)
        self.assertEqual(words, [0x00004000, 0xFFFF8000])
        self.assertEqual((state, hls_status), (0x0802, 0x6))
        self.assertEqual(window.call_args_list,
                         [call(42, prn.PRN_BASE, 0x4000), call(42, prn.BRAM_BASE),
                          call(42, prn.GPIO_BASE)])
        generator.write.assert_has_calls([call(0x2000, 0x4080007F), call(0x2004, 0x0000813F),
                                          call(0x10, 2), call(0x18, 3),
                                          *[call(offset, value) for offset, value in
                                            zip((0x20, 0x28, 0x30, 0x38, 0x40), params)],
                                          call(0, 1)])
        self.assertEqual(gpio.write.call_args_list[-3:],
                         [call(0, 2 << 16), call(0, (2 << 16) | 1), call(0, 2 << 16)])
        for mapping in (generator, bram, gpio):
            mapping.close.assert_called_once()
        close.assert_called_once_with(42)


if __name__ == "__main__":
    unittest.main()
