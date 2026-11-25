#!/usr/bin/env python3
"""Export exact stimuli and DUT outputs using TEMPORARY copies of the C++ TBs.

The external src/ files are read only. No HLS project is opened or rebuilt.
Run on the development host with Vitis HLS headers/libraries and Armadillo.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


PREFIX = "#include <fstream>\n#include <iomanip>\n#include <locale>\n"


def insert_once(source, marker, text):
    if source.count(marker) != 1:
        raise ValueError(f"test-bench source changed: expected exactly one {marker!r}")
    return source.replace(marker, text + marker, 1)


def main_export(source):
    fields = [f"w{ant}_{part}" for ant in range(4) for part in ("re", "im")]
    actual = [f"ch{ant}_{part}_raw" for ant in range(4) for part in ("i", "q")]
    cpu = [f"ch{ant}_{part}_cpp_ref" for ant in range(4) for part in ("i", "q")]
    code = r'''
        std::ofstream vectors("tb_main_stimulus.csv");
        std::ofstream capture("tb_main_csim.csv");
        if (!vectors || !capture) return 2;
        vectors.imbue(std::locale::classic());
        capture.imbue(std::locale::classic());
        vectors << std::setprecision(17) << "VECTOR_HEADER\n";
        capture << std::setprecision(17) << "CAPTURE_HEADER\n";
        for (int n = 0; n < N_SAMPLES; ++n) {
            vectors << n << ',' << snaps(0,n).real() << ',' << snaps(0,n).imag()
                    << ',' << int(mode) << ',' << output_scale;
            for (int ant = 0; ant < N_ANTS; ++ant)
                vectors << ',' << weights(ant,n).real() << ',' << weights(ant,n).imag();
            vectors << '\n';
            capture << n << ",0x" << std::hex << std::setfill('0');
            for (int ant = N_ANTS - 1; ant >= 0; --ant) {
                capture << std::setw(4) << (out_fpga[n].snap[ant].imag().to_uint() & 0xffffu)
                        << std::setw(4) << (out_fpga[n].snap[ant].real().to_uint() & 0xffffu);
            }
            capture << std::dec;
            for (int ant = 0; ant < N_ANTS; ++ant)
                capture << ',' << out_fpga[n].snap[ant].real().to_int()
                        << ',' << out_fpga[n].snap[ant].imag().to_int();
            for (int ant = 0; ant < N_ANTS; ++ant)
                capture << ',' << out_cpu[n][ant].real() << ',' << out_cpu[n][ant].imag();
            capture << '\n';
        }
        vectors.close();
        capture.close();
        if (!vectors || !capture) return 2;
'''.replace("VECTOR_HEADER", ",".join(["sample", "x_i", "x_q", "mode", "output_scale", *fields]))
    code = code.replace("CAPTURE_HEADER", ",".join(["sample", "word_hex", *actual, *cpu]))
    return PREFIX + insert_once(source, "//compute error figures", code)


def jam_export(source):
    fields = [f"w{ant}_{part}_raw" for ant in range(4) for part in ("re", "im")]
    code = r'''
    std::ofstream vectors("tb_jam_gen_stimulus.csv");
    std::ofstream capture("tb_jam_gen_csim.csv");
    if (!vectors || !capture) return 2;
    vectors.imbue(std::locale::classic());
    capture.imbue(std::locale::classic());
    vectors << "VECTOR_HEADER\n";
    capture << "sample,word_hex,ch0_raw,ch1_raw,ch2_raw,ch3_raw\n";
    for (unsigned int n = 0; n < n_samples; ++n) {
        ap_int<16> amplitude_raw;
        amplitude_raw.range(15,0) = amplitude.range(15,0);
        vectors << n << ",0," << phase_step.to_uint() << ',' << amplitude_raw.to_int();
        for (int ant = 0; ant < 4; ++ant) {
            ap_int<16> real, imag;
            real.range(15,0) = test_weights.w_real[ant].range(15,0);
            imag.range(15,0) = test_weights.w_imag[ant].range(15,0);
            vectors << ',' << real.to_int() << ',' << imag.to_int();
        }
        vectors << '\n';
    }
    vectors.close();
    if (!vectors) return 2;
'''.replace("VECTOR_HEADER", ",".join(["sample", "phase_start", "phase_step", "amplitude_raw", *fields]))
    source = insert_once(source, "jam_gen_loop(jam_out_stream, n_samples, amplitude, phase_step, test_weights);", code)
    export_sample = r'''
        capture << i << ",0x" << std::hex << std::setfill('0');
        for (int ant = 3; ant >= 0; --ant)
            capture << std::setw(4) << (sample_out.ch[ant].to_uint() & 0xffffu);
        capture << std::dec << std::setfill(' ');
        for (int ant = 0; ant < 4; ++ant)
            capture << ',' << sample_out.ch[ant].to_int();
        capture << '\n';
        if (!capture) return 2;
'''
    marker = "dac_snap_4ch_t sample_out = jam_out_stream.read();"
    if source.count(marker) != 1:
        raise ValueError("test-bench source changed: sample read not found exactly once")
    return PREFIX + source.replace(marker, marker + export_sample, 1)


def source_hashes(src):
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(src.iterdir()) if path.suffix in (".cc", ".h")}


def export(args):
    root = args.source_dir.resolve()
    src = root / "src"
    output = args.output_dir.resolve()
    if output == root or root in output.parents:
        raise ValueError("--output-dir must be outside the external IP source tree")
    before = source_hashes(src)
    hls = args.hls_root.resolve()
    bundled = hls / "tps/lnx64/gcc-8.3.0/bin/g++"
    cxx = args.cxx or (str(bundled) if bundled.exists() else "g++")
    if not (hls / "include/ap_int.h").is_file():
        raise ValueError(f"HLS headers not found under {hls}; specify --hls-root")
    math_lib = hls / "lnx64/lib/csim"
    fpo_lib = hls / "lnx64/tools/fpo_v7_1"
    environment = os.environ.copy()
    environment["LD_LIBRARY_PATH"] = os.pathsep.join(
        [str(math_lib), str(fpo_lib), environment.get("LD_LIBRARY_PATH", "")])
    kinds = ["main", "jam"] if args.testbench == "both" else [args.testbench]
    output.mkdir(parents=True, exist_ok=True)
    targets = ["source_hashes.json"]
    for kind in kinds:
        name = "tb_main" if kind == "main" else "tb_jam_gen"
        targets.extend([name + suffix for suffix in ("_stimulus.csv", "_csim.csv", ".log", "_build.log")])
    if not args.overwrite and any((output / name).exists() for name in targets):
        raise ValueError("output files already exist; choose another directory or use --overwrite")
    failed = False
    with tempfile.TemporaryDirectory(prefix="arraygen_tb_") as directory:
        work = Path(directory)
        for kind in kinds:
            name, top = (("tb_main", "fp_arraygen_top.cc") if kind == "main" else
                         ("tb_jam_gen", "jam_gen_top.cc"))
            source = (src / (name + ".cc")).read_text()
            temporary = work / (name + ".cc")
            temporary.write_text(main_export(source) if kind == "main" else jam_export(source))
            binary = work / name
            command = [cxx, "-std=c++11", "-O0", "-Wno-unknown-pragmas", "-DN_ANTS=4",
                       "-I", str(hls / "include"), "-I", str(src), str(temporary), str(src / top),
                       "-L", str(math_lib), "-L", str(fpo_lib), "-lhlsmc++-GCC46",
                       "-lhlsm-GCC46", "-lgmp"]
            if kind == "main":
                command.append("-larmadillo")
            command.extend(["-o", str(binary)])
            print(f"Compiling temporary {name}; original sources are read only", flush=True)
            built = subprocess.run(command, cwd=work, env=environment, capture_output=True,
                                   text=True, timeout=180, check=False)
            (output / (name + "_build.log")).write_text(built.stdout + built.stderr)
            if built.returncode:
                raise ValueError(f"{name}: compile failed; see {output / (name + '_build.log')}")
            result = subprocess.run([str(binary)], cwd=work, env=environment,
                                    capture_output=True, text=True, timeout=60, check=False)
            (output / (name + ".log")).write_text(result.stdout + result.stderr)
            failed |= result.returncode != 0
            for suffix in ("_stimulus.csv", "_csim.csv"):
                artifact = work / (name + suffix)
                if not artifact.is_file() or not artifact.stat().st_size:
                    raise ValueError(f"{name}: no {suffix} output; see its simulation log")
                shutil.copyfile(artifact, output / artifact.name)
            print(f"{name}: original C++ return code {result.returncode}; CSV files saved to {output}")
    if source_hashes(src) != before:
        raise ValueError("external source contents changed during export; inspect them before using results")
    (output / "source_hashes.json").write_text(json.dumps(before, indent=2) + "\n")
    print("Verified: external C++ source hashes unchanged")
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path,
                        default=Path("/home/clara/fpga/git/gnss_arraysim_hdl/ip_cores/fp_arraygen"))
    parser.add_argument("--hls-root", type=Path, default=Path("/tools/Xilinx/Vitis_HLS/2022.2"))
    parser.add_argument("--cxx", help="host C++ compiler; default is the bundled GCC when present")
    parser.add_argument("--testbench", choices=("main", "jam", "both"), default="both")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    try:
        return export(args)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
