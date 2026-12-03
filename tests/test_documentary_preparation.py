"""Synthetic tests for new-batch-only documentary preparation."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import patch

from alignment_store import document_identity, encode
from citation_registry import CitationRegistry, fingerprint
from documentary_attestations import COMMON_EDITION_FIELDS, DocumentaryAttestations, SCHEMA
from documentary_preparation import (
    BATCH, REPLY, expand_reply, plan_reviews, receipt_keys, record_planned_reply,
    record_planned_reviews, request_for, summarize,
)
from registry_transfer import main
from test_citation_registry import RAW, QUOTE, ENGLISH, candidate, document, ref, review
from work_library import WorkLibrary

ORIGIN = 'https://en.wikidebates.org'
POLICY = '1' * 64
DAY = '2026-11-30'


class DocumentaryPreparationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.lib = WorkLibrary(self.root / 'works.sqlite3')
        self.addCleanup(self.lib.db.close)
        self.registry = CitationRegistry(self.lib.db)
        self.doc = document()
        self.a = self.save('First French test.')
        self.b = self.save('Second French test.', span=[21, 43])
        self.store = DocumentaryAttestations(self.registry)

    def save(self, quote, doc=None, span=None):
        doc = doc or self.doc
        raw = RAW.replace(QUOTE, quote)
        rf, cand = ref(raw), candidate(doc)
        return self.registry.record(raw, rf, doc, cand,
                                    review(raw, rf, doc, cand, 'boundary_adjustment',
                                           [span or [0, 20]]))

    def plan(self, rows=None, *, retention=False, policy=POLICY):
        rows = [self.a, self.b] if rows is None else rows
        req = request_for([r['entry_sha256'] for r in rows], target_origin=ORIGIN,
                          target_policy_sha256=policy, include_retention=retention)
        return plan_reviews(self.registry, req, as_of=DAY)

    def task(self, plan, kind, receipt=None):
        tasks = [t for t in plan['tasks'].values()
                 if t['scope']['kind'] == kind and
                 (receipt is None or t['scope'].get('receipt_sha256') == receipt)]
        self.assertEqual(len(tasks), 1)
        return tasks[0]

    def attestation(self, plan, task, decision):
        doc = plan['documents'][task['document_sha256']]
        return {'schema': SCHEMA, 'document': doc, 'scope': deepcopy(task['scope']),
                'origin_receipt_sha256': task['origin_receipt_sha256'], 'auto_publish': False,
                'review': {'reviewer': 'Synthetic reviewer', 'reviewed_on': '2026-01-01',
                           'valid_until': None, 'evidence_urls': [doc['url']],
                           'note': 'Synthetic fixture only.'},
                'decision': decision}

    def edition(self, plan):
        meta = dict.fromkeys(COMMON_EDITION_FIELDS)
        meta.update(authors='Synthetic author', work='Synthetic edition', link=self.doc.url)
        return self.attestation(plan, self.task(plan, 'edition'),
                                {'metadata': meta, 'applies_to_all_passages': True,
                                 'missing_metadata_reviewed': True,
                                 'translation_credit_reviewed': True})

    def rights(self, plan, *, denied=False):
        return self.attestation(plan, self.task(plan, 'rights_document'),
                                {'status': 'denied' if denied else 'reuse_reviewed',
                                 'basis': None if denied else 'public_domain',
                                 'conditions': 'Synthetic conditions.',
                                 'all_passages_covered': True,
                                 'all_conditions_representable': not denied})

    def passage(self, plan, receipt, edition, page):
        return self.attestation(plan, self.task(plan, 'passage', receipt),
                                {'status': 'confirmed', 'edition_attestation_sha256': edition,
                                 'page': page, 'location': None,
                                 'same_work_and_authorship_confirmed': True,
                                 'full_meaning_and_boundaries_confirmed': True,
                                 'passage_metadata_reviewed': True})

    def apply(self, plan, rows):
        batch = {'schema': BATCH, 'attestations': rows}
        return record_planned_reviews(self.registry, plan, fingerprint(plan),
                                      batch, fingerprint(batch), as_of=DAY)

    def count(self):
        return self.lib.db.execute('SELECT count(*) FROM documentary_attestations_v1').fetchone()[0]

    def test_thirty_new_receipts_four_documents_shared_reviews_once(self):
        docs = [document(url='https://www.marxists.org/archive/test/' + str(i) + '.htm')
                for i in range(4)]
        rows = [self.save('Distinct French test ' + str(i), docs[i % 4], span=[i, i+10]) for i in range(30)]
        # An unrelated previously stored receipt must not enter the plan.
        result = {'recorded': 30, 'receipts': rows, 'auto_publish': False, 'rights': 'unreviewed'}
        keys = receipt_keys([result, result])
        self.assertEqual(len(keys), 30)
        with patch.object(DocumentaryAttestations, '_lookup_scope', autospec=True,
                          side_effect=DocumentaryAttestations._lookup_scope) as lookups:
            plan = self.plan(rows)
            self.assertEqual(lookups.call_count, 38)
        summary = summarize(plan)
        self.assertEqual(summary['documents'], 4)
        self.assertEqual(summary['missing_by_kind'], {'edition': 4, 'rights_document': 4, 'passage': 30})
        self.assertEqual(set(plan['receipts']), set(keys))
        self.assertNotIn(self.a['entry_sha256'], plan['receipts'])
        self.assertNotIn(ENGLISH, repr(plan))
        self.assertEqual(self.count(), 0)
        self.assertFalse(plan['auto_publish'])
        self.assertFalse(plan['fresh_documentary_verification'])
        self.assertEqual(plan, self.plan(list(reversed(rows))))

    def test_partial_explicit_recording_reuses_edition_and_rights_then_passages(self):
        first = self.plan()
        edition, rights = self.edition(first), self.rights(first)
        result = self.apply(first, [edition, rights])
        self.assertEqual(result['remaining_missing_by_kind'], {'passage': 2})
        self.assertEqual(self.apply(first, [edition, rights])['already_present'], 2)
        second = self.plan()
        self.assertEqual(summarize(second)['missing_by_kind'], {'passage': 2})
        self.assertEqual(len(second['attestations']), 2)
        passages = [self.passage(second, r['entry_sha256'], fingerprint(edition), page)
                    for r, page in zip((self.a, self.b), ('12', '28'))]
        self.assertEqual(self.apply(second, passages)['remaining_missing_by_kind'], {})
        self.assertEqual(self.count(), 4)
        # Existing projection reads these very records, with no new format.
        for r, page in zip((self.a, self.b), ('12', '28')):
            a = self.store.applicability(r['entry_sha256'], document_identity(self.doc),
                target_origin=ORIGIN, target_policy_sha256=POLICY, use_sha256='2'*64, as_of=DAY)
            self.assertEqual(a['status'], 'reviews_available')
            self.assertEqual(a['projected_metadata']['page'], page)

    def test_explicit_same_batch_edition_reference_order_independent(self):
        plan = self.plan()
        edition = self.edition(plan)
        passage = self.passage(plan, self.a['entry_sha256'], fingerprint(edition), '12')
        self.assertEqual(self.apply(plan, [passage, edition, self.rights(plan)])['inserted'], 3)
        self.assertEqual(self.apply(plan, [passage, edition])['already_present'], 2)

    def test_reject_wrong_edition_and_scope_atomically(self):
        plan = self.plan()
        edition = self.edition(plan)
        bad = self.passage(plan, self.a['entry_sha256'], 'f'*64, '12')
        with self.assertRaisesRegex(ValueError, 'passage_edition_mismatch'):
            self.apply(plan, [edition, bad])
        self.assertEqual(self.count(), 0)
        other = self.save('Not in this batch.')
        outside = self.passage(self.plan([other]), other['entry_sha256'], fingerprint(edition), '99')
        with self.assertRaisesRegex(ValueError, 'outside_plan'):
            self.apply(plan, [edition, outside])
        self.assertEqual(self.count(), 0)

    def test_denied_competing_and_future_scopes_not_replanned(self):
        plan = self.plan()
        denied = self.rights(plan, denied=True)
        self.store.record(denied)
        self.assertEqual(self.task(self.plan(), 'rights_document')['status'], 'denied')
        with self.assertRaisesRegex(ValueError, 'stale_review'):
            self.apply(plan, [self.edition(plan), self.rights(plan)])
        self.assertEqual(self.count(), 1)
        self.store.record(self.rights(plan))
        self.assertEqual(self.task(self.plan(), 'rights_document')['status'], 'competing_attestations')
        future = self.edition(plan)
        future['review']['reviewed_on'] = '2099-01-01'
        self.store.record(future)
        current = self.plan()
        self.assertEqual(self.task(current, 'edition')['status'], 'not_yet_valid')
        self.assertEqual(summarize(current)['missing_by_kind'], {'passage': 2})

    def test_new_linguistic_conflict_removes_receipt_from_planning(self):
        first = self.plan([self.a])
        self.save('First French test.', span=[21,43])
        later = self.plan([self.a])
        self.assertEqual(summarize(later)['ambiguous_receipts'], 1)
        self.assertEqual(later['tasks'], {})
        with self.assertRaisesRegex(ValueError, 'outside_plan'):
            self.apply(first, [self.edition(first)])
        self.assertEqual(self.count(), 0)

    def test_retention_optional_and_distinct_from_publication(self):
        plan = self.plan(retention=True)
        self.assertEqual(summarize(plan)['missing_by_kind'],
                         {'edition': 1, 'rights_document': 1, 'passage': 2, 'retention': 2})
        self.apply(plan, [self.edition(plan), self.rights(plan)])
        self.assertEqual(summarize(self.plan(retention=True))['missing_by_kind'],
                         {'passage': 2, 'retention': 2})
        self.assertNotIn('retention', summarize(self.plan())['missing_by_kind'])

    def test_cli_accepts_actual_record_result_and_records_against_plan(self):
        result = self.root / 'review-result.json'
        result.write_text(json.dumps({'recorded': 2, 'receipts': [self.a, self.b],
                                      'auto_publish': False, 'rights': 'unreviewed'}))
        result.chmod(0o600)
        path = self.root / 'documentary-plan.json'
        with redirect_stdout(StringIO()) as out:
            main(['--state', str(self.root), 'plan-attestations', '--record-result', str(result),
                  '--target-origin', ORIGIN, '--target-policy-sha256', POLICY, '--out', str(path)])
        summary = json.loads(out.getvalue())
        plan = json.loads(path.read_text())
        self.assertEqual(summary['plan_sha256'], fingerprint(plan))
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        batch = {'schema': BATCH, 'attestations': [self.edition(plan)]}
        path_batch = self.root / 'batch.json'
        path_batch.write_text(encode(batch) + '\n')
        path_batch.chmod(0o600)
        with redirect_stdout(StringIO()) as out:
            main(['--state', str(self.root), 'record-attestations', '--batch', str(path_batch),
                  '--sha256', fingerprint(batch), '--plan', str(path),
                  '--plan-sha256', summary['plan_sha256']])
        self.assertEqual(json.loads(out.getvalue())['inserted'], 1)
        self.assertEqual(self.count(), 1)

    def test_empty_batch_never_scans_whole_registry(self):
        self.assertEqual(summarize(self.plan([]))['receipts'], 0)
        self.assertEqual(self.plan([])['tasks'], {})
        with self.assertRaises(ValueError):
            receipt_keys([{'recorded': 1, 'receipts': [], 'rights': 'unreviewed', 'auto_publish': False}])


    def compact_reply(self, plan, rows):
        from documentary_attestations import scope_key
        result = []
        for row in rows:
            decision = deepcopy(row['decision'])
            if row['scope']['kind'] == 'passage':
                del decision['edition_attestation_sha256']
            result.append({'task_sha256': scope_key(row['document'], row['scope']),
                           'review': row['review'], 'decision': decision})
        return {'schema': REPLY, 'plan_sha256': fingerprint(plan), 'reviews': result}

    def test_compact_reply_derives_exact_scope_origin_and_edition_digest(self):
        plan = self.plan()
        edition = self.edition(plan)
        passage = self.passage(plan, self.a['entry_sha256'], fingerprint(edition), '12')
        reply = self.compact_reply(plan, [passage, self.rights(plan), edition])
        before = deepcopy(reply)
        batch = expand_reply(plan, fingerprint(plan), reply, fingerprint(reply))
        self.assertEqual({fingerprint(v) for v in batch['attestations']},
                         {fingerprint(v) for v in (passage, self.rights(plan), edition)})
        result = record_planned_reply(self.registry, plan, fingerprint(plan), reply,
                                      fingerprint(reply), as_of=DAY)
        self.assertEqual(result['inserted'], 3)
        self.assertEqual(result['remaining_missing_by_kind'], {'passage': 1})
        self.assertEqual(reply, before)

    def test_compact_reply_requires_actual_review_and_exact_edition(self):
        plan = self.plan()
        edition = self.edition(plan)
        passage = self.passage(plan, self.a['entry_sha256'], fingerprint(edition), '12')
        reply = self.compact_reply(plan, [passage])
        with self.assertRaisesRegex(ValueError, 'edition_required'):
            expand_reply(plan, fingerprint(plan), reply, fingerprint(reply))
        reply = self.compact_reply(plan, [edition, passage])
        del reply['reviews'][1]['decision']['full_meaning_and_boundaries_confirmed']
        with self.assertRaises(ValueError):
            record_planned_reply(self.registry, plan, fingerprint(plan), reply,
                                 fingerprint(reply), as_of=DAY)
        self.assertEqual(self.count(), 0)

    def shared_chapter_reply(self):
        docs = [document(url='https://www.marxists.org/archive/test/chapter-' + str(i) + '.htm')
                for i in range(2)]
        rows = [self.save('Reviewed chapter passage ' + str(i), doc)
                for i, doc in enumerate(docs)]
        plan = self.plan(rows)
        urls = [doc.url for doc in docs]
        common = {'reviewer': 'Synthetic reviewer', 'reviewed_on': '2026-01-01',
                  'valid_until': None, 'evidence_urls': ['https://example.org/edition'],
                  'note': 'Synthetic common review of both explicitly listed chapter documents.'}
        meta = dict.fromkeys(COMMON_EDITION_FIELDS - {'link'})
        meta.update(authors='Synthetic author', work='Synthetic edition', publisher='Synthetic publisher')
        groups = [
            {'task_sha256s': [key for key, task in plan['tasks'].items()
                              if task['scope']['kind'] == 'edition'],
             'reviewed_target_urls': urls, 'review': deepcopy(common),
             'decision': {'metadata': meta, 'applies_to_all_passages': True,
                          'missing_metadata_reviewed': True, 'translation_credit_reviewed': True}},
            {'task_sha256s': [key for key, task in plan['tasks'].items()
                              if task['scope']['kind'] == 'rights_document'],
             'reviewed_target_urls': urls, 'review': deepcopy(common),
             'decision': {'status': 'reuse_reviewed', 'basis': 'public_domain',
                          'conditions': 'Synthetic review of the rights for both documents.',
                          'all_passages_covered': True, 'all_conditions_representable': True}},
        ]
        for number, (key, task) in enumerate(
                ((key, task) for key, task in plan['tasks'].items()
                 if task['scope']['kind'] == 'passage'), 1):
            doc = plan['documents'][task['document_sha256']]
            groups.append({'task_sha256': key,
                           'review': {**deepcopy(common), 'evidence_urls': [doc['url']]},
                           'decision': {'status': 'confirmed', 'page': str(number),
                                        'location': 'Chapter passage',
                                        'same_work_and_authorship_confirmed': True,
                                        'full_meaning_and_boundaries_confirmed': True,
                                        'passage_metadata_reviewed': True}})
        return docs, rows, plan, {'schema': REPLY, 'plan_sha256': fingerprint(plan),
                                   'reviews': groups}

    def test_shared_chapter_reply_records_reusable_exact_document_scopes(self):
        docs, rows, plan, reply = self.shared_chapter_reply()
        before = deepcopy(reply)
        batch = expand_reply(plan, fingerprint(plan), reply, fingerprint(reply))
        self.assertEqual(len(batch['attestations']), 6)
        for value in batch['attestations']:
            self.assertIn(value['document']['url'], [doc.url for doc in docs])
            if value['scope']['kind'] == 'edition':
                self.assertEqual(value['decision']['metadata']['link'], value['document']['url'])
                self.assertEqual(value['review']['evidence_urls'],
                                 ['https://example.org/edition', value['document']['url']])
        result = record_planned_reply(self.registry, plan, fingerprint(plan), reply,
                                      fingerprint(reply), as_of=DAY)
        self.assertEqual(result['inserted'], 6)
        self.assertEqual(result['remaining_missing_by_kind'], {})
        self.assertEqual(record_planned_reply(self.registry, plan, fingerprint(plan), reply,
                                             fingerprint(reply), as_of=DAY)['already_present'], 6)
        self.assertEqual(reply, before)
        for doc, row in zip(docs, rows):
            applicability = self.store.applicability(
                row['entry_sha256'], document_identity(doc), target_origin=ORIGIN,
                target_policy_sha256=POLICY, use_sha256='2'*64, as_of=DAY)
            self.assertEqual(applicability['status'], 'reviews_available')
        # A later Work using a different passage in an already reviewed
        # chapter needs only its own passage attestation.
        next_rows = [self.save('Later Work passage ' + str(i), doc, span=[21, 43])
                     for i, doc in enumerate(docs)]
        self.assertEqual(summarize(self.plan(next_rows))['missing_by_kind'], {'passage': 2})
        unknown = self.save('Unreviewed chapter.',
                            document(url='https://www.marxists.org/archive/test/chapter-3.htm'))
        self.assertEqual(summarize(self.plan([unknown]))['missing_by_kind'],
                         {'edition': 1, 'rights_document': 1, 'passage': 1})
        self.assertEqual(self.count(), 6)

    def test_shared_chapter_reply_rejects_nonexplicit_or_contextual_scope(self):
        _, _, plan, original = self.shared_chapter_reply()
        for fault in ('url', 'duplicate', 'scope', 'link', 'rights', 'overlap',
                      'outside_plan', 'missing_evidence'):
            with self.subTest(fault=fault):
                reply = deepcopy(original)
                edition, rights = reply['reviews'][:2]
                if fault == 'url':
                    edition['reviewed_target_urls'][0] = 'https://example.org/unreviewed'
                elif fault == 'duplicate':
                    edition['task_sha256s'][1] = edition['task_sha256s'][0]
                elif fault == 'scope':
                    edition['task_sha256s'][0] = reply['reviews'][2]['task_sha256']
                elif fault == 'link':
                    edition['decision']['metadata']['link'] = edition['reviewed_target_urls'][0]
                elif fault == 'rights':
                    rights['decision']['basis'] = 'reviewed_quotation_exception'
                elif fault == 'overlap':
                    reply['reviews'].append(deepcopy(edition))
                elif fault == 'outside_plan':
                    edition['task_sha256s'][0] = 'f'*64
                elif fault == 'missing_evidence':
                    rights['review']['evidence_urls'] = []
                with self.assertRaises(ValueError):
                    record_planned_reply(self.registry, plan, fingerprint(plan), reply,
                                         fingerprint(reply), as_of=DAY)
                self.assertEqual(self.count(), 0)

    def test_shared_chapter_reply_cannot_overwrite_concurrent_review(self):
        _, _, plan, reply = self.shared_chapter_reply()
        batch = expand_reply(plan, fingerprint(plan), reply, fingerprint(reply))
        edition = next(value for value in batch['attestations']
                       if value['scope']['kind'] == 'edition')
        edition['decision']['metadata']['publisher'] = 'A competing publisher'
        self.store.record(edition)
        with self.assertRaisesRegex(ValueError, 'stale_review'):
            record_planned_reply(self.registry, plan, fingerprint(plan), reply,
                                 fingerprint(reply), as_of=DAY)
        self.assertEqual(self.count(), 1)

    def test_compact_reply_cli_with_already_reviewed_edition(self):
        first = self.plan()
        edition = self.edition(first)
        self.apply(first, [edition, self.rights(first)])
        plan = self.plan()
        passage = self.passage(plan, self.b['entry_sha256'], fingerprint(edition), '28')
        reply = self.compact_reply(plan, [passage])
        plan_path, reply_path = self.root / 'plan.json', self.root / 'reply.json'
        for path, value in ((plan_path, plan), (reply_path, reply)):
            path.write_text(encode(value) + '\n')
            path.chmod(0o600)
        with redirect_stdout(StringIO()) as out:
            main(['--state', str(self.root), 'record-attestations',
                  '--plan', str(plan_path), '--plan-sha256', fingerprint(plan),
                  '--reply', str(reply_path), '--sha256', fingerprint(reply)])
        self.assertEqual(json.loads(out.getvalue())['inserted'], 1)
        self.assertEqual(self.count(), 3)


if __name__ == '__main__':
    unittest.main()
