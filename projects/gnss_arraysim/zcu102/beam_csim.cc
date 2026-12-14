// Host-only cascade of the ORIGINAL HLS tops. Stream scheduling is tested
// separately in tb_beam_sum.sv. Input parameters are supplied by Python.
#include <fstream>
#include <iostream>
#include <iomanip>
#include <algorithm>
#include "gnss_prn_top.h"
#include "fp_arraygen_top.h"
// The generator headers redeclare identical complex_sample_t structs.
// Share the PRN definition and declare the other two top signatures here.
void jam_tone_loop(hls::stream<complex_sample_t>&, unsigned, data_t, ap_uint<32>);
void jam_gaussian_loop(hls::stream<complex_sample_t>&, unsigned, data_t, ap_uint<32>);

int main() {
    unsigned count, runs, step, seed, length;
    int tone_amp, gaussian_amp;
    float sample_step, prn_phase, doppler, carrier_phase, fs;
    std::cin >> count >> runs >> tone_amp >> step >> gaussian_amp >> seed;
    std::cin >> length >> sample_step >> prn_phase >> doppler >> carrier_phase >> fs;
    prn_chip_t chips[MAX_PRN_CHIPS];
    for (unsigned n=0;n<length;++n) { int i,q; std::cin >> i >> q; chips[n].i=i;chips[n].q=q; }
    cfloat_t weights[3][4];
    for(int branch=0;branch<3;++branch) for(int ant=0;ant<4;++ant) {
        int re,im;std::cin>>re>>im;
        weights[branch][ant].real=re/1024.f;weights[branch][ant].imag=im/1024.f;
    }
    bool gaussian_started=false;
    for(unsigned run=0;run<runs;++run) {
        unsigned mask;std::string mode;std::cin>>mask>>mode;
        if(!std::cin) return 2;
        hls::stream<complex_sample_t> sources[3];
        data_t amplitude;
        if(mask&1) {
            amplitude.range(15,0)=ap_int<16>(tone_amp).range(15,0);
            jam_tone_loop(sources[0],count,amplitude,step);
        }
        if(mask&2) {
            amplitude.range(15,0)=ap_int<16>(gaussian_amp).range(15,0);
            jam_gaussian_loop(sources[1],count,amplitude,gaussian_started?0:seed);
            gaussian_started=true;
        }
        if(mask&4) gnss_prn_loop(sources[2],count,chips,length,sample_step,prn_phase,doppler,carrier_phase,fs);
        std::ofstream out(mode+".csv");
        out<<"sample,word_hex";
        for(int ant=0;ant<4;++ant) out<<",ch"<<ant<<"_i_raw,ch"<<ant<<"_q_raw";
        out<<'\n';
        for(unsigned n=0;n<count;++n) {
            int totals[8]={0};
            for(int branch=0;branch<3;++branch) if(mask&(1<<branch)) {
                complex_sample_t sample=sources[branch].read();
                ap_int<16> re,im;
                re.range(15,0)=sample.real.range(15,0);im.range(15,0)=sample.imag.range(15,0);
                csample_adc_in_t x; x.real(adc_sample(re>>4));x.imag(adc_sample(im>>4));
                hls::stream<csample_adc_in_t> input;
                hls::stream<csample_dac_snap_out_t> output;
                hls::stream<weights_out_t> realtime;
                input.write(x);
                fp_arraygen_loop(input,output,0,1.f,weights[branch][0],weights[branch][1],
                                 weights[branch][2],weights[branch][3],realtime);
                csample_dac_snap_out_t snapshot=output.read();
                for(int ant=0;ant<4;++ant) {
                    totals[2*ant]+=snapshot.snap[ant].real().to_int();
                    totals[2*ant+1]+=snapshot.snap[ant].imag().to_int();
                }
            }
            for(int k=0;k<8;++k) totals[k]=std::max(-32768,std::min(32767,totals[k]));
            out<<n<<",0x"<<std::hex<<std::setfill('0');
            for(int k=7;k>=0;--k) out<<std::setw(4)<<(totals[k]&0xffff);
            out<<std::dec;
            for(int k=0;k<8;++k) out<<','<<totals[k];
            out<<'\n';
        }
        if(!out) return 3;
    }
    return 0;
}
