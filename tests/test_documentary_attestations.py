"""Synthetic documentary evidence only: no network, real rights or receipts."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from alignment_store import document_identity
from citation_registry import CitationRegistry, fingerprint
from documentary_attestations import (
    COMMON_EDITION_FIELDS, SCHEMA, DocumentaryAttestations, validate_attestation,
)
from registry_transfer import BUNDLE, BUNDLE_WITH_ATTESTATIONS, export_bundle, import_bundle
from test_citation_registry import RAW, QUOTE, ENGLISH, candidate, document, ref, review
from work_library import WorkLibrary

ORIGIN = 'https://en.wikidebates.org'
POLICY = '1' * 64
USE_A = '2' * 64
USE_B = '3' * 64


class DocumentaryAttestationsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'works.sqlite3'
        self.lib = WorkLibrary(self.path)
        self.addCleanup(self.lib.db.close)
        self.registry = CitationRegistry(self.lib.db)
        self.doc = document()
        self.identity = document_identity(self.doc)
        self.a = self.save_receipt(RAW, self.doc, [[0, 20]])
        self.b = self.save_receipt(RAW.replace(QUOTE, 'Une autre phrase de test.'),
                                   self.doc, [[21, 43]])
        self.old_rows = self.lib.db.execute(
            'SELECT * FROM prepared_citations_v1 ORDER BY entry_sha256').fetchall()
        self.store = DocumentaryAttestations(self.registry)

    def save_receipt(self, raw, doc, ranges):
        rf, cand = ref(raw), candidate(doc)
        rv = review(raw, rf, doc, cand, 'boundary_adjustment', ranges)
        return self.registry.record(raw, rf, doc, cand, rv)['entry_sha256']

    def edition(self):
        metadata = dict.fromkeys(COMMON_EDITION_FIELDS)
        metadata.update(authors='Test author', work='Test edition',
                        translation_credit='Test translator', link=self.doc.url)
        return {
            'schema': SCHEMA, 'document': self.identity, 'scope': {'kind': 'edition'},
            'origin_receipt_sha256': self.a, 'auto_publish': False,
            'review': {'reviewer': 'test-editor', 'reviewed_on': '2026-01-01',
                       'valid_until': None, 'evidence_urls': [self.doc.url],
                       'note': 'Synthetic review fixture, not a real decision.'},
            'decision': {'metadata': metadata, 'applies_to_all_passages': True,
                         'missing_metadata_reviewed': True,
                         'translation_credit_reviewed': True},
        }

    def rights(self, *, per_use=False):
        v = self.edition()
        scope = {'kind': 'rights_use' if per_use else 'rights_document',
                 'target_origin': ORIGIN, 'target_policy_sha256': POLICY}
        if per_use:
            scope.update(receipt_sha256=self.a, use_sha256=USE_A)
        v['scope'] = scope
        v['decision'] = {
            'status': 'reuse_reviewed',
            'basis': 'reviewed_quotation_exception' if per_use else 'compatible_license',
            'conditions': 'Synthetic attribution conditions.',
            'all_passages_covered': not per_use, 'all_conditions_representable': True,
        }
        return v

    def lookup(self, receipt=None, doc=None, **kwargs):
        opts = {'target_origin': ORIGIN, 'target_policy_sha256': POLICY,
                'use_sha256': USE_A, 'as_of': '2026-02-01'}
        opts.update(kwargs)
        return self.store.lookup(receipt or self.a, doc or self.identity, **opts)

    def test_edition_and_document_rights_shared_across_two_receipts(self):
        edition = self.edition()
        digest = self.store.record(edition)
        self.assertEqual(self.store.record(edition), digest)
        self.store.record(self.rights())
        with WorkLibrary(self.path) as other:
            self.store = DocumentaryAttestations(CitationRegistry(other.db))
            for key in (self.a, self.b):
                result = self.lookup(key)
                self.assertEqual(result['edition']['status'], 'attestation_found')
                self.assertEqual(result['edition']['attestations'][0]['attestation_sha256'], digest)
                self.assertEqual(result['rights_document']['status'], 'attestation_found')
                self.assertEqual(result['rights_use']['status'], 'missing')
                self.assertFalse(result['auto_publish'])
                self.assertFalse(result['fresh_documentary_verification'])
        rows = self.lib.db.execute(
            'SELECT * FROM prepared_citations_v1 ORDER BY entry_sha256').fetchall()
        self.assertEqual(rows, self.old_rows)
        self.assertEqual(len(self.lib.db.execute(
            'SELECT * FROM documentary_attestations_v1').fetchall()), 2)
        self.assertNotIn(QUOTE, repr(rows))
        self.assertNotIn(ENGLISH, repr(self.lib.export()))

    def test_use_rights_never_shared_with_another_receipt_or_context(self):
        self.store.record(self.rights(per_use=True))
        self.assertEqual(self.lookup()['rights_use']['status'], 'attestation_found')
        for result in (self.lookup(self.b), self.lookup(use_sha256=USE_B),
                       self.lookup(target_policy_sha256='4' * 64),
                       self.lookup(target_origin='https://other.example.org')):
            self.assertEqual(result['rights_use']['status'], 'missing')
            self.assertEqual(result['rights_document']['status'], 'missing')

    def test_changed_body_or_blocks_never_reuse_document_attestation(self):
        self.store.record(self.edition())
        for i, doc in enumerate((document(digest='d' * 64),
                                 document(blocks=[ENGLISH[:20], ENGLISH[20:]]))):
            key = self.save_receipt(RAW.replace(QUOTE, 'Autre passage ' + str(i)), doc, [[0, 10]])
            self.assertEqual(self.lookup(key, document_identity(doc))['edition']['status'], 'missing')
            with self.assertRaises(ValueError):
                self.lookup(self.a, document_identity(doc))

    def test_expired_future_and_competing_records_are_distinct(self):
        first = self.rights()
        first['review']['valid_until'] = '2026-01-31'
        self.store.record(first)
        self.assertEqual(self.lookup(as_of='2025-12-31')['rights_document']['status'], 'not_yet_valid')
        self.assertEqual(self.lookup(as_of='2026-01-31')['rights_document']['status'], 'attestation_found')
        self.assertEqual(self.lookup()['rights_document']['status'], 'expired')
        second = self.rights()
        second['decision'].update(status='denied', basis=None, all_conditions_representable=False)
        self.store.record(second)
        result = self.lookup()['rights_document']
        self.assertEqual(result['status'], 'competing_attestations')
        self.assertEqual(len(result['attestations']), 2)

    def test_contextual_denial_is_not_erased_by_document_review(self):
        self.store.record(self.rights())
        denial = self.rights(per_use=True)
        denial['decision'].update(status='denied', basis=None, all_conditions_representable=False)
        self.store.record(denial)
        result = self.lookup()
        self.assertEqual(result['rights_use']['attestations'][0]['entry']['decision']['status'], 'denied')
        self.assertFalse(result['auto_publish'])

    def test_reject_invalid_scope_origin_metadata_and_rights(self):
        bad = self.rights()
        bad['decision']['basis'] = 'reviewed_quotation_exception'
        with self.assertRaises(ValueError):
            self.store.record(bad)
        bad = self.rights()
        bad['decision']['all_conditions_representable'] = False
        with self.assertRaises(ValueError):
            self.store.record(bad)
        bad = self.edition()
        bad['decision']['metadata']['page'] = '12'
        with self.assertRaises(ValueError):
            self.store.record(bad)
        bad = deepcopy(self.edition())
        bad['document']['body_sha256'] = 'f' * 64
        with self.assertRaises(ValueError):
            self.store.record(bad)
        bad = self.edition()
        bad['origin_receipt_sha256'] = 'e' * 64
        with self.assertRaises(ValueError):
            self.store.record(bad)
        bad = self.rights(per_use=True)
        bad['scope']['receipt_sha256'] = self.b
        with self.assertRaises(ValueError):
            validate_attestation(bad)
        bad = self.rights()
        bad['auto_publish'] = True
        with self.assertRaises(ValueError):
            self.store.record(bad)
        self.assertEqual(self.lookup()['edition']['status'], 'missing')

    def test_corrupt_record_fails_closed(self):
        self.store.record(self.edition())
        with self.lib.db:
            self.lib.db.execute("UPDATE documentary_attestations_v1 SET entry='{}'")
        with self.assertRaises(ValueError):
            self.lookup()


    def destination(self):
        lib = WorkLibrary(self.path.parent / 'destination.sqlite3')
        self.addCleanup(lib.db.close)
        return CitationRegistry(lib.db)

    def test_extended_snapshot_roundtrip_and_legacy_default(self):
        legacy = export_bundle(self.registry)
        self.assertEqual(legacy['schema'], BUNDLE)
        self.store.record(self.edition())
        self.store.record(self.rights())
        denied = self.rights(per_use=True)
        denied['decision'].update(status='denied', basis=None,
                                  all_conditions_representable=False)
        self.store.record(denied)
        self.assertEqual(export_bundle(self.registry), legacy)
        bundle = export_bundle(self.registry, include_attestations=True)
        self.assertEqual(bundle['schema'], BUNDLE_WITH_ATTESTATIONS)
        self.assertEqual(bundle['entries'], legacy['entries'])
        self.assertEqual(len(bundle['documentary_attestations']), 3)
        self.assertNotIn(QUOTE, repr(bundle))
        self.assertNotIn(ENGLISH, repr(bundle))
        dest = self.destination()
        result = import_bundle(dest, bundle, fingerprint(bundle))
        self.assertEqual((result['inserted'], result['attestations_inserted']), (2, 3))
        self.assertFalse(result['auto_publish'])
        self.assertFalse(result['fresh_documentary_verification'])
        self.assertEqual(export_bundle(dest, include_attestations=True), bundle)
        repeated = import_bundle(dest, bundle, fingerprint(bundle))
        self.assertEqual((repeated['inserted'], repeated['attestations_inserted']), (0, 0))
        self.assertEqual(repeated['attestations_already_present'], 3)
        self.store = DocumentaryAttestations(dest)
        self.assertEqual(self.lookup()['rights_use']['attestations'][0]['entry']['decision']['status'],
                         'denied')
        self.assertEqual(self.lookup(self.b)['edition']['status'], 'attestation_found')
        # A later legacy snapshot does not erase any attestation.
        import_bundle(dest, legacy, fingerprint(legacy))
        self.assertEqual(export_bundle(dest, include_attestations=True), bundle)

    def test_extended_snapshot_requires_origin_and_canonical_rows(self):
        self.store.record(self.edition())
        bundle = export_bundle(self.registry, include_attestations=True)
        dest = self.destination()
        mutations = []
        missing = deepcopy(bundle)
        missing['entries'] = [r for r in missing['entries'] if r['entry_sha256'] != self.a]
        mutations.append(missing)
        duplicate = deepcopy(bundle)
        duplicate['documentary_attestations'] *= 2
        mutations.append(duplicate)
        forged = deepcopy(bundle)
        forged['documentary_attestations'][0]['entry']['review']['note'] = 'Changed note'
        mutations.append(forged)
        wrong_doc = deepcopy(bundle)
        row = wrong_doc['documentary_attestations'][0]
        row['entry']['document']['body_sha256'] = 'e' * 64
        row['attestation_sha256'] = fingerprint(row['entry'])
        mutations.append(wrong_doc)
        for bad in mutations:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                import_bundle(dest, bad, fingerprint(bad))
            self.assertEqual(export_bundle(dest)['entries'], [])
            self.assertEqual(export_bundle(dest, include_attestations=True)
                             ['documentary_attestations'], [])
        with self.assertRaises(ValueError):
            import_bundle(dest, bundle, '0' * 64)

    def test_extended_transfer_preserves_local_competing_attestations(self):
        original = self.edition()
        self.store.record(original)
        bundle = export_bundle(self.registry, include_attestations=True)
        dest = self.destination()
        legacy = export_bundle(self.registry)
        import_bundle(dest, legacy, fingerprint(legacy))
        local = DocumentaryAttestations(dest)
        changed = deepcopy(original)
        changed['decision']['metadata']['work'] = 'Another test edition'
        local.record(changed)
        import_bundle(dest, bundle, fingerprint(bundle))
        self.store = local
        result = self.lookup()['edition']
        self.assertEqual(result['status'], 'competing_attestations')
        self.assertEqual(len(result['attestations']), 2)

    def test_extended_export_rejects_partial_scope_or_corrupt_attestation(self):
        self.store.record(self.edition())
        for scope in ({'source_keys': []}, {'known': {}}, {'selection': {}}):
            with self.assertRaises(ValueError):
                export_bundle(self.registry, include_attestations=True, **scope)
        with self.lib.db:
            self.lib.db.execute("UPDATE documentary_attestations_v1 SET entry='{}'")
        with self.assertRaises(ValueError):
            export_bundle(self.registry, include_attestations=True)
        self.assertEqual(len(export_bundle(self.registry)['entries']), 2)


    def passage(self, edition_sha, receipt=None, **updates):
        receipt = receipt or self.a
        value = self.edition()
        value['origin_receipt_sha256'] = receipt
        value['scope'] = {'kind': 'passage', 'receipt_sha256': receipt}
        value['decision'] = {
            'status': 'confirmed', 'edition_attestation_sha256': edition_sha,
            'page': '12', 'location': 'Synthetic chapter',
            'same_work_and_authorship_confirmed': True,
            'full_meaning_and_boundaries_confirmed': True,
            'passage_metadata_reviewed': True,
            **updates,
        }
        return value

    def applicability(self, receipt=None, **kwargs):
        opts = {'target_origin': ORIGIN, 'target_policy_sha256': POLICY,
                'use_sha256': USE_A, 'as_of': '2026-02-01'}
        opts.update(kwargs)
        return self.store.applicability(receipt or self.a, self.identity, **opts)

    def complete_document(self, *, credit=True):
        edition = self.edition()
        # The synthetic credit is explicitly represented in reviewed metadata.
        if credit:
            edition['decision']['metadata']['publisher'] = 'Test publisher; Test translator'
        else:
            edition['decision']['metadata']['translation_credit'] = None
        edition_sha = self.store.record(edition)
        self.store.record(self.rights())
        return edition_sha

    def test_applicability_shares_document_but_not_passage_review(self):
        edition_sha = self.complete_document()
        self.store.record(self.passage(edition_sha))
        result = self.applicability()
        self.assertEqual(result['status'], 'reviews_available')
        self.assertFalse(result['auto_publish'])
        self.assertFalse(result['fresh_documentary_verification'])
        self.assertEqual(self.applicability(self.b)['reasons'], ['passage:missing'])
        self.store.record(self.passage(edition_sha, self.b, page='28', location=None))
        result_b = self.applicability(self.b)
        self.assertEqual(result_b['status'], 'reviews_available')
        self.assertEqual(result['projected_metadata']['page'], '12')
        self.assertEqual(result_b['projected_metadata']['page'], '28')
        self.assertIsNone(result_b['projected_metadata']['location'])
        self.assertNotIn('translation_credit', result_b['projected_metadata'])
        self.assertIn('Test translator', result_b['projected_metadata']['publisher'])
        self.assertEqual(result_b['scopes']['passage']['attestations'][0]['entry']['decision']['page'],
                         '28')
        self.assertEqual(result['scopes']['edition'], result_b['scopes']['edition'])

    def test_applicability_never_infers_review_or_credit(self):
        edition_sha = self.store.record(self.edition())
        self.store.record(self.rights())
        self.assertIn('passage:missing', self.applicability()['reasons'])
        self.store.record(self.passage(edition_sha))
        self.assertEqual(self.applicability()['reasons'], ['edition:translation_credit_not_represented'])
        self.assertEqual(self.applicability()['status'], 'documentary_review_required')
        self.assertIsNone(self.applicability()['projected_metadata'])

    def test_applicability_rejects_wrong_edition_passage_and_rights_context(self):
        edition_sha = self.complete_document(credit=False)
        wrong = self.passage('f' * 64)
        self.store.record(wrong)
        self.assertIn('passage:edition_attestation_mismatch', self.applicability()['reasons'])
        self.store.record(self.passage(edition_sha, self.b))
        for kwargs in ({'target_origin': 'https://other.example.org'},
                       {'target_policy_sha256': 'f' * 64}):
            self.assertIn('applicable_rights_missing', self.applicability(self.b, **kwargs)['reasons'])
        self.assertEqual(self.applicability(self.b)['status'], 'reviews_available')

    def test_applicability_preserves_negative_and_competing_decisions(self):
        edition_sha = self.complete_document(credit=False)
        self.store.record(self.passage(edition_sha))
        denied = self.rights(per_use=True)
        denied['decision'].update(status='denied', basis=None,
                                  all_conditions_representable=False)
        self.store.record(denied)
        self.assertIn('rights_use:denied', self.applicability()['reasons'])
        self.assertEqual(self.applicability(use_sha256=USE_B)['status'], 'reviews_available')
        self.store.record(self.rights(per_use=True))
        self.assertIn('rights_use:competing_attestations', self.applicability()['reasons'])
        negative = self.passage(edition_sha, self.b, status='unresolved',
                                full_meaning_and_boundaries_confirmed=False)
        self.store.record(negative)
        self.assertIn('passage:unresolved', self.applicability(self.b)['reasons'])

    def test_applicability_requires_explicit_complete_passage_and_exact_receipt(self):
        edition_sha = self.complete_document(credit=False)
        for field in ('same_work_and_authorship_confirmed', 'full_meaning_and_boundaries_confirmed',
                      'passage_metadata_reviewed'):
            with self.assertRaises(ValueError):
                self.store.record(self.passage(edition_sha, **{field: False}))
        wrong = self.passage(edition_sha)
        wrong['scope']['receipt_sha256'] = self.b
        with self.assertRaises(ValueError):
            self.store.record(wrong)
        self.assertIn('passage:missing', self.applicability()['reasons'])
        passage = self.passage(edition_sha)
        passage['review']['valid_until'] = '2026-01-31'
        self.store.record(passage)
        self.assertIn('passage:expired', self.applicability()['reasons'])

    def test_passage_attestation_transfers_with_original_receipt_and_edition(self):
        edition_sha = self.complete_document(credit=False)
        self.store.record(self.passage(edition_sha))
        before = self.applicability()
        bundle = export_bundle(self.registry, include_attestations=True)
        dest = self.destination()
        result = import_bundle(dest, bundle, fingerprint(bundle))
        self.assertEqual(result['attestations_inserted'], 3)
        self.store = DocumentaryAttestations(dest)
        self.assertEqual(self.applicability(), before)
        self.assertEqual(self.applicability(self.b)['reasons'], ['passage:missing'])


    def test_record_batch_is_atomic_and_idempotent(self):
        edition = self.edition()
        rights = self.rights()
        passage = self.passage(fingerprint(edition))
        batch = {'schema': 'wikidebia-documentary-review-batch-1',
                 'attestations': [edition, rights, passage]}
        result = self.store.record_many(batch, fingerprint(batch))
        self.assertEqual(result['inserted'], 3)
        self.assertEqual(self.store.record_many(batch, fingerprint(batch))['already_present'], 3)
        for bad in (
                {'schema': batch['schema'], 'attestations': [edition, edition]},
                {'schema': batch['schema'], 'attestations': [self.passage(fingerprint(edition), self.b),
                                                           {**rights, 'auto_publish': True}]}):
            with self.assertRaises(ValueError):
                self.store.record_many(bad, fingerprint(bad))
        self.assertEqual(len(self.store.transfer_rows(limit=10)), 3)
        self.assertIn('passage:missing', self.applicability(self.b)['reasons'])
        with self.assertRaises(ValueError):
            self.store.record_many(batch, '0' * 64)

    def test_query_batch_includes_origin_evidence_without_text(self):
        edition_sha = self.complete_document()
        self.store.record(self.passage(edition_sha, self.a))
        self.store.record(self.passage(edition_sha, self.b))
        request = {'schema': 'wikidebia-documentary-query-1',
                   'target_origin': ORIGIN, 'target_policy_sha256': POLICY,
                   'items': [{'id': 'first', 'receipt_sha256': self.a,
                              'document': self.identity, 'use_sha256': USE_A},
                             {'id': 'second', 'receipt_sha256': self.b,
                              'document': self.identity, 'use_sha256': USE_B}]}
        result = self.store.query_many(request, fingerprint(request), as_of='2026-02-01')
        self.assertEqual(result['request_sha256'], fingerprint(request))
        self.assertEqual(set(result['origin_receipts']), {self.a, self.b})
        self.assertTrue(all(fingerprint(v) == k for k, v in result['origin_receipts'].items()))
        self.assertEqual(len(result['attestations']), 4)
        self.assertTrue(all(fingerprint(v) == k for k, v in result['attestations'].items()))
        first, second = [r['applicability']['scopes'] for r in result['rows']]
        self.assertEqual(first['edition'], second['edition'])
        self.assertEqual(first['rights_document'], second['rights_document'])
        self.assertNotEqual(first['passage'], second['passage'])
        for scopes in (first, second):
            for scope in scopes.values():
                self.assertNotIn('attestations', scope)
                self.assertTrue(set(scope['attestation_sha256s']) <= set(result['attestations']))
        self.assertEqual([r['applicability']['status'] for r in result['rows']],
                         ['reviews_available', 'reviews_available'])
        self.assertNotIn(QUOTE, repr(result))
        self.assertNotIn(ENGLISH, repr(result))
        self.assertFalse(result['auto_publish'])
        with self.assertRaises(ValueError):
            self.store.query_many(request, '0' * 64, as_of='2026-02-01')
        duplicate = {**request, 'items': [request['items'][0]] * 2}
        with self.assertRaises(ValueError):
            self.store.query_many(duplicate, fingerprint(duplicate), as_of='2026-02-01')
        self.assertEqual(self.store.query_many(request, fingerprint(request), as_of='2026-02-01'),
                         result)


if __name__ == '__main__':
    unittest.main()
