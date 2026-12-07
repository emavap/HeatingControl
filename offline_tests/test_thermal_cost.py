import importlib.util
from pathlib import Path
import sys
import unittest
spec = importlib.util.spec_from_file_location('thermal_cost', Path(__file__).parents[1] / 'custom_components/heating_control/thermal_cost.py')
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)

class ThermalCostTests(unittest.TestCase):
    def evaluate(self, **kw):
        args = dict(gas=m.Price(.091,22000,scope='variable_all_in',fixed=True), electricity=m.Price(.369087548,60), temperature=4.2, temperature_age=6600, mode='observe', curve=((-7,2),(2,3),(7,4),(12,4.5)), comfort_demand=True, qlima_proxy_source='assumed_midea_blanc2')
        args.update(kw)
        return m.evaluate(**args)
    def test_formula_scope(self):
        r=self.evaluate()
        self.assertAlmostEqual(r['gas_heat_eur_kwh'],.091/.9)
        self.assertAlmostEqual(r['estimated_cop'],3.44)
        self.assertAlmostEqual(r['break_even_cop'],.369087548*.9/.091)
        scoped=self.evaluate(gas=m.Price(.091,0,scope='energy_only',fixed=True))
        self.assertIn('energy-only',scoped['scope_warning'])
        self.assertIsNone(scoped['recommendation'])
        self.assertFalse(scoped['comparable_cost_scope'])
        self.assertFalse(r['cop_verified'])
        self.assertIsNone(r['recommendation'])
        self.assertEqual(r['reason'],'COP_uncertainty_indeterminate')
        self.assertEqual(self.evaluate(airco_eligible=False)['reason'],'only_eligible_source')
    def test_negative_electricity(self):
        r=self.evaluate(electricity=m.Price(-.1,0))
        self.assertEqual(r['recommendation'],'airco')
        self.assertLess(r['electricity_heat_interval'][0],r['electricity_heat_interval'][1])
    def test_invalid_inputs(self):
        for kw in [dict(electricity=m.Price(.3,9000)),dict(gas=m.Price(.1,99999999,fixed=True)),dict(electricity=m.Price(.3,0,unit='ct/kWh')),dict(electricity=m.Price(.3,0,vat_included=False)),dict(eta_hhv=1.1),dict(temperature_age=9000),dict(temperature=-30),dict(electricity=m.Price(float('nan'),0)),dict(qlima_proxy_source='SCOP'),dict(curve=((7,3),(2,4))),dict(mode='dispatch')]:
            with self.subTest(kw=kw):
                self.assertEqual(self.evaluate(**kw)['status'],'unavailable')
    def test_comfort_override_eligibility(self):
        self.assertIsNone(self.evaluate(manual_override=True)['recommendation'])
        self.assertIsNone(self.evaluate(comfort_demand=False)['recommendation'])
        self.assertIsNone(self.evaluate(gas_eligible=False,airco_eligible=False)['recommendation'])
        self.assertEqual(self.evaluate(gas_eligible=False)['recommendation'],'airco')
        self.assertEqual(self.evaluate(airco_eligible=False)['recommendation'],'gas')
    def test_hold(self):
        self.assertEqual(self.evaluate(current_source='airco',dwell_seconds=0,uncertainty=0)['recommendation'],'airco')
        self.assertEqual(self.evaluate(current_source='airco',dwell_seconds=1000,hysteresis=.2,uncertainty=0)['recommendation'],'airco')
        self.assertEqual(self.evaluate(current_source='airco',dwell_seconds=1000,hysteresis=0,uncertainty=0)['recommendation'],'gas')
    def test_disabled_no_actuation_surface(self):
        self.assertEqual(self.evaluate(mode='disabled'),dict(mode='disabled',actuation_allowed=False,recommendation=None))
        self.assertFalse(self.evaluate()['actuation_allowed'])
        source=Path(m.__file__).read_text()
        self.assertNotIn('async_call',source)
        self.assertNotIn('homeassistant',source)
if __name__=='__main__':
    unittest.main()
