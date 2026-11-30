import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from citation_registry import CitationRegistry, fingerprint, source_identity
from grouped_review import REPLY
from prepared_resolution import CANDIDATES, REVIEWED, RETRY, INSUFFICIENT
from prepare_citations import Campaign
from registry_transfer import (build_selection, export_bundle, import_bundle, inventory,
                               read_private_json, selection_keys)
from test_citation_registry import RAW, QUOTE, ENGLISH, FR, EN, ref, candidate, document, review
from test_translation_handoff import locked, request
from translation_handoff import prepare_handoff
from work_library import WorkLibrary


class RegistryTransferTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.a = WorkLibrary(root / 'a.sqlite3')
        self.b = WorkLibrary(root / 'b.sqlite3')
        self.addCleanup(self.a.db.close)
        self.addCleanup(self.b.db.close)
        self.source = CitationRegistry(self.a.db)
        self.dest = CitationRegistry(self.b.db)
        self.doc = document()
        self.rf = ref(RAW, 7)

    def record(self, registry, raw=RAW, doc=None, reviewer='synthetic'):
        doc = doc or self.doc
        rf = ref(raw, 7)
        c = candidate(doc)
        return registry.record(raw, rf, doc, c, {**review(raw, rf, doc, c),
                                                'reviewer': reviewer})

    def transfer(self, bundle):
        return import_bundle(self.dest, bundle, fingerprint(bundle))

    def test_campaign_to_separate_translation_environment(self):
        identity = source_identity(RAW, self.rf)
        case = {'id': 'campaign', 'wiki_title': 'Fixture', 'citation_ref': self.rf,
                'source_key': identity['source_key'], 'mia_url': identity['mia_url']}
        campaign = Campaign(self.a, {'cases': [case], 'pages': [],
                                    'manifest_sha256': 'b'*64})
        calls = []
        def retrieve(case):
            calls.append(case['id'])
            return {'id': case['id'], 'status': 'candidate_review_required',
                    'review_packet': {'candidates': [candidate(self.doc)]}}
        retr = SimpleNamespace(client=SimpleNamespace(events=[]), retrieve=retrieve)
        raw = lambda title, revision: RAW
        audit = SimpleNamespace(document=lambda url, lang: self.doc, publication={})
        self.assertEqual(campaign.search_one(case, retr, raw, audit), CANDIDATES)
        digest, packet = campaign.prepare(raw, audit)
        decisions = []
        for q, src in packet['sources'].items():
            pid = src['candidates'][0]
            length = packet['payload']['passages'][pid]['length']
            decisions.append({'id': q, 'decision': 'complete_equivalent',
                              'candidate': pid, 'ranges': [[0, length]]})
        campaign.apply({'schema': REPLY, 'packet_sha256': digest, 'reviewer': 'synthetic',
                        'decisions': decisions}, raw, audit)
        bundle = export_bundle(self.source)
        self.assertEqual(len(bundle['entries']), 1)
        self.assertNotIn(QUOTE, str(bundle))
        self.assertNotIn(ENGLISH, str(bundle))
        self.assertEqual(self.transfer(bundle)['inserted'], 1)
        self.assertEqual(self.transfer(bundle)['already_present'], 1)
        calls.clear()
        result = prepare_handoff(request(locked()), self.dest, retr, raw, audit,
                                 search_missing=False)
        row = result['rows'][0]
        self.assertEqual(row['state'], REVIEWED)
        self.assertEqual(row['published_passage']['fragments'][0]['text'], ENGLISH)
        self.assertEqual(calls, [])
        self.assertEqual(result['packets'], [])
        self.assertFalse(row['published_passage']['auto_publish'])
        self.assertEqual(row['published_passage']['rights'], 'unreviewed')
        self.doc = document(digest='c'*64)
        stale = prepare_handoff(request(locked()), self.dest, retr, raw, audit,
                                search_missing=False)['rows'][0]
        self.assertEqual(stale['state'], RETRY)
        self.assertNotIn('published_passage', stale)

    def test_scoped_incremental_export(self):
        first = self.record(self.source)
        other_raw = RAW.replace(QUOTE, 'Une citation différente avec assez de mots.')
        other = self.record(self.source, raw=other_raw)
        scoped = export_bundle(self.source, source_keys=[first['source_key']])
        self.assertEqual([r['entry_sha256'] for r in scoped['entries']], [first['entry_sha256']])
        self.assertEqual(export_bundle(self.source, source_keys=[])['entries'], [])
        self.transfer(scoped)
        incremental = export_bundle(self.source, known=inventory(self.dest))
        self.assertEqual([r['entry_sha256'] for r in incremental['entries']], [other['entry_sha256']])
        self.transfer(incremental)
        self.assertEqual(inventory(self.source), inventory(self.dest))
        self.assertEqual(export_bundle(self.source, known=inventory(self.dest))['entries'], [])
        self.assertEqual(self.dest.lookup(other_raw, ref(other_raw, 7))['status'], 'reviewed_receipt_found')

    def test_conflicts_are_preserved_not_overwritten(self):
        self.record(self.dest)
        self.record(self.source, doc=document(digest='c'*64))
        result = self.transfer(export_bundle(self.source))
        self.assertEqual(result['conflicting_sources'], 1)
        self.assertEqual(self.dest.lookup(RAW, self.rf)['status'], 'ambiguous_reviewed_passages')
        self.assertEqual(len(inventory(self.dest)['entry_sha256s']), 2)

    def test_identical_passage_different_reviewer_not_conflict(self):
        self.record(self.dest)
        self.record(self.source, reviewer='another synthetic reviewer')
        result = self.transfer(export_bundle(self.source))
        self.assertEqual(result['conflicting_sources'], 0)
        self.assertEqual(self.dest.lookup(RAW, self.rf)['receipt_count'], 2)

    def test_digest_and_schema_and_forged_identity_rejected(self):
        self.record(self.source)
        original = export_bundle(self.source)
        with self.assertRaises(ValueError):
            import_bundle(self.dest, original, '0'*64)
        changes = [
            lambda e: e.update(rights='authorized'),
            lambda e: e.update(auto_publish=True),
            lambda e: e.update(schema='unknown'),
            lambda e: e['source'].update(source_key='0'*64),
            lambda e: e['source'].update(provider='other'),
            lambda e: e['target'].update(candidate_key='0'*64),
            lambda e: e['target']['document'].update(url='https://example.org/a'),
            lambda e: e['fragments'][0].update(char_end=999999),
            lambda e: e['fragments'][0].update(text_sha256='0'*64),
            lambda e: e['fragments'][0].update(text='not allowed'),
        ]
        for change in changes:
            with self.subTest(change=change):
                b = deepcopy(original)
                row = b['entries'][0]
                change(row['entry'])
                row['entry_sha256'] = fingerprint(row['entry'])
                with self.assertRaises(ValueError):
                    self.transfer(b)
                self.assertEqual(inventory(self.dest)['entry_sha256s'], [])

    def test_transaction_rolls_back_on_existing_corruption(self):
        self.record(self.source)
        self.record(self.source, raw=RAW.replace(QUOTE, 'Autre citation de test.'))
        b = export_bundle(self.source)
        last = b['entries'][-1]
        with self.b.db:
            self.b.db.execute('INSERT INTO prepared_citations_v1 VALUES (?,?,?)',
                              (last['entry_sha256'], last['entry']['source']['source_key'], '{}'))
        with self.assertRaises(ValueError):
            self.transfer(b)
        self.assertEqual(self.b.db.execute('SELECT count(*) FROM prepared_citations_v1').fetchone()[0], 1)

    def test_duplicate_or_unordered_entries_rejected(self):
        self.record(self.source)
        b = export_bundle(self.source)
        b['entries'].append(deepcopy(b['entries'][0]))
        with self.assertRaises(ValueError):
            self.transfer(b)
        self.assertEqual(inventory(self.dest)['entry_sha256s'], [])

    def test_json_rejects_duplicate_keys_and_noncanonical_bytes(self):
        path = Path(self.tmp.name) / 'transfer.json'
        for raw in ('{"a":1,"a":2}\n', '{ "a": 1 }\n'):
            path.write_text(raw, encoding='utf-8')
            with self.assertRaises(ValueError):
                read_private_json(path)

    def test_source_changes_still_miss(self):
        self.record(self.source)
        self.transfer(export_bundle(self.source))
        changed = RAW.replace('1900', '1901')
        self.assertEqual(self.dest.lookup(changed, ref(changed, 7))['status'], 'miss')

    def test_request_selection_private_and_incremental_across_lots(self):
        first = self.record(self.source)
        second = self.record(self.source, reviewer='another reviewer')
        changed = RAW.replace('1900', '1901')
        self.record(self.source, raw=changed)
        other = RAW.replace(QUOTE, 'Autre citation de test.')
        self.record(self.source, raw=other)
        a = request(locked(), locked(RAW.replace(FR, 'https://example.org/a'),
                                     cid='A0002-C001'))
        b = request(locked(cid='A0003-C001', title='Another page', revision=8),
                    locked(other, cid='A0004-C001', revision=None))
        selection = build_selection([a, b])
        self.assertEqual(selection, build_selection([b, a]))
        self.assertEqual(len(selection['selectors']), 1)
        for secret in (QUOTE, FR, 'Another page', 'A0001-C001'):
            self.assertNotIn(secret, str(selection))
        scope = {'selection': selection, 'selection_sha': fingerprint(selection)}
        self.assertEqual(set(inventory(self.source, **scope)['entry_sha256s']),
                         {first['entry_sha256'], second['entry_sha256']})
        self.record(self.dest)
        delta = export_bundle(self.source, known=inventory(self.dest, **scope), **scope)
        self.assertEqual([r['entry_sha256'] for r in delta['entries']], [second['entry_sha256']])
        self.transfer(delta)
        self.assertEqual(self.dest.lookup(RAW, self.rf)['receipt_count'], 2)

    def test_literal_selection_retains_conflicting_editions(self):
        self.record(self.source)
        self.record(self.source, doc=document(digest='c'*64))
        value = build_selection([request(locked())])
        bundle = export_bundle(self.source, selection=value, selection_sha=fingerprint(value))
        self.assertEqual(len(bundle['entries']), 2)
        self.assertEqual(self.transfer(bundle)['conflicting_sources'], 1)

    def test_selection_does_not_depend_on_parameter_order(self):
        self.record(self.source)
        item = locked()
        item['source_parameters'].reverse()
        value = build_selection([request(item)])
        self.assertEqual(len(export_bundle(self.source, selection=value,
                                          selection_sha=fingerprint(value))['entries']), 1)
        # Source parameters are stripped as in source_identity, not rewritten.
        for p in item['source_parameters']:
            p['value'] += ' '
        reordered = build_selection([request(item)])
        self.assertEqual(reordered['selectors'], value['selectors'])

    def test_empty_selection_is_not_unscoped_export(self):
        self.record(self.source)
        for req in (request(), request(locked(revision=None)),
                    request(locked(RAW.replace(FR, 'https://example.org/a')))):
            value = build_selection([req])
            self.assertEqual(value['selectors'], [])
            self.assertEqual(export_bundle(self.source, selection=value,
                                           selection_sha=fingerprint(value))['entries'], [])

    def test_selection_rejects_mixed_locks_duplicate_occurrences_and_tampering(self):
        a = request(locked())
        b = request(locked(cid='A0002-C001'))
        for requests in ([], [a, a], [a, request(locked(revision=8))],
                         [a, {**b, 'source_lock_sha256': 'f'*64}]):
            with self.assertRaises(ValueError):
                build_selection(requests)
        value = build_selection([a])
        self.record(self.source)
        digest = fingerprint(value)
        for kwargs in ({'selection': value}, {'selection_sha': digest},
                       {'selection': {**value, 'selectors': []}, 'selection_sha': digest},
                       {'selection': value, 'selection_sha': digest, 'source_keys': []}):
            with self.assertRaises(ValueError):
                export_bundle(self.source, **kwargs)
        malformed = {**value, 'selectors': value['selectors']*2}
        with self.assertRaises(ValueError):
            selection_keys(malformed, fingerprint(malformed))



class ExternalDocumentTests(unittest.TestCase):
    """Synthetic HTML through the real auditor, registry and transfer APIs."""

    def ws(self, revision=11985554, scan='Lenin_-_The_State_and_Revolution.pdf', marker='\u200b'):
        return (f'<html><head><meta property="mw:revisionId" content="{revision}"></head>'
                '<body><div class="mw-parser-output"><div class="prp-pages-output">'
                f'<p>Example <span class="ws-pagenum" data-page-name="{scan}/42">{marker}</span>'
                'sentence.</p></div></div></body></html>').encode()

    def html(self, author='Karl Kautsky', text='Example <em>sentence</em>.'):
        return (f'<html><head><meta charset="utf-8"><title>The Capitalist Class</title></head>'
                f'<body><h1>The Capitalist Class</h1><p>{author}</p><div class="entry-content">'
                f'<p>{text}</p></div></body></html>').encode()

    def test_external_exact_urls_only(self):
        from external_documents import WIKISOURCE, EDITORIAL
        from evidence_audit import document_provider
        from resolver import valid_url
        self.assertEqual(len(WIKISOURCE)+len(EDITORIAL),9)
        for url in [*WIKISOURCE,*EDITORIAL]:
            self.assertTrue(valid_url(url))
            self.assertIn(document_provider(url,'en'),('wikisource-proofread','editorial-html'))
            with self.assertRaises(ValueError):
                document_provider(url,'fr')
            for bad in (url+'?q=x',url+'#x',url+'extra',url.replace('https://','http://'),
                        url.replace('https://','https://user@')):
                self.assertFalse(valid_url(bad))
                with self.assertRaises(ValueError):
                    document_provider(bad,'en')
        self.assertFalse(valid_url('https://en.wikisource.org/wiki/Anything'))
        self.assertFalse(valid_url('https://marxist.com/classics-in-defence-of-marxism/all-pages.htm'))
        self.assertEqual(document_provider(EN,'en'),'mia')

    def test_proofread_extraction(self):
        from external_documents import WIKISOURCE, WS_BASE, extract_document
        for url,revision in WIKISOURCE.items():
            blocks,actual,meta=extract_document(self.ws(revision),url)
            self.assertEqual(blocks,['Example sentence.'])
            self.assertEqual(actual,revision)
            self.assertEqual(meta['scan_pages_observed'],[42])
            self.assertFalse(meta['transcluded_page_revisions_pinned'])
        for body in (self.ws(1),self.ws(scan='Other.pdf'),self.ws(marker='words'),
                     self.ws().replace(b'/42"',b'/121"'),
                     self.ws().replace(b'prp-pages-output',b'other'),
                     self.ws().replace(b'sentence.',b'sentence.\xe2\x80\x8b')):
            with self.assertRaises(ValueError):
                extract_document(body,WS_BASE+'3')

    def test_editorial_extraction_and_encoding(self):
        from external_documents import SPGB_CAPITAL, WL_MAG, extract_document, validate_http
        blocks,rev,meta=extract_document(self.html(text='Example <em>sentence</em>!'),SPGB_CAPITAL)
        self.assertEqual(blocks,['Example sentence!'])
        self.assertIsNone(rev)
        self.assertTrue(meta['documentary_provenance_review_required'])
        for body in (self.html(author='Wrong author'),
                     self.html().replace(b'</body>',b'<div class="entry-content">duplicate</div></body>')):
            with self.assertRaises(ValueError):
                extract_document(body,SPGB_CAPITAL)
        body='<html><body><h1>Kautsky</h1><p>Caf\u00e9.</p></body></html>'.encode('cp1252')
        blocks,_,meta=extract_document(body,WL_MAG)
        self.assertIn('Caf\u00e9.',blocks[0])
        self.assertEqual(meta['encoding_basis'],'legacy_fallback_unconfirmed')
        validate_http(body,WL_MAG,'text/html; charset=windows-1252')
        for content_type in ('text/html; charset=utf-8','application/pdf'):
            with self.assertRaises(ValueError):
                validate_http(body,WL_MAG,content_type)

    def test_client_external_redirect_and_cache(self):
        from unittest.mock import patch, MagicMock
        from external_documents import SPGB_CAPITAL
        from resolver import Client, sha
        from pilot_full import PilotClient
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            client=Client(root,budget=3,delay=0)
            response=MagicMock()
            response.__enter__.return_value=response
            response.status_code=302
            response.headers={'Location':EN}
            session=MagicMock()
            session.__enter__.return_value=session
            session.get.return_value=response
            with patch('resolver.requests.Session',return_value=session):
                with self.assertRaisesRegex(ValueError,'external_redirect_not_allowed'):
                    client.get(SPGB_CAPITAL)
                with self.assertRaisesRegex(ValueError,'external_query_not_allowed'):
                    client.get(SPGB_CAPITAL,{'q':'x'})
                self.assertEqual(session.get.call_count,1)
                response.status_code=200
                response.url=SPGB_CAPITAL
                response.headers={'Content-Type':'text/html; charset=utf-8'}
                body=self.html()
                response.iter_content.return_value=iter([body])
                self.assertEqual(client.get(SPGB_CAPITAL),(body,SPGB_CAPITAL))
                self.assertEqual(client.get(SPGB_CAPITAL),(body,SPGB_CAPITAL))
                self.assertEqual(session.get.call_count,2)
            cache=root/(sha(SPGB_CAPITAL.encode())+'.json')
            row=json.loads(cache.read_text())
            self.assertIs(row['external_html_v1'],True)
            self.assertEqual(PilotClient(root,offline=True).get(SPGB_CAPITAL),(body,SPGB_CAPITAL))
            del row['external_html_v1']
            cache.write_text(json.dumps(row))
            with self.assertRaisesRegex(RuntimeError,'invalid_external_cache_entry'):
                PilotClient(root,offline=True).get(SPGB_CAPITAL)

    def roundtrip(self,url,body):
        from evidence_audit import Auditor
        from citation_registry import passage_identity
        calls=[]
        def get(u):
            calls.append(u)
            return body,u
        audit=Auditor(SimpleNamespace(get=get))
        doc=audit.document(url,'en')
        self.assertNotIsInstance(doc,dict)
        self.assertIs(audit.document(url,'en'),doc)
        self.assertEqual(calls,[url])
        self.assertFalse(audit.publication[('en',url)]['reuse_authorized'])
        with TemporaryDirectory() as tmp, WorkLibrary(Path(tmp)/'a.sqlite3') as a, WorkLibrary(Path(tmp)/'b.sqlite3') as b:
            src,dst=CitationRegistry(a.db),CitationRegistry(b.db)
            rf=ref(RAW,7); c=candidate(doc)
            src.record(RAW,rf,doc,c,review(RAW,rf,doc,c))
            bundle=export_bundle(src)
            self.assertEqual(len(bundle['entries']),1)
            self.assertEqual(import_bundle(dst,bundle,fingerprint(bundle))['inserted'],1)
            self.assertEqual(import_bundle(dst,bundle,fingerprint(bundle))['already_present'],1)
            got=dst.reconstruct(RAW,rf,doc)
            self.assertEqual(got['status'],'reviewed_passage_reconstructed')
            self.assertEqual(got['fragments'][0]['text'],doc.blocks[0])
            self.assertEqual(got['rights'],'unreviewed')
            self.assertFalse(got['auto_publish'])
            retr=SimpleNamespace(client=SimpleNamespace(events=[]),
                                 retrieve=lambda case:self.fail('unexpected retrieval'))
            result=prepare_handoff(request(locked()),dst,retr,lambda *args:RAW,audit,search_missing=False)
            self.assertEqual(result['rows'][0]['state'],REVIEWED)
            self.assertEqual(result['rows'][0]['published_passage']['fragments'][0]['text'],doc.blocks[0])
            # Same visible text and same chapter revision are insufficient.
            changed=Auditor(SimpleNamespace(get=lambda u:(body+b'<!--changed-->',u))).document(url,'en')
            self.assertNotIsInstance(changed,dict)
            self.assertEqual(changed.blocks,doc.blocks)
            self.assertEqual(dst.reconstruct(RAW,rf,changed)['status'],'target_evidence_changed')
            c2=candidate(changed)
            src.record(RAW,rf,changed,c2,review(RAW,rf,changed,c2))
            rows=export_bundle(src)['entries']
            self.assertEqual(len({passage_identity(row['entry']) for row in rows}),2)
            self.assertEqual(src.lookup(RAW,rf)['status'],'ambiguous_reviewed_passages')

    def test_wikisource_registry_transfer_and_prepared_reuse(self):
        from external_documents import WS_BASE
        self.roundtrip(WS_BASE+'3',self.ws())

    def test_editorial_registry_transfer_and_prepared_reuse(self):
        from external_documents import SPGB_CAPITAL
        self.roundtrip(SPGB_CAPITAL,self.html())
