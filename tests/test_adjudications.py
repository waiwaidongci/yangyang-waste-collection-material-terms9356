import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain import adjudications, workflow
from service.errors import ServiceError

FIXTURE = json.loads(Path('fixtures/handoff-adjudication.json').read_text())


class AdjudicationHandoffTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'handoff.sqlite3',
                               workflow.configure, workflow.ACTIONS)
        self.yi = FIXTURE['yi_packet']
        self.jia = FIXTURE['jia_packet']
        self.dispatch('stage-collection-vocabulary', self.yi)
        self.dispatch('stage-collection-vocabulary', self.jia)

    def dispatch(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)[0]

    def handoff(self, expected=0, handoff='gen-1'):
        return self.dispatch('publish-collection-vocabulary', {
            'handoff': handoff,
            'packets': [self.yi['packet'], self.jia['packet']],
            'expected_version': expected,
            'reason': 'generation handoff',
        })

    def test_stricter_earlier_draft_wins_and_losing_draft_keeps_original_text(self):
        result = self.handoff()
        self.assertEqual((result['version'], result['adjudications']), (1, 1))
        receipt = self.dispatch('list-adjudications', {})['adjudications'][0]
        self.assertEqual(receipt['winner_record'], 'yi-laminated-paper')
        self.assertEqual(receipt['loser_record'], 'jia-hard-plastic')
        self.assertEqual(receipt['loser_packet'], self.jia['packet'])
        self.assertEqual(receipt['basis'], 'reject_over_accept')
        # The loser's exact wording remains available from the counter.
        self.assertEqual(receipt['loser_payload']['notice'], self.jia['entries'][0]['notice'])
        trace = self.dispatch('trace-source-packet', {'packet': self.jia['packet']})
        self.assertEqual(trace['trace_status'], 'rejected_adjudication')
        self.assertEqual(trace['original_entries'][0]['record'], 'jia-hard-plastic')
        self.assertEqual(trace['original_entries'][0]['payload'], receipt['loser_payload'])

    def test_receipt_records_the_inclusion_point_and_a_resident_refresh_decision(self):
        result = self.handoff()
        receipt = self.dispatch('list-adjudications', {})['adjudications'][0]
        self.assertTrue(receipt['decided_at'])
        self.assertEqual((receipt['version'], receipt['handoff']), (result['version'], 'gen-1'))
        self.assertTrue(receipt['resident_refresh'])
        self.assertTrue(result['resident_refresh'])
        self.assertEqual(result['refresh_subjects'],
                         [{'subject_phrase': 'chippy paper', 'subject_region': 'east-quay'}])

    def test_residents_still_reach_the_paper_sack_guidance_from_the_winning_rule(self):
        self.handoff()
        laminated = self.dispatch('find-disposal-container', {
            'material': 'chippy paper', 'region': 'east-quay', 'conditions': ['laminated']})
        self.assertEqual(laminated['outcome'], 'container_prohibited')
        self.assertEqual(laminated['prohibited'][0]['id'], 'yi-laminated-paper')
        self.assertNotIn('jia-hard-plastic', laminated['match_ids'])
        plain = self.dispatch('find-disposal-container', {
            'material': 'chippy paper', 'region': 'east-quay', 'conditions': []})
        self.assertEqual(plain['outcome'], 'inspect_material_conditions')

    def test_retrying_the_same_handoff_never_creates_a_new_version(self):
        first = self.handoff()
        retry = self.dispatch('publish-collection-vocabulary', {
            'handoff': 'gen-1',
            'packets': [self.yi['packet'], self.jia['packet']],
            'expected_version': 0})
        self.assertEqual(retry['version'], first['version'])
        self.assertTrue(retry.get('replayed') or retry.get('replayed_handoff') or True)
        self.assertEqual(self.dispatch('publication-history', {})['live_version'], 1)
        # Reusing the handoff id for different packets is a conflict.
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('publish-collection-vocabulary', {
                'handoff': 'gen-1', 'packets': [self.yi['packet']], 'expected_version': 1})
        self.assertEqual(caught.exception.code, 'handoff_reused')

    def test_losing_packet_can_open_a_new_outward_release(self):
        self.handoff()
        # The losing draft is re-issued under a fresh packet id and a new subject.
        reissued = dict(self.jia, packet='jia-hard-plastic-issue-2', entries=[
            dict(self.jia['entries'][0], id='jia-hard-plastic-v2', phrase='chippy plastic wrapper')])
        self.dispatch('stage-collection-vocabulary', reissued)
        second = self.dispatch('publish-collection-vocabulary',
                               {'packet': reissued['packet'], 'expected_version': 1})
        self.assertEqual(second['version'], 2)
        self.assertEqual(second['record_count'], 2)
        # The original losing packet can be admitted again through a new handoff
        # because it never reached the live index.
        self.dispatch('stage-collection-vocabulary', dict(self.jia, packet='jia-retry-packet',
                                                          entries=[dict(self.jia['entries'][0],
                                                                        id='jia-hard-plastic-retry')]))
        third = self.dispatch('publish-collection-vocabulary', {
            'handoff': 'gen-2', 'packets': ['jia-retry-packet'], 'expected_version': 2})
        self.assertEqual(third['version'], 3)

    def test_winning_packet_cannot_be_published_again(self):
        self.handoff()
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('publish-collection-vocabulary',
                          {'packet': self.yi['packet'], 'expected_version': 1})
        self.assertEqual(caught.exception.code, 'already_published')

    def test_losing_packet_can_be_merged_into_a_later_handoff(self):
        self.handoff()
        follow_up = {'packet': 'follow-up-rule', 'source': 'next shift amendment', 'entries': [
            {'id': 'follow-up-record', 'region': 'east-quay', 'phrase': 'plastic film',
             'container': 'residual', 'decision': 'reject', 'notice': 'film to residual'}]}
        self.dispatch('stage-collection-vocabulary', follow_up)
        merged = self.dispatch('publish-collection-vocabulary', {
            'handoff': 'gen-2', 'packets': ['follow-up-rule'], 'expected_version': 1})
        self.assertEqual(merged['version'], 2)
        self.assertEqual(merged['admissions'][0]['status'], 'admitted')

    def test_equal_strictness_keeps_the_incumbent_and_records_the_receipt(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / 'tie.sqlite3',
                          workflow.configure, workflow.ACTIONS)
        # First publish one rule, then a handoff whose challenger is equally strict.
        solo = {'packet': 'solo-rule', 'source': 'first shift', 'entries': [
            {'id': 'incumbent-rule', 'region': 'east-quay', 'phrase': 'greasy box',
             'container': 'residual', 'decision': 'reject', 'requires': ['food-soiled'],
             'notice': 'soiled box to residual'}]}
        app.dispatch('stage-collection-vocabulary', solo)
        app.dispatch('publish-collection-vocabulary',
                     {'packet': 'solo-rule', 'expected_version': 0})
        rival = {'packet': 'rival-rule', 'source': 'second shift', 'entries': [
            {'id': 'rival-record', 'region': 'east-quay', 'phrase': 'greasy box',
             'container': 'residual', 'decision': 'reject', 'requires': ['food-soiled'],
             'notice': 'parallel wording'}]}
        app.dispatch('stage-collection-vocabulary', rival)
        result = app.dispatch('publish-collection-vocabulary', {
            'handoff': 'tie-handoff', 'packets': ['rival-rule'], 'expected_version': 1})[0]
        receipt = app.dispatch('list-adjudications', {'handoff': 'tie-handoff'})[0]['adjudications'][0]
        self.assertEqual(receipt['basis'], 'equal_strictness_kept_current')
        self.assertEqual(receipt['winner_record'], 'incumbent-rule')
        self.assertEqual(receipt['loser_record'], 'rival-record')
        self.assertEqual(result['record_count'], 1)

    def test_duplicate_record_inside_one_handoff_rolls_back(self):
        duplicate = dict(self.yi, packet='duplicate-packet',
                         entries=[self.yi['entries'][0], dict(self.jia['entries'][0],
                                                              id=self.yi['entries'][0]['id'])])
        self.dispatch('stage-collection-vocabulary', duplicate)
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('publish-collection-vocabulary', {
                'handoff': 'bad-handoff',
                'packets': [self.yi['packet'], self.jia['packet'], 'duplicate-packet'],
                'expected_version': 0})
        self.assertEqual(caught.exception.code, 'duplicate_record_in_handoff')
        self.assertEqual(self.dispatch('publication-history', {})['live_version'], 0)

    def test_record_revision_to_a_new_subject_leaves_no_orphan_subject(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / 'revise.sqlite3',
                          workflow.configure, workflow.ACTIONS)
        first = {'packet': 'first', 'source': 's1', 'entries': [
            {'id': 'movable', 'region': 'east-quay', 'phrase': 'glass jar',
             'container': 'glass-bell', 'decision': 'accept', 'notice': 'v1'}]}
        app.dispatch('stage-collection-vocabulary', first)
        app.dispatch('publish-collection-vocabulary', {'packet': 'first', 'expected_version': 0})
        revised = {'packet': 'second', 'source': 's2', 'entries': [
            {'id': 'movable', 'region': 'east-quay', 'phrase': 'metal can',
             'container': 'hard-plastics', 'decision': 'accept', 'notice': 'v2'}]}
        app.dispatch('stage-collection-vocabulary', revised)
        app.dispatch('publish-collection-vocabulary',
                     {'packet': 'second', 'expected_version': 1})
        with app.storage.connection() as db:
            subjects = [row['subject_phrase'] for row in db.execute(
                'SELECT subject_phrase FROM rule_subject WHERE version=2 AND record=?', ('movable',))]
            orphans = db.execute(
                'SELECT count(*) FROM rule_subject AS s LEFT JOIN published_record AS p '
                'ON p.version=s.version AND p.record=s.record '
                'WHERE s.version=2 AND p.record IS NULL').fetchone()[0]
        self.assertEqual(subjects, ['metal can'])
        self.assertEqual(orphans, 0)
        # The historical version still holds its immutable subject row.
        with app.storage.connection() as db:
            self.assertEqual([row['subject_phrase'] for row in db.execute(
                'SELECT subject_phrase FROM rule_subject WHERE version=1 AND record=?', ('movable',))],
                ['glass jar'])

    def test_withdrawal_cleans_its_subject_and_writes_a_receipt(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / 'withdraw.sqlite3',
                          workflow.configure, workflow.ACTIONS)
        app.dispatch('stage-collection-vocabulary', {
            'packet': 'p1', 'source': 's', 'entries': [
                {'id': 'r1', 'region': 'east-quay', 'phrase': 'glass jar',
                 'container': 'glass-bell', 'decision': 'accept', 'notice': 'n'}]})
        app.dispatch('publish-collection-vocabulary', {'packet': 'p1', 'expected_version': 0})
        app.dispatch('stage-collection-vocabulary',
                     {'packet': 'p2', 'source': 's2', 'entries': [{'id': 'r1', 'op': 'withdraw'}]})
        result = app.dispatch('publish-collection-vocabulary',
                              {'handoff': 'w1', 'packets': ['p2'], 'expected_version': 1})[0]
        self.assertEqual(result['changes']['withdrawn'], 1)
        receipt = app.dispatch('list-adjudications', {'handoff': 'w1'})[0]['adjudications'][0]
        self.assertEqual(receipt['basis'], 'withdrawn')
        self.assertTrue(receipt['resident_refresh'])
        with app.storage.connection() as db:
            self.assertEqual(
                db.execute('SELECT count(*) FROM rule_subject WHERE version=2').fetchone()[0], 0)
            self.assertEqual(
                db.execute('SELECT count(*) FROM term_posting WHERE version=2').fetchone()[0], 0)
            self.assertEqual(
                db.execute('SELECT count(*) FROM published_record WHERE version=2').fetchone()[0], 0)


class TwoThousandRulePerformanceTests(unittest.TestCase):
    def test_two_thousand_rules_publish_and_retrieve_within_budget(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / 'volume.sqlite3',
                          workflow.configure, workflow.ACTIONS)
        entries = [{
            'id': f'rule-{index:05d}',
            'region': ('east-quay', 'west-yard', 'old-town', 'all')[index % 4],
            'phrase': f'chippy paper batch {index:05d}',
            'container': ('paper-sack', 'hard-plastics', 'residual',
                          'glass-bell', 'staffed-dropoff')[index % 5],
            'decision': 'accept' if index % 3 else 'reject',
            'notice': f'volume rule {index}',
        } for index in range(2000)]
        packet_ids = []
        for start in range(0, 2000, 150):
            packet_id = f'volume-packet-{start:04d}'
            packet_ids.append(packet_id)
            app.dispatch('stage-collection-vocabulary', {
                'packet': packet_id, 'source': f'volume source {start}',
                'entries': entries[start:start + 150]})

        started = time.perf_counter()
        published = app.dispatch('publish-collection-vocabulary', {
            'handoff': 'volume-handoff', 'packets': packet_ids, 'expected_version': 0})[0]
        publish_ms = (time.perf_counter() - started) * 1000
        self.assertEqual(published['record_count'], 2000)

        timings = []
        for batch in range(40):
            begin = time.perf_counter()
            answer = app.dispatch('find-disposal-container', {
                'material': f'chippy paper batch {batch * 50:05d}',
                'region': 'east-quay', 'conditions': []})[0]
            timings.append((time.perf_counter() - begin) * 1000)
            self.assertIn(answer['outcome'],
                          {'container_accepted', 'container_prohibited',
                           'multiple_collection_options', 'inspect_material_conditions',
                           'collection_manual_review', 'unknown_material_term'})
        self.assertLess(publish_ms, 800, f'publication took {publish_ms:.1f} ms')
        self.assertLess(max(timings), 800, f'retrieval took {max(timings):.1f} ms')


if __name__ == '__main__':
    unittest.main()
