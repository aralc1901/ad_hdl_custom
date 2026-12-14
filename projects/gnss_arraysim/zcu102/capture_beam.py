#!/usr/bin/env python3
"""Capture tone/gaussian/prn -> ArrayGen -> aligned four-antenna sum.

Uses beam_bd.tcl MMIO, or --input-csv for offline comparison. Configuration
records persistent source states BEFORE the run; zero phases require PL reset.
Only Python's standard library is needed on the board.
"""
import argparse
import copy
import csv
import json
import math
import os
from pathlib import Path
import time

from capture_tone import Window, signed16, jam_tone_reference
from capture_gaussian import GaussianReference
from capture_prn import PrnReference, testbench_chips, packed_chip_words, float32_bits
from arraygen_reference import float32, capture_columns, load_capture, compare

KINDS = ('tone', 'gaussian', 'prn')
GENERATORS = dict(zip(KINDS, (0x87000000, 0x87030000, 0x87060000)))
ARRAYS = dict(zip(KINDS, (0x87090000, 0x870a0000, 0x870b0000)))
GPIO, BRAM = 0x870c0000, 0x870d0000
POSITIONS = [[.0476, .0476, 0], [.0476, -.0476, 0],
             [-.0476, -.0476, 0], [-.0476, .0476, 0]]


def active_sources(mode):
    if mode not in (*KINDS, 'all'):
        raise ValueError('mode must be tone, gaussian, prn or all')
    return KINDS if mode == 'all' else (mode,)


def finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('configuration numbers must be finite')
    return value


def integer(value, low, high):
    finite(value)
    if not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f'expected integer in [{low}, {high}], found {value!r}')
    return value


def steering(config, source):
    """Convention from tb_jam_gen: +phase, azimuth from +Y towards +X."""
    positions = config.get('positions_m', POSITIONS)
    if len(positions) != 4 or any(len(row) != 3 for row in positions):
        raise ValueError('positions_m must contain four [x,y,z] positions')
    fc = finite(config.get('carrier_hz', 1575420000.0))
    if fc <= 0:
        raise ValueError('carrier_hz must be positive')
    az, el = (math.radians(finite(source[name])) for name in ('azimuth_deg', 'elevation_deg'))
    if not -math.pi / 2 <= el <= math.pi / 2:
        raise ValueError('elevation_deg must be in [-90,90]')
    direction = (math.cos(el)*math.sin(az), math.cos(el)*math.cos(az), math.sin(el))
    weights = []
    for position in positions:
        phase = 2*math.pi*fc/299792458.0 * sum(finite(x)*u for x, u in zip(position, direction))
        # AXI float -> HLS ap_fixed<16,6,AP_TRN>: floor, including negatives.
        weights.append(tuple(math.floor(float32(x)*1024) for x in (math.cos(phase), math.sin(phase))))
    return weights


def validate(config, mode):
    for kind in active_sources(mode):
        source = config[kind]
        steering(config, source)
        if kind in ('tone', 'gaussian'):
            integer(source['amplitude_raw'], -32768, 32767)
        if kind == 'tone':
            integer(source['phase_step'], 0, 0xffffffff)
            integer(source['phase_start'], 0, 0xffffffff)
        elif kind == 'gaussian':
            GaussianReference(source['amplitude_raw'], integer(source['seed'], 0, 0xffffffff),
                              source.get('lfsr1_start'), source.get('lfsr2_start'))
        else:
            chips = source['chips']
            if not 1 <= len(chips) <= 4096 or any(len(chip) != 2 for chip in chips):
                raise ValueError('prn.chips must contain 1..4096 [I,Q] int8 pairs')
            for chip in chips:
                for value in chip:
                    integer(value, -128, 127)
            step, fs, doppler, phase, carrier = [finite(source[key]) for key in
                ('sample_step', 'fs_hz', 'doppler_hz', 'prn_phase_start', 'carrier_phase_start')]
            if not 0 < step <= len(chips) or fs <= 0 or abs(doppler) >= fs/2:
                raise ValueError('invalid PRN step, sample rate or Doppler')
            if not 0 <= phase < len(chips) or not 0 <= carrier < 2*math.pi:
                raise ValueError('invalid PRN initial phases')
            PrnReference(chips, step, phase, doppler, carrier, fs)


def round_dac(numerator):
    """Round /1024 nearest, ties towards zero (HLS AP_RND_ZERO), saturate."""
    magnitude = (abs(numerator) + 511) // 1024
    return max(-32768, min(32767, magnitude if numerator >= 0 else -magnitude))


def project(sample, weights):
    # Generator output wraps as signed Q2.14; adapter discards four low bits.
    i, q = (signed16(math.floor(value*16384)) >> 4 for value in (sample.real, sample.imag))
    values = []
    for re, im in weights:
        values.extend((round_dac(i*re-q*im), round_dac(i*im+q*re)))
    return values


def reference(config, mode, count):
    """Independent ideal generators, explicit interface quantization and sum."""
    validate(config, mode)
    next_config = copy.deepcopy(config)
    branches = {}
    for kind in active_sources(mode):
        source = config[kind]
        weights = steering(config, source)
        if kind == 'tone':
            samples = [value for _, value in jam_tone_reference(count, source['amplitude_raw'],
                       source['phase_step'], source['phase_start'])]
            next_config[kind]['phase_start'] = (source['phase_start']+count*source['phase_step']) & 0xffffffff
        elif kind == 'gaussian':
            model = GaussianReference(source['amplitude_raw'], source['seed'],
                                      source.get('lfsr1_start'), source.get('lfsr2_start'))
            samples = [model.next_sample() for _ in range(count)]
            next_config[kind].update(seed=0, lfsr1_start=model.lfsr1, lfsr2_start=model.lfsr2)
        else:
            model = PrnReference(source['chips'], source['sample_step'], source['prn_phase_start'],
                                 source['doppler_hz'], source['carrier_phase_start'], source['fs_hz'])
            samples = [model.next_sample()[1] for _ in range(count)]
            next_config[kind].update(prn_phase_start=model.prn_phase, carrier_phase_start=model.carrier_phase)
        # Avoid ambiguous wrap discontinuities in an ideal-vs-HLS comparison.
        if any(abs(x.real) >= 1.99 or abs(x.imag) >= 1.99 for x in samples):
            raise ValueError(f'{kind}: signal too close to Q2.14 overflow; reduce amplitude/chips')
        branches[kind] = [project(sample, weights) for sample in samples]
    result = [[max(-32768, min(32767, sum(branch[n][k] for branch in branches.values())))
               for k in range(8)] for n in range(count)]
    return result, next_config


def wait_until(predicate, timeout, message):
    deadline = time.monotonic()+timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError(message + '; reset/reload PL before retrying')
        time.sleep(.001)


def capture(config, mode, count, timeout):
    """Start consumers before producers; only stop after all finite runs drain."""
    fd = os.open('/dev/mem', os.O_RDWR | os.O_SYNC)
    windows = []
    def window(address, size=4096):
        result = Window(fd, address, size)
        windows.append(result)
        return result
    try:
        gpio = window(GPIO)
        brams = [window(BRAM+0x10000*k) for k in range(4)]
        generators = {kind: window(address, 0x4000) for kind, address in GENERATORS.items()}
        # Check before resetting or changing any routing/configuration.
        for kind, generator in generators.items():
            if not generator.read(0) & 4:
                raise RuntimeError(f'{kind} is not idle; reset/reload PL')
        gpio.write(4, 0)
        gpio.write(12, 0xffffffff)
        gpio.write(0, 0x0c)  # route on, synchronous reset of ArrayGen/FIFOs/capture
        mask = sum(1 << KINDS.index(kind) for kind in active_sources(mode))
        control = (count << 16) | (mask << 4) | 4
        gpio.write(0, control)  # release HLS reset before accessing its AXI-Lite slave
        for kind in active_sources(mode):
            source, generator = config[kind], generators[kind]
            generator.write(0, 0)
            generator.write(0x10, count)
            if kind in ('tone', 'gaussian'):
                generator.write(0x18, source['amplitude_raw'] & 0xffff)
                generator.write(0x20, source['phase_step'] if kind == 'tone' else source['seed'])
            else:
                for n, word in enumerate(packed_chip_words(source['chips'])):
                    generator.write(0x2000+4*n, word)
                generator.write(0x18, len(source['chips']))
                for offset, key in zip((0x20, 0x28, 0x30, 0x38, 0x40),
                        ('sample_step', 'prn_phase_start', 'doppler_hz', 'carrier_phase_start', 'fs_hz')):
                    generator.write(offset, float32_bits(source[key]))
            array = window(ARRAYS[kind])
            array.write(0x10, 0)  # AXI weights, no realtime FIFO
            array.write(0x18, float32_bits(1))
            for ant, weight in enumerate(steering(config, source)):
                for part, raw in enumerate(weight):
                    array.write(0x20+12*ant+4*part, float32_bits(raw/1024))
        gpio.write(0, control)
        gpio.write(0, control | 1)
        gpio.write(0, control)
        status = gpio.read(8)
        if status & 0x6000 or not status & 0x1000:
            raise RuntimeError(f'beam capture did not arm: 0x{status:08x}')
        gpio.write(0, control | 0x80)  # start enabled ap_ctrl_chain consumers
        for kind in active_sources(mode):
            generators[kind].write(0, 1)
        def done():
            status = gpio.read(8)
            if status & 0x6000:
                raise RuntimeError(f'beam capture error: 0x{status:08x}')
            return bool(status & 0x800)
        wait_until(done, timeout, 'beam snapshot timeout')
        if gpio.read(8) & 0x7ff != count:
            raise RuntimeError('beam snapshot count mismatch')
        for kind in active_sources(mode):
            wait_until(lambda: bool(generators[kind].read(0) & 4), timeout, f'{kind} completion timeout')
        words = [sum(brams[k].read(4*n) << (32*k) for k in range(4)) for n in range(count)]
        gpio.write(0, 0)  # restore independent generator capture routing
        return words
    finally:
        for mapped in reversed(windows):
            mapped.close()
        os.close(fd)


def write_snapshots(path, words):
    columns = capture_columns('main')
    with open(path, 'w', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(['sample', 'word_hex', *columns])
        for n, word in enumerate(words):
            writer.writerow([n, f'0x{word:032x}', *[signed16(word >> (16*k)) for k in range(8)]])


def run(config, mode, count, output, input_csv, tolerance, timeout):
    expected, next_config = reference(config, mode, count)
    if input_csv:
        captures = load_capture(input_csv, 'main', count)
    else:
        words = capture(config, mode, count, timeout)
        write_snapshots(output, words)  # save measured data before comparing
        captures = load_capture(output, 'main', count)
    rows = compare(captures, expected, 'main', tolerance)
    comparison = Path(str(output)+'.comparison.csv')
    with comparison.open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    metadata = {'configuration': config, 'mode': mode, 'samples': count,
                'input_csv': str(input_csv) if input_csv else None,
                'tolerance_lsb': tolerance,
                'programmed_weights_q6_10': {k: steering(config, config[k]) for k in active_sources(mode)},
                'next_configuration': next_config}
    Path(str(output)+'.json').write_text(json.dumps(metadata, indent=2)+'\n')
    passed = all(row['within_tolerance'] for row in rows)
    print(f"{mode}+arraygen: {'PASS' if passed else 'FAIL'}; {count} snapshots; "
          f"max error={max(abs(r['error_lsb']) for r in rows):g}; tolerance={tolerance:g} DAC counts")
    for row in [r for r in rows if not r['within_tolerance']][:8]:
        print(f"  sample={row['sample']} antenna={row['antenna']} {row['component']}: "
              f"actual={row['actual_raw']} expected={row['reference_raw']} error={row['error_lsb']}")
    print(f'Comparison: {comparison}; configuration/states: {output}.json')
    return passed, next_config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--mode', choices=(*KINDS, 'all', 'suite'), required=True)
    parser.add_argument('--continue', dest='continue_run', action='store_true',
                        help='use next_configuration from --config metadata for a new hardware run')
    parser.add_argument('--samples', type=int, default=1024)
    parser.add_argument('--output', type=Path, default=Path('beam_capture.csv'))
    parser.add_argument('--input-csv', type=Path)
    parser.add_argument('--tolerance-lsb', type=float, help='default 6 per active branch; per I/Q component')
    parser.add_argument('--timeout', type=float, default=10)
    args = parser.parse_args()
    try:
        if args.samples < 1 or (not args.input_csv and args.samples > 1024):
            raise ValueError('samples must be positive; hardware supports 1..1024')
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise ValueError('timeout must be finite and positive')
        if args.tolerance_lsb is not None and (not math.isfinite(args.tolerance_lsb) or args.tolerance_lsb < 0):
            raise ValueError('tolerance must be finite and nonnegative')
        if args.mode == 'suite' and args.input_csv:
            raise ValueError('offline comparison requires one explicit mode')
        config = json.loads(args.config.read_text())
        recorded = config if 'configuration' in config else None
        if args.continue_run:
            if not recorded or args.input_csv:
                raise ValueError('--continue requires capture metadata and a new hardware run')
            config = recorded['next_configuration']
        elif recorded:
            if not args.input_csv:
                raise ValueError('capture metadata requires --input-csv for replay or --continue for new hardware')
            if args.mode != recorded['mode'] or args.samples != recorded['samples']:
                raise ValueError('mode/samples must match the capture metadata')
            config = recorded['configuration']
            if args.tolerance_lsb is None:
                args.tolerance_lsb = recorded['tolerance_lsb']
        if args.tolerance_lsb is not None:
            finite(args.tolerance_lsb)
            if args.tolerance_lsb < 0:
                raise ValueError('tolerance must be nonnegative')
        modes = (*KINDS, 'all') if args.mode == 'suite' else (args.mode,)
        # Validate all modes and protect every input before accessing hardware.
        outputs = [Path(str(args.output)+'.'+mode+'.csv') if args.mode == 'suite' else args.output for mode in modes]
        protected = {p.resolve() for p in (args.config, args.input_csv) if p}
        for output, mode in zip(outputs, modes):
            for target in (output, Path(str(output)+'.json'), Path(str(output)+'.comparison.csv')):
                if target.resolve() in protected:
                    raise ValueError('output files must differ from configuration/input files')
                if not target.parent.is_dir() or target.is_dir():
                    raise ValueError(f'output must be a file in an existing directory: {target}')
            reference(config, mode, args.samples)
        passed = True
        for output, mode in zip(outputs, modes):
            tolerance = args.tolerance_lsb if args.tolerance_lsb is not None else 6*len(active_sources(mode))
            ok, config = run(config, mode, args.samples, output, args.input_csv, tolerance, args.timeout)
            passed &= ok
            if not ok:
                break  # establish each isolated branch before combined capture
        return 0 if passed else 1
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    raise SystemExit(main())
