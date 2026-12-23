"""Deterministic numeric-unit review precedes any model review or synthesis."""
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from summary_units import quantities, supported_quantities


class SummaryUnitTests(unittest.TestCase):
    def test_published_horinger_error(self):
        article = 'Horinger had about 1.3GW built and ~1GW in operation; committed capacity is over 9GW.'
        self.assertFalse(supported_quantities(article, 'Horinger had 1.3 gigawatts built, with about one gigabyte in operation.'))
        self.assertTrue(supported_quantities(article, 'Horinger had 1.3 gigawatts built, with about one gigawatt in operation.'))
        self.assertFalse(supported_quantities(article, 'Horinger had 2.3 gigawatts built.'))
        self.assertFalse(supported_quantities(article, 'Horinger had one megawatt in operation.'))

    def test_equivalent_values_and_dimensions(self):
        cases = [
            ('~1GW', 'one thousand megawatts'), ('1.3 GW', 'one point three gigawatts'),
            ('25GW', 'twenty-five gigawatts'), ('2.5 GW', 'two thousand five hundred megawatts'),
            ('1.3 GW', 'one point three billion watts'), ('1 GW', '1,000 MW'),
            ('1 GB', 'eight gigabits'), ('1 GiB', '1024 MiB'),
            ('2 Gbps', 'two gigabits per second'), ('1 GB/s', 'eight gigabits per second'),
            ('1 GWh', 'one thousand megawatt-hours'), ('2.1 ms', 'two point one milliseconds'),
            ('228 meters', 'two hundred twenty-eight metres'), ('1 km', 'one thousand meters'),
            ('1.5 kg', 'one thousand five hundred grams'), ('a gigawatt', 'one gigawatt'),
            ('half a gigawatt', 'five hundred megawatts'), ('2.1-millisecond latency', '2.1 milliseconds'),
        ]
        for source, draft in cases:
            with self.subTest(source=source, draft=draft):
                self.assertEqual(len(list(quantities(source))), 1)
                self.assertEqual(len(list(quantities(draft))), 1)
                self.assertTrue(supported_quantities(source, draft))

    def test_incompatible_units_even_with_matching_number(self):
        for source, draft in [('1 GW', 'one gigabyte'), ('1 GB', 'one gigabit'),
                              ('1 GWh', 'one gigawatt'), ('1 GVA', 'one gigawatt'),
                              ('1 Gbps', 'one gigabyte per second'), ('5 kg', 'five kilometers'),
                              ('3 MW', 'three megabytes'), ('2 ms', 'two microseconds'), ('-1 GW', 'one gigawatt'), ('1 GW', 'minus one gigawatt')]:
            with self.subTest(source=source, draft=draft):
                self.assertFalse(supported_quantities(source, draft))

    def test_rounding_is_bounded_and_explicit(self):
        self.assertTrue(supported_quantities('The distance is 100 meters.', 'About 328 feet.'))
        self.assertFalse(supported_quantities('The distance is 100 meters.', '328 feet.'))
        self.assertFalse(supported_quantities('1.3GW', 'about one gigawatt'))
        self.assertFalse(supported_quantities('12 GW', 'approximately twenty gigawatts'))

    def test_no_misreading_compound_rates_and_unscoped_units(self):
        for value in ['0.055 kilowatt-hours per dollar', '5 kW/h', '3 gigabytes per hour',
                      '10 pounds sterling', '2026 results', '2.5 percent', '1 m', 'A2GB',
                      '5-megawatt-hours per dollar', 'a bit of a change', 'a meter registered a reading']:
            with self.subTest(value=value):
                self.assertEqual(list(quantities(value)), [])

    def test_units_never_invented_and_omission_is_allowed(self):
        self.assertFalse(supported_quantities('Several facilities were built.', 'Three gigawatts were delivered.'))
        self.assertTrue(supported_quantities('4 GW was built and 2 GW was planned.', 'Some capacity was built.'))
        self.assertTrue(supported_quantities('4 GW and 2 GB', 'four gigawatts and two gigabytes'))
