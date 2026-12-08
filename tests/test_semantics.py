import unittest

from service.domain import semantics
from service.domain.postings import Hit


def rule(identity, **changes):
    base = {'phrase': 'chippy paper', 'region': 'east-quay', 'container': 'paper-sack', 'decision': 'accept',
            'notice': 'local rule 16'}
    return Hit(identity, 'first', 1, semantics.clean(base | changes)), []


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.q = {'material': 'bag of chippy paper', 'region': 'east-quay', 'conditions': []}

    def test_material_phrase_uses_contiguous_words_and_normalization(self):
        q = semantics.query(self.q | {'material': 'Bag of ＣＨＩＰＰＹ paper'})
        report = semantics.evaluate([rule('paper')], q)
        self.assertEqual(report['matches'][0]['matched_span'], [2, 4])

    def test_equal_precedence_rejection_overrides_acceptance(self):
        q = semantics.query(self.q)
        report = semantics.evaluate([rule('accept'), rule('reject', decision='reject')], q)
        self.assertEqual(report['outcome'], 'container_prohibited')
        self.assertEqual(report['prohibited'][0]['id'], 'reject')

    def test_missing_material_condition_creates_prompt(self):
        q = semantics.query(self.q)
        report = semantics.evaluate([rule('accept'), rule('reject', decision='reject', requires=['laminated'])], q)
        self.assertEqual(report['outcome'], 'inspect_material_conditions')
        self.assertEqual(report['conditional'][0]['missing_conditions'], ['laminated'])

    def test_long_local_phrase_precedes_short_generic_acceptance(self):
        q = semantics.query(self.q)
        result = semantics.evaluate([rule('generic', phrase='paper', region='all'), rule('local', decision='reject')], q)
        self.assertEqual((result['outcome'], result['match_ids']), ('container_prohibited', []))

    def test_rinsed_and_food_soiled_cannot_coexist(self):
        with self.assertRaisesRegex(ValueError, 'mutually exclusive'):
            semantics.query(self.q | {'conditions': ['rinsed', 'food-soiled']})

    def test_multiple_bins_require_collection_choice(self):
        q = semantics.query(self.q)
        result = semantics.evaluate([rule('primary'), rule('secondary', container='staffed-dropoff')], q)
        self.assertEqual(result['outcome'], 'multiple_collection_options')
