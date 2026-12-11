from copy import deepcopy
import unittest

from service.domain import strategy
from tests.test_operator import OperatorSetup
from tests import FIXTURE_DIRECTORY
import json


class StrategyTests(OperatorSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.dataset = self.preview_data()

    def test_preview_has_concrete_live_candidate(self):
        proof = strategy.preview(self.dataset)
        self.assertEqual(proof['results'][0]['key'], self.alternate)
        self.assertEqual(proof['states'][self.alternate], 'fresh')

    def test_dirty_frame_explicitly_degrades_only_the_affected_source(self):
        dirty = deepcopy(self.dataset)
        dirty['entries'][1]['frame']['schema'] = 77
        proof = strategy.preview(dirty)
        self.assertEqual(proof['states'][self.alternate], 'invalid')
        self.assertEqual(proof['results'][0]['key'], self.base)

    def test_preview_rejects_duplicate_candidate(self):
        repeated = [self.dataset['entries'][0]] * 2
        with self.assertRaises(ValueError):
            strategy.preview({**self.dataset, 'entries': repeated})

    def test_release_threshold_rejects_out_of_range_basis_points(self):
        with self.assertRaises(ValueError):
            strategy.preview({**self.dataset, 'holdout_bp': 10_001})

    def test_publication_labels_are_canonical_unicode(self):
        record = {**self.dataset['entries'][0], 'label': '　ＦＯＯ   Bar  '}
        self.assertEqual(strategy.option(record)['label'], 'foo bar')

    def test_live_frame_diagnosis_uses_project_specific_conservation(self):
        values = json.loads((FIXTURE_DIRECTORY / 'operator-inputs.json').read_text())
        self.prepare()
        self.feed()
        frame = self.frames[1]
        changed = {**frame, 'sequence': 2, 'at': 105, 'payload': {**frame['payload'], **values['disagreement']}}
        self.invoke('observe', changed)
        result = self.invoke('diagnose-current-inputs', self.request)
        self.assertEqual(result['violations'], 1)
        source, = result['findings']
        self.assertEqual(source['causes'], [values['expected_cause']])
        self.assertEqual((source['key'], source['observed_at'], source['sequence']), (self.alternate, 105, 2))
        self.invoke('observe', {**frame, 'sequence': 3, 'at': 108})
        restored = self.invoke('diagnose-current-inputs', self.request)
        self.assertEqual(restored['violations'], 0)

    def test_mirror_detects_attenuation_without_missing_order(self):
        before = strategy.preview(self.dataset)['results']
        source = self.dataset['entries'][1]['frame']['payload']
        source['bands']['axial'] -= 30
        source['total_energy'] -= 30
        after = strategy.preview(self.dataset)['results']
        metrics = strategy.compare(before, after, strategy.context(self.dataset['context']))
        self.assertEqual((metrics['lost'], metrics['attenuated'], metrics['unsafe']), ([], ['axial'], True))

    def test_shaft_speed_filters_interval_and_other_orders(self):
        self.dataset['context']['rpm'] = 1320
        proof = strategy.preview(self.dataset)['results']
        self.assertEqual([x['key'] for x in proof], [self.base])
        self.assertEqual(proof[0]['alarm_orders'], {'axial': 60})

    def test_usable_spectrum_has_three_unit_rounding_tolerance(self):
        import copy
        sample = copy.deepcopy(self.dataset)
        source = sample['entries'][1]['frame']['payload']
        source['total_energy'] += 3
        self.assertEqual(strategy.preview(sample)['results'][0]['key'], self.alternate)
        source['total_energy'] += 1
        self.assertEqual(strategy.preview(sample)['results'][0]['key'], self.base)
