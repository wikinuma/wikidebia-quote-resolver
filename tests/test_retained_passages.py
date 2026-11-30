"""Synthetic, private retention cases; no real quote rights or network calls."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch

from alignment_store import document_identity
from citation_registry import CitationRegistry, fingerprint
from documentary_attestations import DocumentaryAttestations, SCHEMA
from prepared_resolution import REVIEWED, RETRY
from registry_transfer import BUNDLE_WITH_RETAINED_PASSAGES, export_bundle, import_bundle
from retained_passages import BATCH, RetainedPassages, TABLE
from test_citation_registry import RAW, QUOTE, ENGLISH, candidate, document, ref, review
from test_translation_handoff import locked, request
from translation_handoff import prepare_handoff
from work_library import WorkLibrary


class RetainedPassagesTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lib = WorkLibrary(Path(self.tmp.name) / 'works.sqlite3')
        self.addCleanup(self.lib.db.close)
        self.registry = CitationRegistry(self.lib.db)
        self.doc = document()
        self.ref = ref(RAW)
        self.receipt = self.registry.record(
            RAW, self.ref, self.doc, candidate(self.doc),
            review(RAW, self.ref, self.doc, candidate(self.doc)))['entry_sha256']
        self.restored = self.registry.reconstruct(RAW, self.ref, self.doc)
        self.store = RetainedPassages(self.registry)
        self.reviews = self.store.reviews

    def permission(self, receipt=None, *, allowed=True, transfer=False, expires=None):
        receipt = receipt or self.receipt
        return {
            'schema': SCHEMA, 'document': document_identity(self.doc),
            'scope': {'kind': 'retention', 'receipt_sha256': receipt},
            'origin_receipt_sha256': receipt, 'auto_publish': False,
            'review': {'reviewer': 'Synthetic retention reviewer', 'reviewed_on': '2020-01-01',
                       'valid_until': expires, 'evidence_urls': [self.doc.url],
                       'note': 'Synthetic fixture, not a real rights determination.'},
            'decision': {'status': 'retention_reviewed' if allowed else 'denied',
                         'basis': 'public_domain' if allowed else None,
                         'conditions': 'Synthetic storage and transfer conditions reviewed.',
                         'local_storage_allowed': allowed,
                         'encrypted_transfer_allowed': transfer,
                         'conditions_satisfied': allowed},
        }

    def batch(self, permission=None, *, fragments=None, receipt=None):
        receipt = receipt or self.receipt
        permission = permission or fingerprint(self.permission(receipt))
        return {'schema': BATCH, 'passages': [{
            'receipt_sha256': receipt, 'retention_sha256': permission,
            'fragments': deepcopy(self.restored['fragments'] if fragments is None else fragments),
        }]}

    def save(self, value):
        return self.store.record_many(value, fingerprint(value), as_of='2026-11-30')

    def count(self):
        return self.lib.db.execute('SELECT count(*) FROM ' + TABLE).fetchone()[0]

    def test_publication_permission_does_not_authorize_cache(self):
        rights = self.permission()
        rights['scope'] = {'kind': 'rights_document',
                           'target_origin': 'https://en.wikidebates.org',
                           'target_policy_sha256': 'a'*64}
        rights['decision'] = {'status': 'reuse_reviewed', 'basis': 'public_domain',
                              'conditions': 'Synthetic publication conditions.',
                              'all_passages_covered': True, 'all_conditions_representable': True}
        self.reviews.record(rights)
        with self.assertRaisesRegex(ValueError, 'permission_required'):
            self.save(self.batch())
        self.assertEqual(self.count(), 0)
        self.assertIsNone(self.store.load(self.receipt))

    def test_local_retention_idempotent_and_separate_from_transfer(self):
        sha = self.reviews.record(self.permission())
        value = self.batch(sha)
        self.assertEqual(self.save(value)['inserted'], 1)
        self.assertEqual(self.save(value)['already_present'], 1)
        self.assertEqual(self.store.load(self.receipt), self.restored['fragments'])
        self.assertIsNone(self.store.load(self.receipt, transfer=True))
        self.assertEqual(self.count(), 1)
        self.assertNotIn(ENGLISH, repr(export_bundle(self.registry)))
        v2 = export_bundle(self.registry, include_attestations=True)
        self.assertNotIn(ENGLISH, repr(v2))
        self.assertNotIn(ENGLISH, repr(self.lib.export()))
        other = WorkLibrary(Path(self.tmp.name) / 'other.sqlite3')
        self.addCleanup(other.db.close)
        dest = CitationRegistry(other.db)
        import_bundle(dest, v2, fingerprint(v2))
        self.assertIsNone(RetainedPassages(dest).load(self.receipt))
        self.assertEqual(RetainedPassages(dest).permission(self.receipt, as_of='2026-11-30'), sha)

    def test_transfer_permission_explicit_but_v2_remains_text_free(self):
        sha = self.reviews.record(self.permission(transfer=True))
        self.save(self.batch(sha))
        self.assertEqual(self.store.load(self.receipt, transfer=True), self.restored['fragments'])
        self.assertNotIn(ENGLISH, repr(export_bundle(self.registry, include_attestations=True)))

    def test_time_limited_and_future_permissions_not_cached(self):
        sha = self.reviews.record(self.permission(expires='2099-01-01'))
        with self.assertRaisesRegex(ValueError, 'permission_required'):
            self.save(self.batch(sha))
        self.assertEqual(self.count(), 0)
        raw = RAW.replace(QUOTE, 'Autre citation de test.')
        rf = ref(raw)
        key = self.registry.record(raw, rf, self.doc, candidate(self.doc),
                                   review(raw, rf, self.doc, candidate(self.doc)))['entry_sha256']
        future = self.permission(key)
        future['review']['reviewed_on'] = '2099-01-01'
        sha = self.reviews.record(future)
        with self.assertRaisesRegex(ValueError, 'permission_required'):
            self.save(self.batch(sha, receipt=key))
        self.assertEqual(self.count(), 0)

    def test_wrong_fragments_and_partial_batch_are_atomic(self):
        sha = self.reviews.record(self.permission())
        good = self.batch(sha)
        for field, value in [('text', 'Altered quotation.'), ('char_start', 1),
                             ('text_sha256', '0'*64)]:
            bad = deepcopy(good)
            bad['passages'][0]['fragments'][0][field] = value
            with self.assertRaisesRegex(ValueError, 'retained_fragment_identity_mismatch'):
                self.save(bad)
            self.assertEqual(self.count(), 0)
        raw = RAW.replace(QUOTE, 'Autre citation de test.')
        rf = ref(raw)
        key = self.registry.record(raw, rf, self.doc, candidate(self.doc),
                                   review(raw, rf, self.doc, candidate(self.doc)))['entry_sha256']
        batch = deepcopy(good)
        batch['passages'].extend(self.batch(receipt=key)['passages'])
        with self.assertRaisesRegex(ValueError, 'permission_required'):
            self.save(batch)
        self.assertEqual(self.count(), 0)

    def test_new_competing_retention_review_invalidates_cached_text(self):
        sha = self.reviews.record(self.permission())
        self.save(self.batch(sha))
        negative = self.permission(allowed=False)
        negative['review']['note'] = 'Synthetic contrary review.'
        self.reviews.record(negative)
        self.assertEqual(self.count(), 0)
        self.assertIsNone(self.store.permission(self.receipt, as_of='2026-11-30'))
        self.assertIsNone(self.store.load(self.receipt))
        with self.assertRaisesRegex(ValueError, 'permission_required'):
            self.save(self.batch(sha))

    def test_handoff_uses_cache_only_after_current_source_and_target_check(self):
        sha = self.reviews.record(self.permission())
        self.save(self.batch(sha))
        req = request(locked())
        calls = []
        def get_doc(url, lang):
            calls.append((url, lang))
            return self.doc
        audit = SimpleNamespace(document=get_doc, publication={})
        retrieval = SimpleNamespace(client=SimpleNamespace(events=[]))
        with patch('citation_registry.selected_fragments', side_effect=AssertionError('Unexpected fragment reconstruction')):
            outcome = prepare_handoff(req, self.registry, retrieval, lambda *_: RAW, audit,
                                      search_missing=False, retained=self.store)
        self.assertEqual(outcome['rows'][0]['state'], REVIEWED)
        self.assertEqual(outcome['rows'][0]['published_passage']['fragments'], self.restored['fragments'])
        self.assertEqual(calls, [(self.doc.url, 'en')])
        self.assertFalse(outcome['rows'][0]['published_passage']['auto_publish'])
        audit.document = lambda *_: document(digest='d'*64)
        outcome = prepare_handoff(req, self.registry, retrieval, lambda *_: RAW, audit,
                                  search_missing=False, retained=self.store)
        self.assertEqual(outcome['rows'][0]['state'], RETRY)
        self.assertNotIn('published_passage', outcome['rows'][0])

    def test_corrupt_cache_falls_back_only_to_verified_document(self):
        sha = self.reviews.record(self.permission())
        self.save(self.batch(sha))
        with self.lib.db:
            self.lib.db.execute('UPDATE ' + TABLE + ' SET fragments=?', ('[]',))
        with self.assertRaisesRegex(ValueError, 'integrity_mismatch'):
            self.store.load(self.receipt)
        result = self.registry.reconstruct(RAW, self.ref, self.doc, retained=self.store)
        self.assertEqual(result, self.restored)
        changed = self.registry.reconstruct(RAW, self.ref, document(digest='d'*64), retained=self.store)
        self.assertEqual(changed['status'], 'target_evidence_changed')
        self.assertNotIn('fragments', changed)

    def test_explicit_omissions_retained_without_new_or_missing_text(self):
        raw = RAW.replace(QUOTE, 'Un passage [...] avec plusieurs mots.')
        rf = ref(raw)
        cand = candidate(self.doc)
        key = self.registry.record(raw, rf, self.doc, cand,
                review(raw, rf, self.doc, cand, 'omission_adjustment',
                       [[0,20], [43,len(ENGLISH)]]))['entry_sha256']
        restored = self.registry.reconstruct(raw, rf, self.doc)
        sha = self.reviews.record(self.permission(key))
        self.save(self.batch(sha, fragments=restored['fragments'], receipt=key))
        self.assertEqual([r['text'] for r in self.store.load(key)], [ENGLISH[:20], ENGLISH[43:]])
        with patch('citation_registry.selected_fragments', side_effect=AssertionError('Unexpected reconstruction')):
            self.assertEqual(self.registry.reconstruct(raw, rf, self.doc, retained=self.store), restored)


    def destination(self):
        other = WorkLibrary(Path(self.tmp.name) / 'destination.sqlite3')
        self.addCleanup(other.db.close)
        return CitationRegistry(other.db)

    def test_v3_exports_only_explicitly_transferable_fragments_and_imports_once(self):
        sha = self.reviews.record(self.permission(transfer=True))
        self.save(self.batch(sha))
        raw = RAW.replace(QUOTE, 'Autre citation de test.')
        rf = ref(raw)
        key = self.registry.record(raw, rf, self.doc, candidate(self.doc),
                                   review(raw, rf, self.doc, candidate(self.doc)))['entry_sha256']
        local = self.reviews.record(self.permission(key))
        self.save(self.batch(local, receipt=key))
        bundle = export_bundle(self.registry, include_retained_passages=True)
        self.assertEqual(bundle['schema'], BUNDLE_WITH_RETAINED_PASSAGES)
        self.assertEqual(bundle['retained_passages'], self.batch(sha)['passages'])
        self.assertEqual(len(bundle['entries']), 2)
        self.assertEqual(len(bundle['documentary_attestations']), 2)
        dest = self.destination()
        with self.assertRaisesRegex(ValueError, 'explicit_opt_in'):
            import_bundle(dest, bundle, fingerprint(bundle))
        result = import_bundle(dest, bundle, fingerprint(bundle), allow_retained_passages=True)
        self.assertEqual(result['retained_inserted'], 1)
        self.assertEqual(result['retained_skipped'], 0)
        again = import_bundle(dest, bundle, fingerprint(bundle), allow_retained_passages=True)
        self.assertEqual(again['retained_already_present'], 1)
        self.assertEqual(again['retained_inserted'], 0)
        self.assertEqual(RetainedPassages(dest).load(self.receipt), self.restored['fragments'])
        self.assertIsNone(RetainedPassages(dest).load(key))
        self.assertFalse(result['auto_publish'])
        self.assertNotIn(ENGLISH, repr(result))

    def test_v3_rejects_text_without_transfer_permission_and_altered_fragments(self):
        sha = self.reviews.record(self.permission(transfer=True))
        self.save(self.batch(sha))
        bundle = export_bundle(self.registry, include_retained_passages=True)
        for fault in ('text', 'missing_permission', 'local_only', 'duplicate'):
            invalid = deepcopy(bundle)
            if fault == 'text':
                invalid['retained_passages'][0]['fragments'][0]['text'] += '!'
            elif fault == 'missing_permission':
                invalid['documentary_attestations'] = []
            elif fault == 'local_only':
                row = invalid['documentary_attestations'][0]
                row['entry']['decision']['encrypted_transfer_allowed'] = False
                row['attestation_sha256'] = fingerprint(row['entry'])
                invalid['retained_passages'][0]['retention_sha256'] = row['attestation_sha256']
            else:
                invalid['retained_passages'] *= 2
            dest = self.destination()
            with self.assertRaises(ValueError):
                import_bundle(dest, invalid, fingerprint(invalid), allow_retained_passages=True)
            self.assertEqual(dest.db.execute('SELECT count(*) FROM prepared_citations_v1').fetchone()[0], 0)

    def test_v3_local_denial_prevents_import_without_losing_metadata(self):
        sha = self.reviews.record(self.permission(transfer=True))
        self.save(self.batch(sha))
        bundle = export_bundle(self.registry, include_retained_passages=True)
        dest = self.destination()
        import_bundle(dest, export_bundle(self.registry), fingerprint(export_bundle(self.registry)))
        store = RetainedPassages(dest)
        store.reviews.record(self.permission(allowed=False))
        result = import_bundle(dest, bundle, fingerprint(bundle), allow_retained_passages=True)
        self.assertEqual(result['attestations_inserted'], 1)
        self.assertEqual(result['retained_skipped'], 1)
        self.assertIsNone(store.load(self.receipt))

    def test_v3_new_denial_removes_previously_imported_fragment(self):
        sha = self.reviews.record(self.permission(transfer=True))
        self.save(self.batch(sha))
        first = export_bundle(self.registry, include_retained_passages=True)
        dest = self.destination()
        import_bundle(dest, first, fingerprint(first), allow_retained_passages=True)
        store = RetainedPassages(dest)
        self.assertIsNotNone(store.load(self.receipt))
        self.reviews.record(self.permission(allowed=False))
        revised = export_bundle(self.registry, include_retained_passages=True)
        self.assertEqual(revised['retained_passages'], [])
        self.assertEqual(len(revised['documentary_attestations']), 2)
        import_bundle(dest, revised, fingerprint(revised), allow_retained_passages=True)
        self.assertIsNone(store.load(self.receipt))
        self.assertEqual(dest.db.execute('SELECT count(*) FROM ' + TABLE).fetchone()[0], 0)
        # A replay of an old snapshot cannot erase the contrary decision.
        result = import_bundle(dest, first, fingerprint(first), allow_retained_passages=True)
        self.assertEqual(result['retained_skipped'], 1)
        self.assertIsNone(store.load(self.receipt))


if __name__ == '__main__':
    main()
