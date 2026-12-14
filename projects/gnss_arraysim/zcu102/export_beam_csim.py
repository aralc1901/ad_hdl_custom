#!/usr/bin/env python3
"""Run original external HLS tops in a host cascade, then compare in Python.

No FPGA acquisition, synthesis or changes to the external HLS sources.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

from capture_beam import KINDS, active_sources, reference, steering, run


def export(args):
    config = json.loads(args.config.read_text())
    modes = (*KINDS, 'all') if args.mode == 'suite' else (args.mode,)
    for mode in modes:
        reference(config, mode, args.samples)
    # C simulation starts a fresh process with static accumulators at reset.
    if config['tone']['phase_start'] != 0 or config['gaussian']['seed'] == 0:
        raise ValueError('C simulation requires tone phase_start=0 and nonzero Gaussian seed')
    output = args.output_dir.resolve()
    root = args.source_dir.resolve()
    if output == root or root in output.parents:
        raise ValueError('output directory must be outside external source tree')
    output.mkdir(parents=True, exist_ok=True)
    targets = [output/(mode+suffix) for mode in modes for suffix in
               ('.csv', '.analysis.comparison.csv', '.analysis.json')]
    targets += [output/name for name in ('build.log','simulation.log','source_hashes.json')]
    if any(path.exists() for path in targets) and not args.overwrite:
        raise ValueError('output files exist; choose another directory or --overwrite')
    srcs = [root/name/'src' for name in ('jam_tone_gen','jam_gaussian_gen','gnss_prn_gen','fp_arraygen')]
    files = [file for src in srcs for file in src.glob('*') if file.suffix in ('.h','.cc')]
    def hashes():
        return {str(file.relative_to(root)): hashlib.sha256(file.read_bytes()).hexdigest() for file in files}
    before = hashes()
    hls = args.hls_root.resolve()
    cxx = hls/'tps/lnx64/gcc-8.3.0/bin/g++'
    libraries = [hls/'lnx64/lib/csim',hls/'lnx64/tools/fpo_v7_1']
    env = os.environ.copy()
    env['LD_LIBRARY_PATH'] = os.pathsep.join([*(str(p) for p in libraries),env.get('LD_LIBRARY_PATH','')])
    with tempfile.TemporaryDirectory(prefix='beam_csim_') as directory:
        binary = Path(directory)/'beam_csim'
        command = [str(cxx) if cxx.exists() else 'g++','-std=c++11','-O0','-Wno-unknown-pragmas','-DN_ANTS=4',
                   '-I',str(hls/'include')]
        for src in srcs:
            command.extend(['-I',str(src)])
        command.extend([str(Path(__file__).with_name('beam_csim.cc')),
                        *(str(src/name) for src,name in zip(srcs,
                            ('jam_tone_top.cc','jam_gaussian_top.cc','gnss_prn_top.cc','fp_arraygen_top.cc')))])
        for library in libraries:
            command.extend(['-L',str(library)])
        command.extend(['-lhlsmc++-GCC46','-lhlsm-GCC46','-lgmp','-o',str(binary)])
        print('Compiling original HLS tops for host cascade simulation',flush=True)
        built = subprocess.run(command,env=env,capture_output=True,text=True,timeout=180)
        (output/'build.log').write_text(built.stdout+built.stderr)
        if built.returncode:
            raise ValueError(f'C++ compilation failed: {output / "build.log"}')
        tone,gaussian,prn = (config[k] for k in KINDS)
        tokens = [args.samples,len(modes),tone['amplitude_raw'],tone['phase_step'],gaussian['amplitude_raw'],gaussian['seed'],
                  len(prn['chips']),prn['sample_step'],prn['prn_phase_start'],prn['doppler_hz'],prn['carrier_phase_start'],prn['fs_hz']]
        tokens.extend(x for chip in prn['chips'] for x in chip)
        tokens.extend(x for k in KINDS for weight in steering(config,config[k]) for x in weight)
        for mode in modes:
            tokens.extend((sum(1<<KINDS.index(k) for k in active_sources(mode)),mode))
        result = subprocess.run([str(binary)],input=' '.join(map(str,tokens)),cwd=output,env=env,
                                capture_output=True,text=True,timeout=120)
        (output/'simulation.log').write_text(result.stdout+result.stderr)
        if result.returncode:
            raise ValueError(f'C simulation failed: {output / "simulation.log"}')
    if before != hashes():
        raise ValueError('external HLS sources changed during simulation')
    (output/'source_hashes.json').write_text(json.dumps(before,indent=2)+'\n')
    passed = True
    for mode in modes:
        ok,config = run(config,mode,args.samples,output/(mode+'.analysis'),output/(mode+'.csv'),
                        6*len(active_sources(mode)),10)
        passed &= ok
    print('Host C simulation only; external source hashes verified unchanged')
    return 0 if passed else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--source-dir',type=Path,required=True,help='external ip_cores directory')
    parser.add_argument('--hls-root',type=Path,default=Path('/tools/Xilinx/Vitis_HLS/2022.2'))
    parser.add_argument('--output-dir',type=Path,required=True)
    parser.add_argument('--samples',type=int,default=1024)
    parser.add_argument('--mode',choices=(*KINDS,'all','suite'),default='suite')
    parser.add_argument('--overwrite',action='store_true')
    args = parser.parse_args()
    if args.samples < 1:
        parser.error('samples must be positive')
    try:
        return export(args)
    except (OSError,ValueError,KeyError,TypeError,subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    raise SystemExit(main())
