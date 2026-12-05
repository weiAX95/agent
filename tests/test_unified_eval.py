"""Versioned catalogue, honest execution status, and comparison contracts."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from tools import unified_eval as ev


class UnifiedEvalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = ev.load_catalog()

    def test_catalog_has_24_existing_rag_and_80_distinct_new_cases(self):
        self.assertEqual(self.catalog['rag_count'], 24)
        self.assertEqual(len(self.catalog['cases']), 80)
        self.assertEqual(len({c['case_id'] for c in self.catalog['cases']}), 80)
        self.assertEqual({s: sum(c['suite'] == s for c in self.catalog['cases'])
                          for s in ev.COUNTS}, ev.COUNTS)

    def test_catalog_rejects_changed_hash_and_duplicate_case(self):
        output = ev.ROOT / 'output'
        output.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output) as folder:
            temp = Path(folder)
            data = copy.deepcopy(json.loads((ev.ROOT / 'evals/unified/dataset.json').read_text()))
            data['cases'][1]['case_id'] = data['cases'][0]['case_id']
            (temp / 'dataset.json').write_text(json.dumps(data))
            (temp / 'fixtures.json').write_bytes((ev.ROOT / 'evals/unified/fixtures.json').read_bytes())
            manifest = copy.deepcopy(json.loads(ev.MANIFEST.read_text()))
            manifest['rag']['path'] = str((ev.ROOT / 'evals/rag/dataset.json').resolve())
            for name in ('dataset', 'fixtures'):
                manifest[name]['sha256'] = ev._sha(temp / f'{name}.json')
            (temp / 'manifest.json').write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                ev.load_catalog(temp / 'manifest.json')
            manifest['dataset']['sha256'] = '0' * 64
            (temp / 'manifest.json').write_text(json.dumps(manifest))
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                ev.load_catalog(temp / 'manifest.json')

    def test_catalog_rejects_invalid_expected_and_untraceable_memory(self):
        catalog = copy.deepcopy(self.catalog)
        case = catalog['cases'][0]
        case['expected'] = {'route':'invented'}
        with self.assertRaisesRegex(ValueError, 'route'):
            ev._validate_expected(case, catalog['fixtures'])
        case = next(c for c in catalog['cases'] if c['action'] == 'memory_recall')
        case['expected']['retrieved_ids'] = ['not-in-fixture']
        with self.assertRaisesRegex(ValueError, 'memory ID'):
            ev._validate_expected(case, catalog['fixtures'])

    def test_offline_components_are_deterministic_and_pending_cases_do_not_pass(self):
        first, second = ev.run(self.catalog), ev.run(self.catalog)
        self.assertEqual(first, second)
        counts = ev.report(first)['domains']
        self.assertEqual(sum(x['pass'] for x in counts.values()), 56)
        self.assertEqual(sum(x['not_run'] for x in counts.values()), 24)
        self.assertEqual(sum(x['fail'] for x in counts.values()), 0)
        self.assertFalse(ev.report(first)['quality_baseline'])
        self.assertTrue(all(c['outcome'] == 'pass' for c in first['cases']
                            if c['suite'] == 'api_session'))

    def test_isolation_and_invalid_memory_target_never_write(self):
        run = ev.run(self.catalog)
        by_id = {c['case_id']: c for c in run['cases']}
        self.assertEqual(by_id['CM-32']['outcome'], 'not_run')
        self.assertEqual(by_id['CM-24']['outcome'], 'pass')
        invalid = next(c for c in self.catalog['cases'] if c['scenario'] == 'invalid-target')
        observed = ev.component_observation(invalid, self.catalog['fixtures'])
        self.assertEqual(observed['write_count'], 0)
        self.assertEqual(observed['cross_user_hits'], 0)
        fault = next(c for c in self.catalog['cases'] if c['case_id'] == 'MG-01')
        gateway = ev.component_observation(fault, self.catalog['fixtures'])
        self.assertEqual(gateway['error_code'], 'MODEL_TIMEOUT')
        self.assertEqual(gateway['duplicate_writes'], 0)

    def test_observations_review_and_comparison_cannot_hide_missing_or_regression(self):
        baseline = ev.run(self.catalog)
        current = copy.deepcopy(baseline)
        current['cases'][0]['outcome'] = 'fail'
        current['cases'][1]['outcome'] = 'not_run'
        change = ev.compare(baseline, current)
        self.assertEqual(change['domains']['chat_memory']['regressed'], ['CM-01','CM-02'])
        with self.assertRaisesRegex(ValueError, 'different dataset'):
            ev.compare(baseline, {**current, 'dataset_sha256': 'changed'})
        review = ev.report(baseline, {'CM-01':'correct','CM-02':'error',
                                      'CM-03':'insufficient','CM-04':'unreviewed'})
        self.assertEqual(review['domains']['chat_memory']['reviewed'], 3)
        self.assertNotIn('私有原始回答', ev.report_markdown(review))
        with self.assertRaisesRegex(ValueError, 'review'):
            ev.report(baseline, {'CM-01':'approved'})
        with self.assertRaisesRegex(ValueError, 'unknown'):
            ev.run(self.catalog, {'missing':{'status':'done'}})
        with self.assertRaisesRegex(ValueError, 'different dataset'):
            ev.report(baseline, rag_run={'dataset_sha256':'old'})
        feedback = ev.report(baseline, feedback_score={'dataset_sha256':'feedback-v1',
            'code_version':'test', 'model':'fake', 'cases':[
                {'case_id':'FB-01','passed':True}, {'case_id':'FB-02','passed':False}]})
        self.assertEqual(feedback['feedback_metrics']['passed'], 1)
        self.assertEqual(feedback['feedback_metrics']['failed'], 1)
        with self.assertRaisesRegex(ValueError, 'feedback evaluator'):
            ev.report(baseline, feedback_score={'dataset_sha256':'broken','cases':[
                {'case_id':'FB-01','passed':True}, {'case_id':'FB-01','passed':False}]})

    def test_output_is_private(self):
        with self.assertRaisesRegex(ValueError, 'ignored output'):
            ev._private_output(ev.ROOT / 'evals/unified/report.json')


if __name__ == '__main__':
    unittest.main()
