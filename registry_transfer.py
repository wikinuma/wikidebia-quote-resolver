"""Private transport of existing reviewed receipts, not a second registry.

Only transfer between trusted environments. The expected digest must arrive
through an independently trusted channel; SHA-256 is integrity, not authorship.
No document bodies, HTTP caches, credentials or rights grants. The v1 and
v2 formats contain no quotation text. The opt-in v3 full snapshot includes
only exact selected fragments with explicit retention and encrypted-transfer
permission, together with their original receipts and scoped attestations.
The normal resolver must still rebind the source and revalidate the target.
"""
import argparse
from collections import defaultdict
import fcntl
import json
from pathlib import Path

from alignment_store import encode
from citation_registry import CitationRegistry, DECISIONS, fingerprint, passage_identity, require_digest
from evidence_audit import document_provider
from grouped_review import private_dir, write_private
from navigation import canonical_mia
from resolver import sha
from translation_handoff import locked_policy, parameter_signature, validate_request
from work_library import WorkLibrary

BUNDLE = 'wikidebia-prepared-receipt-transfer-1'
BUNDLE_WITH_ATTESTATIONS = 'wikidebia-prepared-receipt-transfer-2'
BUNDLE_WITH_RETAINED_PASSAGES = 'wikidebia-prepared-receipt-transfer-3'
BUNDLE_WITH_CORRESPONDENCES = 'wikidebia-prepared-receipt-transfer-4'
INVENTORY = 'wikidebia-prepared-receipt-inventory-1'
SELECTION = 'wikidebia-prepared-receipt-selection-1'
RECEIPT = 'wikidebia-prepared-citation-receipt-1'
SOURCE = 'wikidebia-mia-prepared-source-1'
MAX_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 50000
SOURCE_FIELDS = {'schema', 'provider', 'mia_url', 'quote_sha256',
                 'quote_wikitext_sha256', 'metadata_sha256'}


def fields(value, expected):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise ValueError('invalid_transfer_fields')


def integer(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError('invalid_transfer_integer')


def digest_fields(value, names):
    for name in names:
        require_digest(value[name])


def validate_entry(key, entry):
    """Validate the complete existing receipt contract without inventing
    documentary or semantic verification. Unknown fields/versions fail closed.
    """
    require_digest(key)
    fields(entry, {'schema', 'source', 'target', 'decision', 'fragments',
                   'review_packet_sha256', 'reviewer', 'semantic_status', 'rights',
                   'auto_publish'})
    if (entry['schema'] != RECEIPT or entry['rights'] != 'unreviewed'
            or entry['auto_publish'] is not False
            or entry['semantic_status'] != 'editorial_decision_recorded'
            or not isinstance(entry['decision'], str) or entry['decision'] not in DECISIONS
            or not isinstance(entry['reviewer'], str) or not entry['reviewer'].strip()
            or len(entry['reviewer']) > 120):
        raise ValueError('invalid_transfer_receipt_scope')
    require_digest(entry['review_packet_sha256'])
    source = entry['source']
    fields(source, SOURCE_FIELDS | {'source_key', 'has_explicit_ellipsis', 'occurrence'})
    if (source['schema'] != SOURCE or source['provider'] != 'mia'
            or not isinstance(source['mia_url'], str)
            or canonical_mia(source['mia_url']) != source['mia_url']
            or type(source['has_explicit_ellipsis']) is not bool):
        raise ValueError('invalid_transfer_source')
    digest_fields(source, ('quote_sha256', 'quote_wikitext_sha256',
                           'metadata_sha256', 'source_key'))
    if fingerprint({k: source[k] for k in SOURCE_FIELDS}) != source['source_key']:
        raise ValueError('transfer_source_key_mismatch')
    occurrence = source['occurrence']
    fields(occurrence, {'revision', 'template_index', 'template_sha256'})
    integer(occurrence['revision'], 1)
    integer(occurrence['template_index'])
    require_digest(occurrence['template_sha256'])
    target = entry['target']
    fields(target, {'document', 'char_start', 'char_end', 'text_sha256', 'candidate_key'})
    doc = target['document']
    fields(doc, {'url', 'revision', 'body_sha256', 'blocks_sha256'})
    if not isinstance(doc['url'], str):
        raise ValueError('invalid_transfer_document')
    document_provider(doc['url'], 'en')
    if doc['revision'] is not None:
        integer(doc['revision'], 1)
    digest_fields(doc, ('body_sha256', 'blocks_sha256'))
    digest_fields(target, ('text_sha256', 'candidate_key'))
    if fingerprint({k: v for k, v in target.items() if k != 'candidate_key'}) != target['candidate_key']:
        raise ValueError('transfer_candidate_key_mismatch')
    lo, hi = target['char_start'], target['char_end']
    integer(lo)
    integer(hi, lo + 1)
    fragments = entry['fragments']
    if not isinstance(fragments, list) or not fragments:
        raise ValueError('invalid_transfer_fragments')
    previous = None
    for fragment in fragments:
        fields(fragment, {'char_start', 'char_end', 'text_sha256'})
        a, b = fragment['char_start'], fragment['char_end']
        integer(a, lo)
        integer(b, a + 1)
        if b > hi or (previous is not None and a <= previous):
            raise ValueError('invalid_transfer_fragment_coordinates')
        require_digest(fragment['text_sha256'])
        previous = b
    complete = (len(fragments) == 1 and fragments[0]['char_start'] == lo
                and fragments[0]['char_end'] == hi)
    decision = entry['decision']
    if (decision == 'complete_equivalent'
            and (not complete or fragments[0]['text_sha256'] != target['text_sha256'])):
        raise ValueError('invalid_transfer_complete_span')
    if decision == 'boundary_adjustment' and (len(fragments) != 1 or complete):
        raise ValueError('invalid_transfer_boundary')
    if (decision == 'omission_adjustment'
            and (len(fragments) < 2 or not source['has_explicit_ellipsis'])):
        raise ValueError('invalid_transfer_omission')
    if fingerprint(entry) != key:
        raise ValueError('transfer_entry_digest_mismatch')
    return source['source_key']


def literal_selector(quote_hash, metadata_hash):
    """Stable *filter*, not a source identity or proof. The existing receipt
    retains the stronger source key and must still be rebound and revalidated.
    No reparse of a quotation's rendered text is needed for selecting receipts.
    """
    require_digest(quote_hash)
    require_digest(metadata_hash)
    return fingerprint({'quote_wikitext_sha256': quote_hash,
                        'metadata_sha256': metadata_hash})


def build_selection(requests):
    """From kit requests already bound to one French lock. No network, DB,
    text, title, URL or revision in the output. The receiving registry may
    contain multiple editorial receipts for a selector; transfer all of them.
    """
    lock = None
    request_digests, ids, selectors = set(), set(), set()
    for request in requests:
        digest = validate_request(request)
        if digest in request_digests:
            raise ValueError('duplicate_selection_request')
        request_digests.add(digest)
        if lock is None:
            lock = request['source_lock_sha256']
        elif lock != request['source_lock_sha256']:
            raise ValueError('mixed_selection_source_locks')
        for item in request['items']:
            if item['id'] in ids:
                raise ValueError('duplicate_selection_occurrence')
            ids.add(item['id'])
            if len(ids) > MAX_ENTRIES:
                raise ValueError('selection_occurrence_limit')
            if item['revision'] is None or locked_policy(item)['route'] != 'mia':
                continue
            pairs = parameter_signature(item['source_parameters'])
            quote = dict(pairs)['citation']
            selectors.add(literal_selector(sha(quote.encode('utf-8')),
                            fingerprint([(k, v) for k, v in pairs if k != 'citation'])))
        if len(request_digests) > MAX_ENTRIES:
            raise ValueError('selection_request_limit')
    if lock is None:
        raise ValueError('selection_requires_request')
    return {'schema': SELECTION, 'source_lock_sha256': lock,
            'request_sha256s': sorted(request_digests), 'selectors': sorted(selectors)}


def selection_keys(value, expected_sha):
    require_digest(expected_sha)
    fields(value, {'schema', 'source_lock_sha256', 'request_sha256s', 'selectors'})
    if value['schema'] != SELECTION:
        raise ValueError('invalid_selection_schema')
    require_digest(value['source_lock_sha256'])
    for key in ('request_sha256s', 'selectors'):
        rows = value[key]
        if not isinstance(rows, list) or len(rows) > MAX_ENTRIES:
            raise ValueError('invalid_selection_list')
        for row in rows:
            require_digest(row)
        if rows != sorted(set(rows)):
            raise ValueError('noncanonical_selection_list')
    if not value['request_sha256s'] or fingerprint(value) != expected_sha:
        raise ValueError('selection_digest_mismatch')
    return set(value['selectors'])


def _stored_rows(registry, source_keys=None, *, selectors=None):
    if selectors is not None and source_keys is not None:
        raise ValueError('conflicting_transfer_scope')
    if selectors is not None and not selectors:
        return []
    selected = None if source_keys is None else set(source_keys)
    if selected is not None:
        for key in selected:
            require_digest(key)
    if selected is not None and not selected:
        return []
    # Use the existing index for scoped exports; avoid SQLite variable limits.
    db = registry.db
    if selected is None:
        cursors = [db.execute('SELECT entry_sha256,source_key,entry FROM prepared_citations_v1')]
    else:
        cursors = (db.execute('SELECT entry_sha256,source_key,entry FROM prepared_citations_v1 WHERE source_key=?',
                              (key,)) for key in sorted(selected))
    rows = []
    for cursor in cursors:
        for key, source_key, raw in cursor:
            entry = json.loads(raw)
            if validate_entry(key, entry) != source_key or encode(entry) != raw:
                raise ValueError('transfer_registry_integrity_mismatch')
            if selectors is not None:
                source = entry['source']
                if literal_selector(source['quote_wikitext_sha256'],
                                    source['metadata_sha256']) not in selectors:
                    continue
            rows.append({'entry_sha256': key, 'entry': entry})
            if len(rows) > MAX_ENTRIES:
                raise ValueError('transfer_entry_limit')
    return sorted(rows, key=lambda row: row['entry_sha256'])


def inventory(registry, source_keys=None, *, selection=None, selection_sha=None):
    selectors = _selection_scope(selection, selection_sha)
    return {'schema': INVENTORY,
            'entry_sha256s': [row['entry_sha256'] for row in
                              _stored_rows(registry, source_keys, selectors=selectors)]}


def _selection_scope(selection, selection_sha):
    if (selection is None) != (selection_sha is None):
        raise ValueError('selection_requires_expected_digest')
    return None if selection is None else selection_keys(selection, selection_sha)


def known_inventory(value):
    fields(value, {'schema', 'entry_sha256s'})
    keys = value['entry_sha256s']
    if value['schema'] != INVENTORY or not isinstance(keys, list) or len(keys) > MAX_ENTRIES:
        raise ValueError('invalid_transfer_inventory')
    for key in keys:
        require_digest(key)
    if keys != sorted(set(keys)):
        raise ValueError('noncanonical_transfer_inventory')
    return set(keys)


def export_bundle(registry, *, source_keys=None, known=None, selection=None, selection_sha=None,
                  include_attestations=False, include_retained_passages=False,
                  include_correspondences=False):
    if include_correspondences:
        include_retained_passages = True
    if include_retained_passages:
        include_attestations = True
    if include_attestations:
        # The deployed encrypted transport is a full snapshot. Keep the old
        # scoped/delta contract unchanged until its dependency closure is needed.
        if any(v is not None for v in (source_keys, known, selection, selection_sha)):
            raise ValueError('documentary_transfer_requires_full_snapshot')
        from documentary_attestations import DocumentaryAttestations
        db = registry.db
        if db.in_transaction:
            raise ValueError('transfer_requires_clean_transaction')
        store = DocumentaryAttestations(registry)
        if include_retained_passages:
            from retained_passages import RetainedPassages, utc_day
            retained = RetainedPassages(registry)
        if include_correspondences:
            from prepared_correspondences import PreparedCorrespondences
            correspondences = PreparedCorrespondences(registry)
        db.execute('BEGIN')
        with db:
            rows = _stored_rows(registry)
            attestations = store.transfer_rows(limit=MAX_ENTRIES - len(rows))
            fragments = (retained.transfer_rows(
                limit=MAX_ENTRIES - len(rows) - len(attestations), as_of=utc_day())
                if include_retained_passages else None)
            leads = (correspondences.transfer_rows(limit=MAX_ENTRIES-len(rows)-len(attestations)-len(fragments))
                     if include_correspondences else None)
        bundle = {'schema': BUNDLE_WITH_ATTESTATIONS, 'entries': rows,
                  'documentary_attestations': attestations,
                  'rights': 'unreviewed', 'auto_publish': False}
        if include_retained_passages:
            bundle.update(schema=BUNDLE_WITH_RETAINED_PASSAGES, retained_passages=fragments)
        if include_correspondences:
            bundle.update(schema=BUNDLE_WITH_CORRESPONDENCES, prepared_correspondences=leads)
        if len(encode(bundle).encode('utf-8')) + 1 > MAX_BYTES:
            raise ValueError('transfer_byte_limit')
        return bundle
    selectors = _selection_scope(selection, selection_sha)
    known = set() if known is None else known_inventory(known)
    rows = [row for row in _stored_rows(registry, source_keys, selectors=selectors)
            if row['entry_sha256'] not in known]
    bundle = {'schema': BUNDLE, 'entries': rows, 'rights': 'unreviewed', 'auto_publish': False}
    if len(encode(bundle).encode('utf-8')) + 1 > MAX_BYTES:
        raise ValueError('transfer_byte_limit')
    return bundle


def import_bundle(registry, bundle, expected_sha, *, allow_retained_passages=False):
    require_digest(expected_sha)
    if not isinstance(bundle, dict):
        raise ValueError('invalid_transfer_bundle')
    with_correspondences = bundle.get('schema') == BUNDLE_WITH_CORRESPONDENCES
    with_text = bundle.get('schema') in (BUNDLE_WITH_RETAINED_PASSAGES, BUNDLE_WITH_CORRESPONDENCES)
    if with_text and not allow_retained_passages:
        raise ValueError('retained_transfer_requires_explicit_opt_in')
    extended = bundle.get('schema') in (BUNDLE_WITH_ATTESTATIONS, BUNDLE_WITH_RETAINED_PASSAGES, BUNDLE_WITH_CORRESPONDENCES)
    expected_fields = {'schema', 'entries', 'rights', 'auto_publish'}
    if extended:
        expected_fields.add('documentary_attestations')
    if with_text:
        expected_fields.add('retained_passages')
    if with_correspondences:
        expected_fields.add('prepared_correspondences')
    fields(bundle, expected_fields)
    rows = bundle['entries']
    if (bundle['schema'] not in (BUNDLE, BUNDLE_WITH_ATTESTATIONS, BUNDLE_WITH_RETAINED_PASSAGES, BUNDLE_WITH_CORRESPONDENCES)
            or bundle['rights'] != 'unreviewed'
            or bundle['auto_publish'] is not False or not isinstance(rows, list)
            or len(rows) > MAX_ENTRIES):
        raise ValueError('invalid_transfer_bundle')
    if len(encode(bundle).encode('utf-8')) + 1 > MAX_BYTES:
        raise ValueError('transfer_byte_limit')
    if fingerprint(bundle) != expected_sha:
        raise ValueError('transfer_bundle_digest_mismatch')
    keys, validated, affected = [], [], set()
    for row in rows:
        fields(row, {'entry_sha256', 'entry'})
        key, entry = row['entry_sha256'], row['entry']
        source_key = validate_entry(key, entry)
        keys.append(key)
        affected.add(source_key)
        validated.append((key, source_key, encode(entry)))
    if keys != sorted(set(keys)):
        raise ValueError('noncanonical_transfer_entries')
    attestations = []
    if extended:
        from documentary_attestations import DocumentaryAttestations, validate_attestation
        attestations = bundle['documentary_attestations']
        if (not isinstance(attestations, list)
                or len(attestations) + len(rows) > MAX_ENTRIES):
            raise ValueError('invalid_documentary_transfer_entries')
        attestation_keys = []
        origin_keys = set(keys)
        for row in attestations:
            fields(row, {'attestation_sha256', 'entry'})
            key, value = row['attestation_sha256'], row['entry']
            require_digest(key)
            validate_attestation(value)
            if fingerprint(value) != key:
                raise ValueError('documentary_transfer_digest_mismatch')
            if value['origin_receipt_sha256'] not in origin_keys:
                raise ValueError('documentary_transfer_missing_origin')
            attestation_keys.append(key)
        if attestation_keys != sorted(set(attestation_keys)):
            raise ValueError('noncanonical_documentary_transfer_entries')
    retained_rows = []
    if with_text:
        from retained_passages import RetainedPassages, utc_day, validate_fragments
        day = utc_day()
        retained_rows = bundle['retained_passages']
        if (not isinstance(retained_rows, list)
                or len(rows) + len(attestations) + len(retained_rows) > MAX_ENTRIES):
            raise ValueError('invalid_retained_transfer_entries')
        origins = {row['entry_sha256']: row['entry'] for row in rows}
        permissions = defaultdict(list)
        for row in attestations:
            entry = row['entry']
            if entry['scope']['kind'] == 'retention':
                permissions[entry['origin_receipt_sha256']].append(row)
        retained_keys = []
        for row in retained_rows:
            fields(row, {'receipt_sha256', 'retention_sha256', 'fragments'})
            receipt = require_digest(row['receipt_sha256'])
            retention = require_digest(row['retention_sha256'])
            candidates = permissions.get(receipt, [])
            if receipt not in origins or len(candidates) != 1:
                raise ValueError('retained_transfer_permission_required')
            permission = candidates[0]
            entry = permission['entry']
            decision, review = entry['decision'], entry['review']
            if (permission['attestation_sha256'] != retention
                    or entry['document'] != origins[receipt]['target']['document']
                    or review['valid_until'] is not None or review['reviewed_on'] > day
                    or decision['status'] != 'retention_reviewed'
                    or decision['local_storage_allowed'] is not True
                    or decision['encrypted_transfer_allowed'] is not True
                    or decision['conditions_satisfied'] is not True):
                raise ValueError('retained_transfer_permission_required')
            validate_fragments(origins[receipt], row['fragments'])
            retained_keys.append(receipt)
        if retained_keys != sorted(set(retained_keys)):
            raise ValueError('noncanonical_retained_transfer_entries')
    leads = []
    if with_correspondences:
        from prepared_correspondences import PreparedCorrespondences, validate_rows
        leads = validate_rows(bundle['prepared_correspondences'],
                              MAX_ENTRIES-len(rows)-len(attestations)-len(retained_rows))
    # Preserve every competing review. Never overwrite or select a winner.
    # BEGIN IMMEDIATE makes the entire import and conflict report atomic.
    db = registry.db
    if db.in_transaction:
        raise ValueError('transfer_requires_clean_transaction')
    store = DocumentaryAttestations(registry) if extended else None
    retained = RetainedPassages(registry) if with_text else None
    correspondence_store = PreparedCorrespondences(registry) if with_correspondences else None
    db.execute('BEGIN IMMEDIATE')
    inserted = 0
    attestations_inserted = 0
    retained_inserted = retained_skipped = 0
    leads_inserted = 0
    try:
        for key, source_key, raw in validated:
            found = db.execute('SELECT source_key,entry FROM prepared_citations_v1 WHERE entry_sha256=?',
                               (key,)).fetchone()
            if found is not None:
                if tuple(found) != (source_key, raw):
                    raise ValueError('transfer_existing_entry_mismatch')
                continue
            db.execute('INSERT INTO prepared_citations_v1 VALUES (?,?,?)', (key, source_key, raw))
            inserted += 1
        if extended:
            for row in attestations:
                _, added = store.record_in_transaction(row['entry'])
                attestations_inserted += int(added)
        if with_text:
            for row in retained_rows:
                # Incoming permissions are structurally valid, but another
                # review in the destination may forbid storing their text.
                # Do not roll back negative evidence imported in this batch.
                if retained.permission(row['receipt_sha256'], as_of=day, transfer=True) != row['retention_sha256']:
                    retained_skipped += 1
                    continue
                retained_inserted += retained.record_in_transaction(row, as_of=day, transfer=True)
        if with_correspondences:
            leads_inserted = correspondence_store.record_in_transaction(leads)
        groups = defaultdict(set)
        for row in _stored_rows(registry, affected):
            entry = row['entry']
            groups[entry['source']['source_key']].add(passage_identity(entry))
        conflicts = sum(len(group) > 1 for group in groups.values())
        db.commit()
    except BaseException:
        db.rollback()
        raise
    result = {'bundle_sha256': expected_sha, 'entries': len(rows), 'inserted': inserted,
              'already_present': len(rows) - inserted, 'conflicting_sources': conflicts,
              'rights': 'unreviewed', 'auto_publish': False,
              'fresh_documentary_verification': False}
    if extended:
        result.update(attestations=len(attestations),
                      attestations_inserted=attestations_inserted,
                      attestations_already_present=len(attestations) - attestations_inserted)
    if with_text:
        result.update(retained_passages=len(retained_rows), retained_inserted=retained_inserted,
                      retained_already_present=len(retained_rows) - retained_inserted - retained_skipped,
                      retained_skipped=retained_skipped)
    if with_correspondences:
        result.update(correspondences=len(leads), correspondences_inserted=leads_inserted,
                      correspondences_already_present=len(leads)-leads_inserted)
    return result


def read_private_json(path, *, canonical=True):
    # Read a bounded regular file; never unpack a ZIP, load code or copy a DB.
    with path.open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('transfer_byte_limit')
    def unique(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError('duplicate_transfer_json_key')
            out[key] = value
        return out
    value = json.loads(raw.decode('utf-8'), object_pairs_hook=unique)
    if canonical and raw != (encode(value) + '\n').encode('utf-8'):
        raise ValueError('noncanonical_transfer_json')
    return value


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--state', type=Path)
    sub = p.add_subparsers(dest='command', required=True)
    s = sub.add_parser('select')
    s.add_argument('--request', type=Path, action='append', required=True)
    s.add_argument('--out', type=Path, required=True)
    for command in ('inventory', 'export'):
        s = sub.add_parser(command)
        s.add_argument('--out', type=Path, required=True)
        scope = s.add_mutually_exclusive_group()
        scope.add_argument('--source-key', action='append')
        scope.add_argument('--selection', type=Path)
        s.add_argument('--selection-sha256')
        if command == 'export':
            s.add_argument('--known-inventory', type=Path)
            s.add_argument('--include-attestations', action='store_true',
                           help='opt-in full v2 snapshot; no scoped or delta export')
            s.add_argument('--include-retained-passages', action='store_true',
                           help='opt-in private v3 snapshot; only explicitly transferable fragments')
            s.add_argument('--include-correspondences', action='store_true',
                           help='opt-in private v4 snapshot; includes prepared correspondence metadata')
    s = sub.add_parser('import')
    s.add_argument('--bundle', type=Path, required=True)
    s.add_argument('--sha256', required=True)
    s.add_argument('--allow-retained-passages', action='store_true')
    s = sub.add_parser('import-correspondences', help='import a pinned private prepared index, not receipts')
    s.add_argument('--index', type=Path, required=True)
    s.add_argument('--sha256', required=True)
    s = sub.add_parser('plan-attestations',
                       help='plan missing documentary reviews for an explicit receipt batch')
    selection = s.add_mutually_exclusive_group(required=True)
    selection.add_argument('--receipt-sha256', action='append')
    selection.add_argument('--record-result', type=Path, action='append')
    s.add_argument('--target-origin', required=True)
    s.add_argument('--target-policy-sha256', required=True)
    s.add_argument('--include-retention', action='store_true')
    s.add_argument('--out', type=Path, required=True)
    s = sub.add_parser('record-attestations')
    data = s.add_mutually_exclusive_group(required=True)
    data.add_argument('--batch', type=Path)
    data.add_argument('--reply', type=Path,
                      help='compact explicit documentary reply; requires a trusted plan')
    s.add_argument('--sha256', required=True)
    s.add_argument('--plan', type=Path)
    s.add_argument('--plan-sha256')
    s = sub.add_parser('retain-passages',
                       help='record only explicitly permitted exact fragments from private evidence')
    s.add_argument('--batch', type=Path, required=True)
    s.add_argument('--sha256', required=True)
    s = sub.add_parser('query-attestations')
    s.add_argument('--request', type=Path, required=True)
    s.add_argument('--sha256', required=True)
    s.add_argument('--out', type=Path, required=True)
    args = p.parse_args(argv)
    if args.command == 'select':
        value = build_selection(read_private_json(path) for path in args.request)
        out = private_dir(args.out.parent) / args.out.name
        write_private(out, value)
        print(json.dumps({'sha256': fingerprint(value), 'selectors': len(value['selectors']),
                          'requests': len(value['request_sha256s']), 'bytes': out.stat().st_size,
                          'rights': 'unreviewed', 'auto_publish': False}, sort_keys=True))
        return 0
    if args.state is None:
        p.error('--state is required for registry commands')
    if args.command == 'record-attestations':
        if bool(args.plan) != bool(args.plan_sha256):
            p.error('--plan and --plan-sha256 must be supplied together')
        if args.reply and not args.plan:
            p.error('--reply requires --plan and --plan-sha256')
    selection = None
    selection_sha = None
    if args.command in ('inventory', 'export'):
        if (args.selection is None) != (args.selection_sha256 is None):
            p.error('--selection and --selection-sha256 must be supplied together')
        if args.selection is not None:
            selection = read_private_json(args.selection)
            selection_sha = args.selection_sha256
            selection_keys(selection, selection_sha)
    state = private_dir(args.state)
    # Same campaign lock and same existing DB as both preparation paths.
    with (state / 'campaign.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with WorkLibrary(state / 'works.sqlite3') as library:
            registry = CitationRegistry(library.db)
            if args.command == 'import':
                result = import_bundle(registry, read_private_json(args.bundle), args.sha256,
                                       allow_retained_passages=args.allow_retained_passages)
            elif args.command == 'import-correspondences':
                from prepared_correspondences import PreparedCorrespondences
                result = PreparedCorrespondences(registry).record_index(
                    read_private_json(args.index, canonical=False), args.sha256)
            elif args.command == 'retain-passages':
                from retained_passages import RetainedPassages
                result = RetainedPassages(registry).record_many(
                    read_private_json(args.batch), args.sha256)
            elif args.command == 'plan-attestations':
                from documentary_preparation import plan_reviews, receipt_keys, request_for, summarize
                from retained_passages import utc_day
                # grouped_review prints regular JSON, not canonical bytes.
                # It contains only the exact receipts from that review result.
                keys = (args.receipt_sha256 if args.receipt_sha256 is not None else
                        receipt_keys(read_private_json(path, canonical=False)
                                     for path in args.record_result))
                request = request_for(keys, target_origin=args.target_origin,
                                      target_policy_sha256=args.target_policy_sha256,
                                      include_retention=args.include_retention)
                value = plan_reviews(registry, request, as_of=utc_day())
                out = private_dir(args.out.parent) / args.out.name
                write_private(out, value)
                result = summarize(value)
            elif args.command in ('record-attestations', 'query-attestations'):
                from documentary_attestations import DocumentaryAttestations
                if args.command == 'record-attestations':
                    if args.plan:
                        from documentary_preparation import record_planned_reviews, record_planned_reply
                        from retained_passages import utc_day
                        record = record_planned_reply if args.reply else record_planned_reviews
                        result = record(
                            registry, read_private_json(args.plan), args.plan_sha256,
                            read_private_json(args.reply or args.batch), args.sha256, as_of=utc_day())
                    else:
                        result = DocumentaryAttestations(registry).record_many(
                            read_private_json(args.batch), args.sha256)
                else:
                    store = DocumentaryAttestations(registry)
                    from datetime import datetime, timezone
                    value = store.query_many(read_private_json(args.request), args.sha256,
                                             as_of=datetime.now(timezone.utc).date().isoformat())
                    out = private_dir(args.out.parent) / args.out.name
                    write_private(out, value)
                    result = {'sha256': fingerprint(value), 'occurrences': len(value['rows']),
                              'reviews_available': sum(r['applicability']['status'] == 'reviews_available'
                                                       for r in value['rows']),
                              'auto_publish': False, 'fresh_documentary_verification': False}
            else:
                if args.command == 'inventory':
                    value = inventory(registry, args.source_key, selection=selection,
                                      selection_sha=selection_sha)
                    count = len(value['entry_sha256s'])
                else:
                    known = read_private_json(args.known_inventory) if args.known_inventory else None
                    value = export_bundle(registry, source_keys=args.source_key, known=known,
                                          selection=selection, selection_sha=selection_sha,
                                          include_attestations=args.include_attestations,
                                          include_retained_passages=args.include_retained_passages,
                                          include_correspondences=args.include_correspondences)
                    count = len(value['entries'])
                out = private_dir(args.out.parent) / args.out.name
                write_private(out, value)
                result = {'sha256': fingerprint(value), 'entries': count,
                          'bytes': out.stat().st_size, 'rights': 'unreviewed', 'auto_publish': False}
                if value.get('schema') in (BUNDLE_WITH_ATTESTATIONS, BUNDLE_WITH_RETAINED_PASSAGES, BUNDLE_WITH_CORRESPONDENCES):
                    result['attestations'] = len(value['documentary_attestations'])
                if value.get('schema') in (BUNDLE_WITH_RETAINED_PASSAGES, BUNDLE_WITH_CORRESPONDENCES):
                    result['retained_passages'] = len(value['retained_passages'])
                if value.get('schema') == BUNDLE_WITH_CORRESPONDENCES:
                    result['correspondences'] = len(value['prepared_correspondences'])
            print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
