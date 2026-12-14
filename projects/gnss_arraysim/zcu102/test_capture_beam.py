import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capture_beam as beam


class BeamTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(Path(__file__).with_name('beam_config.example.json').read_text())

    def test_steering_zenith_and_azimuth_convention(self):
        source = self.config['tone']
        source.update(azimuth_deg=0, elevation_deg=90)
        self.assertTrue(all(abs(re-1024) <= 1 and abs(im) <= 1 for re, im in beam.steering(self.config, source)))
        source.update(azimuth_deg=0,elevation_deg=0)
        weights = beam.steering(self.config, source)
        self.assertEqual(weights[0], weights[3])  # same Y
        self.assertEqual(weights[1], weights[2])
        self.assertGreater(weights[0][1], 0)
        self.assertLess(weights[1][1], 0)

    def test_negative_floor_and_rounding_ties(self):
        self.assertEqual(beam.project(complex(-1/16384, 0), [(1024, 0)]*4), [-1,0]*4)
        for numerator, expected in ((512,0),(-512,0),(513,1),(-513,-1),(1536,1),(-1536,-1)):
            self.assertEqual(beam.round_dac(numerator), expected)
        self.assertEqual(beam.round_dac(40000*1024),32767)
        self.assertEqual(beam.round_dac(-40000*1024),-32768)

    def test_sum_is_per_antenna_and_component(self):
        isolated = [beam.reference(self.config, kind, 40)[0] for kind in beam.KINDS]
        combined, _ = beam.reference(self.config, 'all', 40)
        for n in range(40):
            self.assertEqual(combined[n], [max(-32768,min(32767,sum(x[n][k] for x in isolated))) for k in range(8)])

    def test_persistent_states_across_suite(self):
        current = copy.deepcopy(self.config)
        for kind in beam.KINDS:
            _, current = beam.reference(current,kind,11)
        after_individual, final = beam.reference(current,'all',11)
        continuous, _ = beam.reference(self.config,'all',22)
        self.assertEqual(after_individual,continuous[11:])
        self.assertEqual(final['tone']['phase_start'],22*self.config['tone']['phase_step'] & 0xffffffff)
        self.assertEqual(self.config['tone']['phase_start'],0)

    def test_reject_invalid_geometry_seed_and_parameters(self):
        cases = [('positions_m',[[0,0,0]]),('carrier_hz',float('nan'))]
        for key,value in cases:
            config=copy.deepcopy(self.config);config[key]=value
            with self.assertRaises(ValueError): beam.validate(config,'all')
        for kind,key,value in [('gaussian','seed',0),('tone','phase_step',-1),('prn','chips',[[128,0]]),
                               ('prn','fs_hz',0),('tone','elevation_deg',100)]:
            config=copy.deepcopy(self.config);config[kind][key]=value
            with self.assertRaises(ValueError): beam.validate(config,'all')

    def test_saved_capture_detects_fault_and_keeps_comparison(self):
        expected,_=beam.reference(self.config,'all',16)
        words=[sum((x&0xffff)<<(16*k) for k,x in enumerate(row)) for row in expected]
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'snapshots.csv';output=Path(tmp)/'result'
            beam.write_snapshots(source,words)
            with contextlib.redirect_stdout(io.StringIO()), patch.object(beam,'capture',side_effect=AssertionError('hardware accessed')):
                passed,_=beam.run(self.config,'all',16,output,source,0,1)
            self.assertTrue(passed)
            words[5]+=100 << (16*6)  # corrupt only CH3 I
            beam.write_snapshots(source,words)
            with contextlib.redirect_stdout(io.StringIO()):
                passed,_=beam.run(self.config,'all',16,output,source,18,1)
            self.assertFalse(passed)
            self.assertIn('False',Path(str(output)+'.comparison.csv').read_text())
            recorded=json.loads(Path(str(output)+'.json').read_text())
            self.assertEqual(recorded['configuration'],self.config)
            self.assertEqual(recorded['samples'],16)

    def test_capture_reader_rejects_missing_extra_and_inconsistent_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'capture.csv'
            beam.write_snapshots(path,[0,0])
            with self.assertRaises(ValueError): beam.load_capture(path,'main',3)
            text=path.read_text().replace('0x00000000000000000000000000000000','0x00000000000000000000000000000001',1)
            path.write_text(text)
            with self.assertRaises(ValueError): beam.load_capture(path,'main',2)

    def test_cli_continues_saved_states_and_protects_inputs(self):
        _, next_config = beam.reference(self.config, 'tone', 8)
        with tempfile.TemporaryDirectory() as tmp:
            metadata = Path(tmp)/'tone.json'
            metadata.write_text(json.dumps({'configuration': self.config,
                'next_configuration': next_config, 'mode': 'tone', 'samples': 8, 'tolerance_lsb': 6}))
            args = ['capture_beam.py','--config',str(metadata),'--continue','--mode','gaussian',
                    '--samples','8','--output',str(Path(tmp)/'gaussian.csv')]
            with patch('sys.argv',args),patch.object(beam,'run',return_value=(True,next_config)) as run:
                self.assertEqual(beam.main(),0)
                self.assertEqual(run.call_args.args[0]['tone']['phase_start'],next_config['tone']['phase_start'])
                self.assertEqual(run.call_args.args[1],'gaussian')
            args[-1]=str(metadata)
            with patch('sys.argv',args),patch.object(beam,'capture') as capture,contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exc: beam.main()
                self.assertEqual(exc.exception.code,2)
                capture.assert_not_called()

    def test_hardware_sequence_releases_reset_before_axi_and_arms_before_producers(self):
        events=[];gpio_control=[0];gpio_reads=[0]
        class FakeWindow:
            def __init__(self,fd,address,size=4096): self.address=address
            def write(self,offset,value):
                events.append((self.address,offset,value))
                if self.address==beam.GPIO and offset==0: gpio_control[0]=value
                if self.address in beam.ARRAYS.values():
                    if gpio_control[0]&8: raise AssertionError('HLS AXI accessed under reset')
                if self.address in beam.GENERATORS.values() and offset==0 and value==1:
                    if not gpio_control[0]&128: raise AssertionError('producer started before consumers')
            def read(self,offset):
                if self.address in beam.GENERATORS.values(): return 4
                if self.address==beam.GPIO:
                    gpio_reads[0]+=1
                    return 0x1000 if gpio_reads[0]==1 else 0x800|2
                return (self.address-beam.BRAM)//0x10000 + offset
            def close(self): pass
        with patch.object(beam,'Window',FakeWindow),patch.object(beam.os,'open',return_value=9),patch.object(beam.os,'close'):
            words=beam.capture(self.config,'all',2,1)
        self.assertEqual(words,[sum((k+4*n)<<(32*k) for k in range(4)) for n in range(2)])
        self.assertEqual(gpio_control[0],0)
        for address in beam.GENERATORS.values():
            self.assertIn((address,0x10,2),events)


if __name__=='__main__': unittest.main()
