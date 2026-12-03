from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from citation_registry import CitationRegistry, fingerprint, source_identity
from grouped_review import REPLY
from navigation import templates
from prepared_resolution import CANDIDATES, REVIEWED, RETRY, INSUFFICIENT
from prepare_citations import Campaign
from test_citation_registry import RAW, QUOTE, ENGLISH, FR, EN, ref, candidate, document, review
from translation_handoff import (REQUEST, aggregate, apply_handoff_reply,
                                  prepare_handoff, prepare_wave, validate_request)
from work_library import WorkLibrary


def locked(raw=RAW, cid='A0001-C001', title='Fixture', revision=7):
    t = list(templates(raw, {'citation'}))[0]
    return {'id': cid, 'wiki_title': title, 'revision': revision,
            'source_template': str(t.name).strip(),
            'source_parameters': [{'name': str(p.name), 'value': str(p.value)}
                                  for p in t.params]}


def request(*rows):
    return {'schema': REQUEST, 'source_lock_sha256': 'a'*64, 'items': list(rows)}


class TranslationHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lib = WorkLibrary(Path(self.tmp.name)/'works.sqlite3')
        self.addCleanup(self.lib.db.close)
        self.registry = CitationRegistry(self.lib.db)
        self.doc = document()
        self.pages = {('Fixture', 7): RAW}
        self.audit = SimpleNamespace(document=lambda url, lang: self.doc, publication={})
        self.calls = []
        self.retrieval = SimpleNamespace(client=SimpleNamespace(events=[]), retrieve=self.retrieve)

    def raw(self, title, revision):
        return self.pages[(title, revision)]

    def retrieve(self, case):
        self.calls.append(case['id'])
        return {'id': case['id'], 'status': 'candidate_review_required',
                'review_packet': {'candidates': [candidate(self.doc)]}}

    def handoff(self, req, **kwargs):
        return prepare_handoff(req, self.registry, self.retrieval, self.raw, self.audit, **kwargs)

    def reply(self, handoff, decision='complete_equivalent'):
        entry = handoff['packets'][0]
        packet = entry['packet']
        decisions = []
        for q, source in packet['sources'].items():
            pid = source['candidates'][0]
            length = packet['payload']['passages'][pid]['length']
            decisions.append({'id': q, 'decision': decision,
                              'candidate': pid if decision == 'complete_equivalent' else None,
                              'ranges': [[0,length]] if decision == 'complete_equivalent' else []})
        return {'schema': REPLY, 'packet_sha256': entry['packet_sha256'],
                'reviewer': 'synthetic lifecycle test', 'decisions': decisions}

    def test_campaign_receipt_is_reused_by_translation_without_search(self):
        r = ref(RAW,7)
        identity = source_identity(RAW,r)
        case = {'id':'campaign-id','wiki_title':'Fixture','citation_ref':r,
                'source_key':identity['source_key'],'mia_url':identity['mia_url']}
        inv = {'cases':[case],'pages':[],'manifest_sha256':'b'*64}
        campaign = Campaign(self.lib,inv)
        self.assertEqual(campaign.search_one(case,self.retrieval,self.raw,self.audit),CANDIDATES)
        digest, packet = campaign.prepare(self.raw,self.audit)
        reply = self.reply({'packets':[{'packet_sha256':digest,'packet':packet}]})
        campaign.apply(reply,self.raw,self.audit)
        before = campaign.summary()
        self.calls.clear()
        item = locked()
        item['source_parameters'].reverse()
        result = self.handoff(request(item))
        self.assertEqual(self.calls,[])
        self.assertEqual(result['rows'][0]['state'],REVIEWED)
        self.assertEqual(result['rows'][0]['published_passage']['fragments'][0]['text'],ENGLISH)
        self.assertFalse(result['rows'][0]['published_passage']['auto_publish'])
        self.assertEqual(result['rows'][0]['published_passage']['rights'],'unreviewed')
        self.assertEqual(result['packets'],[])
        self.assertEqual(campaign.summary(),before)
        self.assertNotIn(ENGLISH,str(aggregate(result)))
        self.assertNotIn(QUOTE,str(aggregate(result)))

    def test_on_demand_miss_review_and_registry_reuse(self):
        req = request(locked())
        handoff = self.handoff(req)
        self.assertEqual(self.calls,['A0001-C001'])
        self.assertEqual(handoff['rows'][0]['state'],CANDIDATES)
        self.assertNotIn('published_passage',handoff['rows'][0])
        entry = handoff['packets'][0]
        self.assertEqual(entry['packet']['translation_request_sha256'],fingerprint(req))
        self.assertEqual(entry['packet']['source_lock_sha256'],req['source_lock_sha256'])
        self.assertEqual(handoff['rows'][0]['packet_sha256'],entry['packet_sha256'])
        reply = self.reply(handoff)
        with self.assertRaisesRegex(ValueError,'handoff_identity_mismatch'):
            apply_handoff_reply(handoff,'0'*64,reply,self.registry,self.raw,self.audit)
        for _ in range(2):
            self.assertEqual(apply_handoff_reply(handoff,fingerprint(handoff),reply,
                                                self.registry,self.raw,self.audit)['recorded'],1)
        self.assertEqual(self.lib.db.execute('SELECT count(*) FROM prepared_citations_v1').fetchone()[0],1)
        self.calls.clear()
        result = self.handoff(req,search_missing=False)
        self.assertEqual(result['rows'][0]['state'],REVIEWED)
        self.assertEqual(self.calls,[])

    def test_non_mia_never_loads_page_or_searches_even_without_revision(self):
        item = locked(RAW.replace(FR,'https://example.org/article'),revision=None)
        result = self.handoff(request(item))
        self.assertEqual(result['rows'][0]['state'],'ai_translation_required')
        self.assertEqual(self.calls,[])
        self.assertEqual(result['packets'],[])

    def test_unbound_changed_or_ambiguous_citations_not_retrieved(self):
        changed = locked(RAW.replace(QUOTE,'Changed quotation'))
        unpinned = locked(cid='A0002-C001',revision=None)
        result = self.handoff(request(changed,unpinned))
        self.assertEqual([r['reason'] for r in result['rows']],
                         ['locked_citation_not_found','pinned_source_required'])
        self.assertEqual(self.calls,[])
        self.pages[('Fixture',7)] = RAW+'\n'+RAW
        row = self.handoff(request(locked()))['rows'][0]
        self.assertEqual(row['reason'],'ambiguous_locked_citation')
        self.assertEqual(self.calls,[])

    def test_duplicate_raw_occurrence_not_silently_assigned_to_two_ids(self):
        req = request(locked(),locked(cid='A0002-C001'))
        result = self.handoff(req)
        self.assertEqual([r['reason'] for r in result['rows']],
                         ['duplicate_pinned_occurrence']*2)
        self.assertEqual(self.calls,[])

    def test_same_content_on_distinct_pages_keeps_occurrences_separate(self):
        self.pages[('Another',8)] = RAW
        result = self.handoff(request(locked(),locked(cid='A0002-C001',title='Another',revision=8)))
        self.assertEqual(self.calls,['A0001-C001','A0002-C001'])
        self.assertEqual(len(result['packets']),1)
        sources = result['packets'][0]['packet']['sources']
        self.assertEqual(len(sources),2)
        self.assertEqual(len({s['source_key'] for s in sources.values()}),1)
        self.assertEqual({s['occurrences'][0]['case_id'] for s in sources.values()},
                         {'A0001-C001','A0002-C001'})

    def test_changed_document_and_lookup_only_miss_never_supply_old_text(self):
        req = request(locked())
        miss = self.handoff(req,search_missing=False)['rows'][0]
        self.assertEqual(miss['state'],INSUFFICIENT)
        self.assertEqual(self.calls,[])
        r = ref(RAW,7)
        cand = candidate(self.doc)
        self.registry.record(RAW,r,self.doc,cand,review(RAW,r,self.doc,cand))
        self.doc = document(digest='c'*64)
        row = self.handoff(req,search_missing=False)['rows'][0]
        self.assertEqual(row['state'],RETRY)
        self.assertNotIn('published_passage',row)
        self.assertEqual(self.calls,[])

    def test_request_and_packet_integrity(self):
        bad = request(locked(),locked())
        with self.assertRaisesRegex(ValueError,'invalid_or_duplicate_translation_occurrence'):
            validate_request(bad)
        req = request(locked())
        result = self.handoff(req)
        reply = self.reply(result)
        result['source_lock_sha256'] = 'b'*64
        with self.assertRaisesRegex(ValueError,'packet_binding_mismatch'):
            apply_handoff_reply(result,fingerprint(result),reply,
                                self.registry,self.raw,self.audit)

    def test_wave_shares_real_auditor_and_pinned_loader_across_batches_and_phases(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from evidence_audit import Auditor
        from grouped_review import pinned_loader

        class Client:
            budget = 30
            def __init__(self):
                self.requests = 0
                self.events = []
            def get(self, url):
                self.requests += 1
                if url != EN:
                    raise AssertionError('Unexpected English source')
                return ('<html><body><p>' + ENGLISH + '</p></body></html>').encode(), url

        # Build receipts against exactly the same parsed HTML, but the
        # preparation must make its own fresh read.
        self.doc = Auditor(Client()).document(EN, 'en')
        raws = [RAW.replace(QUOTE, 'Synthetic French citation number ' + str(i))
                for i in range(5)]
        page = '\n'.join(raws)
        cand = candidate(self.doc)
        for i, span in ((0,[0,20]), (1,[21,43]), (3,[0,20]), (3,[21,43])):
            rf = ref(page,7,i)
            self.registry.record(page, rf, self.doc, cand,
                                 review(page,rf,self.doc,cand,'boundary_adjustment',[span]))
        stale = document(digest='d'*64, blocks=self.doc.blocks)
        rf = ref(page,7,4)
        self.registry.record(page,rf,stale,candidate(stale),review(page,rf,stale,candidate(stale)))
        items = [locked(raw,cid='A0001-C00'+str(i+1)) for i,raw in enumerate(raws)]
        audit = Auditor(Client())
        client = Client()
        loader = pinned_loader(audit.client)
        outputs = []
        def persist(handoff):
            outputs.append(handoff)
            return aggregate(handoff)
        def raw_parse(client, api, oldid):
            client.requests += 1
            self.assertEqual(oldid,7)
            return 'Fixture',7,page
        @contextmanager
        def retrieve():
            self.assertEqual(len(outputs), 5)  # all receipt lookups first
            def search(case):
                client.requests += 1
                return self.retrieve(case)
            yield SimpleNamespace(client=client,retrieve=search)
        with patch('grouped_review.raw_parse', side_effect=raw_parse) as french:
            wave = prepare_wave([request(item) for item in items],self.registry,loader,audit,
                                client,retrieve,persist,lookup_only=False)
        self.assertEqual(french.call_count,1)
        self.assertEqual(audit.client.requests,2)  # one French page + one English document
        self.assertEqual(client.requests,1)
        self.assertEqual(self.calls,[items[2]['id']])
        self.assertEqual([h['rows'][0]['state'] for h in outputs],
                         [REVIEWED,REVIEWED,INSUFFICIENT,INSUFFICIENT,RETRY,CANDIDATES])
        self.assertEqual(sum(r['fresh_audit_requests'] for r in wave['lookup']),2)
        self.assertEqual(sum(r['fresh_audit_requests'] for r in wave['search']),0)
        self.assertEqual(sum(r['retrieval_requests'] for r in wave['lookup']),0)
        self.assertEqual(len(wave['search']),1)
        self.assertNotIn(ENGLISH,str(wave))
        self.assertFalse(wave['auto_publish'])

    def test_wave_prepared_never_opens_retrieval_and_rejects_scope_mismatch(self):
        client = SimpleNamespace(requests=0,budget=30,events=[])
        self.audit.client = SimpleNamespace(requests=0,budget=30)
        def forbidden():
            self.fail('Prepared wave must not open retrieval')
        a = request(locked())
        wave = prepare_wave([a],self.registry,self.raw,self.audit,client,forbidden,
                            aggregate,lookup_only=True)
        self.assertEqual(wave['search'],[])
        self.assertEqual(wave['lookup'][0]['states'],{INSUFFICIENT:1})
        for bad in ([a,a],[a,{**a,'source_lock_sha256':'b'*64,'items':[locked(cid='A0001-C002')]}]):
            with self.assertRaisesRegex(ValueError,'scope_mismatch'):
                prepare_wave(bad,self.registry,self.raw,self.audit,client,forbidden,
                             aggregate,lookup_only=True)
        with self.assertRaisesRegex(ValueError,'duplicate_pinned_occurrence'):
            prepare_wave([a,request(locked(cid='A0001-C002'))],self.registry,self.raw,
                         self.audit,client,forbidden,aggregate,lookup_only=True)
        duplicate_batch = request(locked(),locked(cid='A0001-C002'))
        with self.assertRaisesRegex(ValueError,'duplicate_pinned_occurrence'):
            prepare_wave([duplicate_batch,request(locked(cid='A0001-C003'))],
                         self.registry,self.raw,self.audit,client,forbidden,aggregate,lookup_only=True)

    def test_wave_search_does_not_replace_a_newly_present_unvalidated_receipt(self):
        from contextlib import contextmanager
        client = SimpleNamespace(requests=0,budget=30,events=[])
        self.audit.client = SimpleNamespace(requests=0,budget=30)
        @contextmanager
        def retrieve():
            stale = document(digest='d'*64)
            rf = ref(RAW,7)
            cand = candidate(stale)
            self.registry.record(RAW,rf,stale,cand,review(RAW,rf,stale,cand))
            def forbidden(case):
                self.fail('Must not search over a newly recorded stale receipt')
            yield SimpleNamespace(client=client,retrieve=forbidden)
        outputs = []
        def persist(handoff):
            outputs.append(handoff)
            return aggregate(handoff)
        wave = prepare_wave([request(locked())],self.registry,self.raw,self.audit,
                            client,retrieve,persist,lookup_only=False)
        self.assertEqual(len(wave['search']),1)
        self.assertEqual(outputs[1]['rows'][0]['state'],RETRY)
        self.assertNotIn('published_passage',outputs[1]['rows'][0])
        self.assertEqual(client.requests,0)



class PreparedCorrespondenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.library = WorkLibrary(Path(self.tmp.name)/'works.sqlite3')
        self.addCleanup(self.library.db.close)
        self.registry = CitationRegistry(self.library.db)
        self.doc = document()
        self.ref = ref(RAW, 7)
        self.calls = []
        self.audit_calls = []
        self.retrieval = SimpleNamespace(client=SimpleNamespace(events=[]),
            retrieve=lambda case: self.calls.append(case['id']) or
                {'id': case['id'], 'status': 'candidate_review_required'})
        self.audit = SimpleNamespace(document=self.load_doc, publication={})

    def load_doc(self, url, lang):
        self.audit_calls.append((url, lang))
        return self.doc

    def entry(self, **changes):
        from citation_registry import target_identity
        target = target_identity(self.doc, candidate(self.doc))
        return {'case_id': 'frozen-fixture', 'source_key': source_identity(RAW, self.ref)['source_key'],
                'citation_ref': self.ref, 'wiki_title': 'Fixture', 'cohort': 'test',
                'route': 'reconstruct_continuous_span', 'disposition': 'located_pending',
                'target_url': self.doc.url, 'receipt_sha256': None, 'staging_report': None,
                'evidence': {'path': 'prior-report.json'},
                'documentary_history': [{'evidence': {'targets': [target]}}],
                'rights': 'unreviewed', 'auto_publish': False, **changes}

    def install(self, *entries):
        from prepared_correspondences import INDEX, PreparedCorrespondences
        index = {'schema': INDEX, 'inventory_sha256': 'a'*64, 'entries': list(entries)}
        store = PreparedCorrespondences(self.registry)
        return store.record_index(index, fingerprint(index))

    def handoff(self, item=None, **kwargs):
        return prepare_handoff(request(item or locked()), self.registry, self.retrieval,
                               lambda title, rev: RAW, self.audit, **kwargs)['rows'][0]

    def test_reuse_exact_known_span_without_search_or_receipt_fabrication(self):
        e = self.entry()
        self.assertEqual(self.install(e)['correspondences_inserted'], 1)
        self.assertEqual(self.install(e)['correspondences_inserted'], 0)
        for search_missing in (False, True):
            row = self.handoff(search_missing=search_missing)
            self.assertEqual(row['state'], RETRY)
            self.assertEqual(row['evidence']['reason'], 'prepared_correspondence_exact_fragments_pending')
            self.assertEqual(row['evidence']['reconstructed_fragments'][0]['text'], ENGLISH)
            self.assertNotIn('published_passage', row)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.library.db.execute('SELECT count(*) FROM prepared_citations_v1').fetchone()[0], 0)
        self.assertNotIn(ENGLISH, str(self.library.db.execute(
            'SELECT entry FROM prepared_correspondences_v1').fetchall()))

    def test_locator_only_hold_changed_revision_and_conflict_never_search(self):
        self.install(self.entry(documentary_history=[]))
        self.assertEqual(self.handoff()['evidence']['reason'], 'prepared_correspondence_pending')
        self.assertEqual(self.handoff(locked(revision=8))['evidence']['reason'],
                         'prepared_correspondence_occurrence_changed')
        self.install(self.entry(case_id='second-case'))
        self.assertEqual(self.handoff()['evidence']['reason'], 'prepared_correspondence_conflict')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.audit_calls, [])

    def test_changed_document_fails_closed_and_existing_receipt_takes_priority(self):
        self.install(self.entry())
        self.doc = document(digest='b'*64)
        row = self.handoff()
        self.assertEqual(row['evidence']['reason'], 'prepared_correspondence_documentary_retry')
        self.assertNotIn('reconstructed_fragments', row['evidence'])
        self.doc = document()
        c = candidate(self.doc)
        self.registry.record(RAW, self.ref, self.doc, c, review(RAW, self.ref, self.doc, c))
        row = self.handoff()
        self.assertEqual(row['state'], REVIEWED)
        self.assertEqual(row['published_passage']['fragments'][0]['text'], ENGLISH)
        self.assertEqual(self.calls, [])

    def test_existing_wave_never_opens_retrieval_for_known_correspondence(self):
        self.install(self.entry(documentary_history=[]))
        self.audit.client = SimpleNamespace(requests=0, budget=10)
        client = SimpleNamespace(requests=0, budget=10, events=[])
        seen = []
        def persist(handoff):
            seen.append(handoff)
            return {'states': aggregate(handoff)}
        wave = prepare_wave([request(locked())], self.registry, lambda title, rev: RAW,
                            self.audit, client, lambda: self.fail('unexpected retrieval'),
                            persist, lookup_only=False)
        self.assertEqual(wave['search'], [])
        self.assertEqual(seen[0]['rows'][0]['evidence']['reason'], 'prepared_correspondence_pending')

    def test_encrypted_payload_v4_contract_roundtrip_is_append_only(self):
        from copy import deepcopy
        from registry_transfer import export_bundle, import_bundle
        self.install(self.entry())
        c = candidate(self.doc)
        self.registry.record(RAW, self.ref, self.doc, c, review(RAW, self.ref, self.doc, c))
        bundle = export_bundle(self.registry, include_correspondences=True)
        self.assertEqual(bundle['schema'], 'wikidebia-prepared-receipt-transfer-4')
        self.assertEqual(len(bundle['prepared_correspondences']), 1)
        self.assertEqual(len(bundle['entries']), 1)
        with WorkLibrary(Path(self.tmp.name)/'other.sqlite3') as other:
            dst = CitationRegistry(other.db)
            with self.assertRaises(ValueError):
                import_bundle(dst, bundle, fingerprint(bundle))
            first = import_bundle(dst, bundle, fingerprint(bundle), allow_retained_passages=True)
            self.assertEqual(first['correspondences_inserted'], 1)
            self.assertEqual(first['inserted'], 1)
            repeat = import_bundle(dst, bundle, fingerprint(bundle), allow_retained_passages=True)
            self.assertEqual(repeat['correspondences_inserted'], 0)
            self.assertEqual(repeat['inserted'], 0)
            altered = deepcopy(bundle)
            altered['prepared_correspondences'][0]['entry']['auto_publish'] = True
            with self.assertRaises(ValueError):
                import_bundle(dst, altered, fingerprint(altered), allow_retained_passages=True)
            self.assertEqual(dst.db.execute('SELECT count(*) FROM prepared_correspondences_v1').fetchone()[0], 1)
