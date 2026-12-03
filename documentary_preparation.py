"""Plan documentary work for an explicit batch of newly prepared receipts.

This is a private, text-free view of the existing registry, not a new
campaign or a review engine. A plan never attests anything by itself.
It can be built directly from the receipts returned by grouped_review.
Stored decisions remain bound to exact documents. A compact reply may share
an explicit review across several document tasks; passage/retention stay
receipt-bound.
"""
from collections import Counter
from copy import deepcopy
from alignment_store import encode
from citation_registry import fingerprint, passage_identity, require_digest
from documentary_attestations import (
    DocumentaryAttestations, fields, iso_date, scope_key, validate_attestation,
    validate_scope,
)

REQUEST = 'wikidebia-documentary-plan-request-1'
PLAN = 'wikidebia-documentary-review-plan-1'
BATCH = 'wikidebia-documentary-review-batch-1'
REPLY = 'wikidebia-documentary-plan-reply-1'
MAX_ENTRIES = 50000
MAX_BYTES = 64 * 1024 * 1024


def receipt_keys(results):
    """Consume the exact receipts returned by an explicit linguistic review.

    No whole-registry inventory or historical Work scan. Multiple result files
    may refer to the same receipt; plan that exact receipt only once.
    """
    keys = set()
    for result in results:
        if (not isinstance(result, dict) or result.get('auto_publish') is not False
                or result.get('rights') != 'unreviewed'
                or not isinstance(result.get('receipts'), list)
                or type(result.get('recorded')) is not int
                or result['recorded'] != len(result['receipts'])):
            raise ValueError('invalid_documentary_record_result')
        for row in result['receipts']:
            fields(row, {'entry_sha256', 'source_key', 'status'})
            if row['status'] != 'recorded':
                raise ValueError('invalid_documentary_record_result')
            require_digest(row['source_key'])
            keys.add(require_digest(row['entry_sha256']))
            if len(keys) > MAX_ENTRIES:
                raise ValueError('documentary_plan_entry_limit')
    return sorted(keys)


def request_for(receipts, *, target_origin, target_policy_sha256, include_retention=False):
    value = {'schema': REQUEST, 'receipt_sha256s': sorted(set(receipts)),
             'target_origin': target_origin, 'target_policy_sha256': target_policy_sha256,
             'include_retention': include_retention}
    validate_request(value)
    return value



def add_plan_options(parser):
    """Opt-in at the trusted caller, never in the review reply itself."""
    parser.add_argument('--documentary-policy-sha256',
                        help='prepare missing documentary tasks under this trusted target policy')
    parser.add_argument('--documentary-target-origin', default='https://en.wikidebates.org')
    parser.add_argument('--documentary-retention', action='store_true',
                        help='also plan separate explicit retention reviews')


def plan_options(args):
    policy = getattr(args, 'documentary_policy_sha256', None)
    retention = getattr(args, 'documentary_retention', False)
    origin = getattr(args, 'documentary_target_origin', 'https://en.wikidebates.org')
    if policy is None:
        if retention or origin != 'https://en.wikidebates.org':
            raise ValueError('documentary_options_require_target_policy')
        return None
    value = {'target_origin': origin, 'target_policy_sha256': policy,
             'include_retention': retention}
    request_for([], **value)
    return value


def write_receipt_plan(registry, receipts, directory, options):
    """Emit one private, content-addressed plan; retries need no new review."""
    from grouped_review import private_dir
    from citation_inventory import atomic_private
    from retained_passages import utc_day
    request = request_for(receipts, **options)
    plan = plan_reviews(registry, request, as_of=utc_day())
    summary = summarize(plan)
    directory = private_dir(directory)
    path = directory / ('documentary-plan-' + summary['plan_sha256'] + '.json')
    raw = (encode(plan) + '\n').encode('utf-8')
    if path.is_symlink():
        raise ValueError('documentary_plan_path_not_regular')
    if path.exists():
        if (not path.is_file() or path.stat().st_mode & 0o077
                or path.stat().st_size != len(raw) or path.read_bytes() != raw):
            raise ValueError('stored_documentary_plan_changed')
    else:
        atomic_private(path, plan)
    return {**summary, 'plan_path': str(path)}


def applied_packet_receipts(registry, packet, reply):
    """Recover receipts for an *explicitly applied* packet, without new reads.

    The campaign caller first authenticates the stored packet and the identical
    applied reply. This recovers only the exact accepted receipts, not a
    historical inventory, preferred edition or newly chosen correspondence.
    """
    from citation_registry import DECISIONS
    from registry_transfer import validate_entry
    import json
    if fingerprint(packet) != reply['packet_sha256']:
        raise ValueError('documentary_applied_packet_mismatch')
    keys = set()
    for decision in reply['decisions']:
        if decision['decision'] not in DECISIONS:
            continue
        source = packet['sources'][decision['id']]
        occurrence = source['occurrences'][0]['ref']
        target = packet['targets'][decision['candidate']]
        spans = [(target['char_start'] + lo, target['char_start'] + hi)
                 for lo, hi in decision['ranges']]
        matches = []
        for key, raw in registry.db.execute(
                'SELECT entry_sha256,entry FROM prepared_citations_v1 WHERE source_key=?',
                (source['source_key'],)):
            entry = json.loads(raw)
            if (entry.get('review_packet_sha256') != reply['packet_sha256']
                    or entry.get('reviewer') != reply['reviewer']
                    or entry.get('decision') != decision['decision']
                    or entry.get('target') != target):
                continue
            if (entry['source']['occurrence'] !=
                    {k: occurrence[k] for k in ('revision', 'template_index', 'template_sha256')}
                    or [(f['char_start'], f['char_end']) for f in entry['fragments']] != spans):
                continue
            if validate_entry(key, entry) != source['source_key'] or encode(entry) != raw:
                raise ValueError('documentary_applied_receipt_corrupt')
            matches.append(key)
        if len(matches) != 1:
            raise ValueError('documentary_applied_receipt_missing_or_ambiguous')
        keys.add(matches[0])
    return sorted(keys)


def validate_request(value):
    fields(value, {'schema', 'receipt_sha256s', 'target_origin',
                   'target_policy_sha256', 'include_retention'})
    keys = value['receipt_sha256s']
    if (value['schema'] != REQUEST or not isinstance(keys, list)
            or len(keys) > MAX_ENTRIES or type(value['include_retention']) is not bool):
        raise ValueError('invalid_documentary_plan_request')
    for key in keys:
        require_digest(key)
    if keys != sorted(set(keys)):
        raise ValueError('noncanonical_documentary_plan_receipts')
    validate_scope({'kind': 'rights_document', 'target_origin': value['target_origin'],
                    'target_policy_sha256': value['target_policy_sha256']})


def _plan(store, request, *, as_of):
    """One consistent transaction, one lookup per exact documentary scope."""
    validate_request(request)
    day = iso_date(as_of)
    docs, receipts, attestations, tasks = {}, {}, {}, {}
    ambiguous, receipt_cache = {}, {}

    def receipt(key):
        if key not in receipt_cache:
            receipt_cache[key] = store._receipt(key)
        return receipt_cache[key]

    rights = {'target_origin': request['target_origin'],
              'target_policy_sha256': request['target_policy_sha256']}
    for key in request['receipt_sha256s']:
        entry = receipt(key)
        source = entry['source']['source_key']
        if source not in ambiguous:
            # Match the registry's existing conflict rule without scanning
            # unrelated sources or picking a different linguistic receipt.
            choices = set()
            for (other,) in store.db.execute(
                    'SELECT entry_sha256 FROM prepared_citations_v1 WHERE source_key=?',
                    (source,)):
                choices.add(passage_identity(receipt(other)))
            ambiguous[source] = len(choices) != 1
        document = entry['target']['document']
        doc_key = fingerprint(document)
        docs[doc_key] = document
        receipts[key] = {'entry': entry, 'document_sha256': doc_key,
                         'status': ('ambiguous_reviewed_passages' if ambiguous[source]
                                    else 'recorded_receipt'),
                         'tasks': []}
        if ambiguous[source]:
            continue
        scopes = [{'kind': 'edition'}, {'kind': 'rights_document', **rights},
                  {'kind': 'passage', 'receipt_sha256': key}]
        if request['include_retention']:
            scopes.append({'kind': 'retention', 'receipt_sha256': key})
        for scope in scopes:
            task_id = scope_key(document, scope)
            if task_id not in tasks:
                found = store._lookup_scope(document, scope, day)
                refs = []
                for row in found['attestations']:
                    digest = row['attestation_sha256']
                    attestations[digest] = row['entry']
                    refs.append(digest)
                # Never suggest a new affirmative review over an existing
                # denial, conflict, expiration, or contextual uncertainty.
                # The append-only registry intentionally has no supersession
                # mechanism. Such cases need a separate explicit resolution.
                status = found['status']
                if status == 'attestation_found':
                    decision = found['attestations'][0]['entry']['decision']
                    wanted = {'passage': 'confirmed', 'rights_document': 'reuse_reviewed',
                              'retention': 'retention_reviewed'}.get(scope['kind'])
                    if wanted and decision['status'] != wanted:
                        status = decision['status']
                    elif scope['kind'] == 'edition':
                        meta = decision['metadata']
                        credit = meta['translation_credit']
                        if credit is not None and not any(
                                credit in (meta[k] or '') for k in ('authors', 'article', 'work', 'publisher')):
                            status = 'translation_credit_not_represented'
                    elif scope['kind'] == 'retention' and (
                            found['attestations'][0]['entry']['review']['valid_until'] is not None):
                        status = 'time_limited_retention'
                tasks[task_id] = {'document_sha256': doc_key, 'scope': scope,
                                  'origin_receipt_sha256': key, 'receipt_sha256s': [],
                                  'status': status, 'attestation_sha256s': refs}
            tasks[task_id]['receipt_sha256s'].append(key)
            receipts[key]['tasks'].append(task_id)
    # An existing passage review must identify the exact reviewed edition.
    # Report a mismatch rather than asking for a competing replacement.
    for task in tasks.values():
        if task['scope']['kind'] != 'passage' or task['status'] != 'attestation_found':
            continue
        edition = tasks[scope_key(docs[task['document_sha256']], {'kind': 'edition'})]
        value = attestations[task['attestation_sha256s'][0]]
        if (edition['status'] != 'attestation_found'
                or edition['attestation_sha256s'] != [value['decision']['edition_attestation_sha256']]):
            task['status'] = 'edition_attestation_mismatch'
    result = {'schema': PLAN, 'request': request, 'as_of': as_of,
              'documents': docs, 'receipts': receipts, 'tasks': tasks,
              'attestations': attestations, 'auto_publish': False,
              'fresh_documentary_verification': False}
    if len(tasks) > MAX_ENTRIES or len(encode(result).encode('utf-8')) + 1 > MAX_BYTES:
        raise ValueError('documentary_plan_limit')
    return result


def plan_reviews(registry, request, *, as_of):
    if registry.db.in_transaction:
        raise ValueError('documentary_requires_clean_transaction')
    store = DocumentaryAttestations(registry)
    registry.db.execute('BEGIN')
    with registry.db:
        return _plan(store, request, as_of=as_of)


def summarize(plan):
    return {'plan_sha256': fingerprint(plan), 'receipts': len(plan['receipts']),
            'documents': len(plan['documents']),
            'tasks': dict(Counter(r['status'] for r in plan['tasks'].values())),
            'missing_by_kind': dict(Counter(r['scope']['kind'] for r in plan['tasks'].values()
                                            if r['status'] == 'missing')),
            'ambiguous_receipts': sum(r['status'] != 'recorded_receipt' for r in plan['receipts'].values()),
            'auto_publish': False, 'fresh_documentary_verification': False}



def _expand_review_rows(plan, rows):
    """Expand explicitly covered chapters into the existing exact task rows.

    The editor identifies every reviewed document through the plan task and
    its exact URL. No URL prefix, author, title, inferred license, or previous
    passage approval can add another document to this group.
    """
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('invalid_documentary_reply_row')
        if 'task_sha256s' not in row:
            yield row
            continue
        fields(row, {'task_sha256s', 'reviewed_target_urls', 'review', 'decision'})
        ids, urls = row['task_sha256s'], row['reviewed_target_urls']
        if (not isinstance(ids, list) or not 2 <= len(ids) <= MAX_ENTRIES
                or not isinstance(urls, list) or len(urls) != len(ids)
                or any(not isinstance(url, str) for url in urls)):
            raise ValueError('invalid_documentary_shared_targets')
        keys = [require_digest(key) for key in ids]
        if len(set(keys)) != len(keys) or len(set(urls)) != len(urls):
            raise ValueError('invalid_documentary_shared_targets')
        tasks = [plan['tasks'].get(key) for key in keys]
        if any(task is None or task['status'] != 'missing' for task in tasks):
            raise ValueError('documentary_reply_outside_plan')
        kinds = {task['scope']['kind'] for task in tasks}
        if len(kinds) != 1 or not kinds <= {'edition', 'rights_document'}:
            raise ValueError('documentary_shared_scope_not_allowed')
        kind = next(iter(kinds))
        docs = [plan['documents'][task['document_sha256']] for task in tasks]
        if {doc['url'] for doc in docs} != set(urls):
            raise ValueError('documentary_shared_target_url_mismatch')
        # The supplied URLs are explicit evidence of reviewed membership, not
        # a discovery mechanism. Keep common evidence plus the exact chapter
        # in each stored review rather than copying all chapter URLs N times.
        review, decision = row['review'], row['decision']
        if (not isinstance(review, dict) or not isinstance(review.get('evidence_urls'), list)
                or not review['evidence_urls']
                or any(not isinstance(url, str) for url in review['evidence_urls'])
                or len(set(review['evidence_urls'])) != len(review['evidence_urls'])
                or not isinstance(decision, dict)):
            raise ValueError('invalid_documentary_shared_review')
        if kind == 'edition' and (not isinstance(decision.get('metadata'), dict)
                                  or 'link' in decision['metadata']):
            raise ValueError('documentary_shared_edition_link_is_mechanical')
        if kind == 'rights_document' and (
                decision.get('status') != 'reuse_reviewed'
                or decision.get('basis') not in
                   {'public_domain', 'compatible_license', 'explicit_permission'}
                or decision.get('all_passages_covered') is not True):
            raise ValueError('documentary_shared_rights_scope_not_allowed')
        for key, doc in zip(keys, docs):
            specific = deepcopy(decision)
            if kind == 'edition':
                specific['metadata']['link'] = doc['url']
            evidence = deepcopy(review)
            evidence['evidence_urls'] = list(dict.fromkeys(review['evidence_urls'] + [doc['url']]))
            yield {'task_sha256': key, 'review': evidence, 'decision': specific}


def expand_reply(plan, plan_sha, reply, reply_sha):
    """Assemble immutable identity fields mechanically from the trusted plan.

    The reviewer supplies only explicit documentary findings, not repeated
    document/receipt identities or cryptographic digests of new editions.
    No affirmative flag, source URL, date or rights basis is invented here.
    """
    require_digest(plan_sha)
    require_digest(reply_sha)
    fields(reply, {'schema', 'plan_sha256', 'reviews'})
    if (fingerprint(plan) != plan_sha or plan.get('schema') != PLAN
            or reply['schema'] != REPLY or reply['plan_sha256'] != plan_sha
            or not isinstance(reply['reviews'], list) or len(reply['reviews']) > MAX_ENTRIES
            or len(encode(reply).encode('utf-8')) + 1 > MAX_BYTES
            or fingerprint(reply) != reply_sha):
        raise ValueError('documentary_plan_reply_mismatch')
    entries = {}
    for row in _expand_review_rows(plan, reply['reviews']):
        if len(entries) >= MAX_ENTRIES:
            raise ValueError('documentary_plan_entry_limit')
        fields(row, {'task_sha256', 'review', 'decision'})
        key = require_digest(row['task_sha256'])
        task = plan['tasks'].get(key)
        if task is None or task['status'] != 'missing' or key in entries:
            raise ValueError('documentary_reply_outside_plan')
        document = plan['documents'][task['document_sha256']]
        if scope_key(document, task['scope']) != key:
            raise ValueError('documentary_reply_scope_mismatch')
        decision = deepcopy(row['decision'])
        if not isinstance(decision, dict):
            raise ValueError('invalid_documentary_reply_decision')
        if task['scope']['kind'] == 'passage' and 'edition_attestation_sha256' in decision:
            raise ValueError('documentary_reply_edition_reference_is_mechanical')
        entries[key] = {'schema': 'wikidebia-documentary-attestation-1',
                        'document': document, 'scope': task['scope'],
                        'origin_receipt_sha256': task['origin_receipt_sha256'],
                        'review': row['review'], 'decision': decision,
                        'auto_publish': False}
    for entry in entries.values():
        if entry['scope']['kind'] != 'passage':
            continue
        edition_key = scope_key(entry['document'], {'kind': 'edition'})
        if edition_key in entries:
            digest = fingerprint(entries[edition_key])
        else:
            edition = plan['tasks'].get(edition_key)
            if edition is None or edition['status'] != 'attestation_found':
                raise ValueError('documentary_reply_edition_required')
            digest = edition['attestation_sha256s'][0]
        entry['decision']['edition_attestation_sha256'] = digest
    for entry in entries.values():
        validate_attestation(entry)
    return {'schema': BATCH, 'attestations': [entries[key] for key in sorted(entries)]}


def record_planned_reply(registry, plan, plan_sha, reply, reply_sha, *, as_of):
    batch = expand_reply(plan, plan_sha, reply, reply_sha)
    result = record_planned_reviews(registry, plan, plan_sha, batch, fingerprint(batch),
                                    as_of=as_of)
    return {**result, 'reply_sha256': reply_sha}


def record_planned_reviews(registry, plan, plan_sha, batch, batch_sha, *, as_of):
    """Apply explicit reviews for missing scopes, atomically and idempotently.

    The plan digest must come from trusted private preparation. It is a
    scope constraint, not an authentication mechanism. A concurrent review
    cannot be silently overwritten or converted into a second decision.
    """
    require_digest(plan_sha)
    require_digest(batch_sha)
    day = iso_date(as_of)
    fields(plan, {'schema', 'request', 'as_of', 'documents', 'receipts', 'tasks',
                  'attestations', 'auto_publish', 'fresh_documentary_verification'})
    if (plan['schema'] != PLAN or fingerprint(plan) != plan_sha
            or plan['auto_publish'] is not False or plan['fresh_documentary_verification'] is not False
            or iso_date(plan['as_of']) > day):
        raise ValueError('invalid_documentary_review_plan')
    fields(batch, {'schema', 'attestations'})
    rows = batch['attestations']
    if (batch['schema'] != BATCH or not isinstance(rows, list) or len(rows) > MAX_ENTRIES
            or len(encode(batch).encode('utf-8')) + 1 > MAX_BYTES
            or fingerprint(batch) != batch_sha):
        raise ValueError('invalid_documentary_review_batch')
    if registry.db.in_transaction:
        raise ValueError('documentary_requires_clean_transaction')
    store = DocumentaryAttestations(registry)
    registry.db.execute('BEGIN IMMEDIATE')
    with registry.db:
        current = _plan(store, plan['request'], as_of=as_of)
        selected, seen = {}, set()
        for value in rows:
            key = validate_attestation(value)
            digest = fingerprint(value)
            task = plan['tasks'].get(key)
            now = current['tasks'].get(key)
            if (not isinstance(task, dict) or now is None or task['status'] != 'missing'
                    or key in seen or task['scope'] != value['scope']
                    or now['scope'] != value['scope']
                    or task['document_sha256'] != fingerprint(value['document'])
                    or now['document_sha256'] != task['document_sha256']
                    or now['origin_receipt_sha256'] != task['origin_receipt_sha256']
                    or now['receipt_sha256s'] != task['receipt_sha256s']
                    or value['origin_receipt_sha256'] != now['origin_receipt_sha256']):
                raise ValueError('documentary_review_outside_plan')
            seen.add(key)
            found = store._lookup_scope(value['document'], value['scope'], day)
            refs = [r['attestation_sha256'] for r in found['attestations']]
            if refs and refs != [digest]:
                raise ValueError('documentary_plan_stale_review')
            if iso_date(value['review']['reviewed_on']) > day:
                raise ValueError('documentary_plan_future_review')
            selected[key] = value
        # Require passage reviews to name the exact edition in the same
        # batch or an already applicable stored edition. No inferred approval.
        for value in selected.values():
            if value['scope']['kind'] != 'passage':
                continue
            edition_key = scope_key(value['document'], {'kind': 'edition'})
            proposed = selected.get(edition_key)
            if proposed is not None:
                expected = fingerprint(proposed)
            else:
                edition = current['tasks'].get(edition_key)
                expected = (edition['attestation_sha256s'][0] if edition and
                            edition['status'] == 'attestation_found' else None)
            if value['decision']['edition_attestation_sha256'] != expected:
                raise ValueError('documentary_plan_passage_edition_mismatch')
        inserted = 0
        for value in selected.values():
            _, added = store.record_in_transaction(value)
            inserted += int(added)
        after = _plan(store, plan['request'], as_of=as_of)
    return {'plan_sha256': plan_sha, 'batch_sha256': batch_sha, 'attestations': len(rows),
            'inserted': inserted, 'already_present': len(rows) - inserted,
            'remaining_missing_by_kind': summarize(after)['missing_by_kind'],
            'auto_publish': False, 'fresh_documentary_verification': False}
