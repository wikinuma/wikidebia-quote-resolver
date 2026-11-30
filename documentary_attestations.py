"""Reusable documentary attestations in the existing private receipt database.

No quotation text, new semantic decisions, network access or permission grant.
Only exact document identity is shared; a document may be narrower than an
edition. Never infer identity between URLs, or share page/location fields
between different receipts.
The trusted caller must provide explicitly reviewed attestations and must still
revalidate the French occurrence and English fragments before using them.
"""
from datetime import date
import json
from urllib.parse import urlsplit

from alignment_store import encode
from citation_registry import fingerprint, require_digest
from evidence_audit import document_provider

SCHEMA = 'wikidebia-documentary-attestation-1'
DOCUMENT_FIELDS = {'url', 'revision', 'body_sha256', 'blocks_sha256'}
COMMON_EDITION_FIELDS = {
    'authors', 'article', 'work', 'volume', 'issue', 'publisher', 'place',
    'date', 'link', 'translation_credit',
}
RIGHTS_BASES = {'public_domain', 'compatible_license', 'explicit_permission',
                'reviewed_quotation_exception'}
TABLE = 'documentary_attestations_v1'


def fields(value, expected):
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError('invalid_documentary_attestation_fields')


def nonempty(value, maximum=4000):
    if (not isinstance(value, str) or not value or value.strip() != value
            or len(value) > maximum or any(ord(c) < 32 for c in value)):
        raise ValueError('invalid_documentary_attestation_text')


def iso_date(value):
    if not isinstance(value, str):
        raise ValueError('invalid_documentary_attestation_date')
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError('invalid_documentary_attestation_date')
    return parsed


def https_url(value, *, origin=False):
    nonempty(value, 4000)
    if any(c.isspace() for c in value):
        raise ValueError('invalid_documentary_attestation_url')
    p = urlsplit(value)
    if (p.scheme != 'https' or not p.hostname or p.username is not None
            or p.password is not None or p.port not in (None, 443)):
        raise ValueError('invalid_documentary_attestation_url')
    if origin and (p.path or p.query or p.fragment
                   or value != 'https://' + p.hostname):
        raise ValueError('invalid_documentary_target_origin')


def validate_document(document):
    fields(document, DOCUMENT_FIELDS)
    https_url(document['url'])
    document_provider(document['url'], 'en')
    revision = document['revision']
    if revision is not None and (type(revision) is not int or revision <= 0):
        raise ValueError('invalid_documentary_document_revision')
    for key in ('body_sha256', 'blocks_sha256'):
        require_digest(document[key])


def validate_scope(scope):
    if not isinstance(scope, dict):
        raise ValueError('invalid_documentary_scope')
    kind = scope.get('kind')
    if kind == 'edition':
        fields(scope, {'kind'})
    elif kind in ('passage', 'retention'):
        fields(scope, {'kind', 'receipt_sha256'})
        require_digest(scope['receipt_sha256'])
    elif kind in ('rights_document', 'rights_use'):
        expected = {'kind', 'target_origin', 'target_policy_sha256'}
        if kind == 'rights_use':
            expected |= {'receipt_sha256', 'use_sha256'}
        fields(scope, expected)
        https_url(scope['target_origin'], origin=True)
        require_digest(scope['target_policy_sha256'])
        if kind == 'rights_use':
            require_digest(scope['receipt_sha256'])
            require_digest(scope['use_sha256'])
    else:
        raise ValueError('invalid_documentary_scope')
    return kind


def scope_key(document, scope):
    validate_document(document)
    validate_scope(scope)
    return fingerprint({'document': document, 'scope': scope})


def validate_attestation(value):
    fields(value, {'schema', 'document', 'scope', 'origin_receipt_sha256',
                   'review', 'decision', 'auto_publish'})
    if value['schema'] != SCHEMA or value['auto_publish'] is not False:
        raise ValueError('invalid_documentary_attestation_schema')
    require_digest(value['origin_receipt_sha256'])
    document, scope = value['document'], value['scope']
    key = scope_key(document, scope)
    kind = scope['kind']
    if kind in ('passage', 'rights_use', 'retention') and scope['receipt_sha256'] != value['origin_receipt_sha256']:
        raise ValueError('documentary_use_receipt_mismatch')
    review = value['review']
    fields(review, {'reviewer', 'reviewed_on', 'valid_until',
                    'evidence_urls', 'note'})
    nonempty(review['reviewer'], 120)
    nonempty(review['note'])
    start = iso_date(review['reviewed_on'])
    end = review['valid_until']
    if end is not None and iso_date(end) < start:
        raise ValueError('invalid_documentary_validity_interval')
    urls = review['evidence_urls']
    if not isinstance(urls, list) or not 1 <= len(urls) <= 100:
        raise ValueError('missing_documentary_evidence')
    for url in urls:
        https_url(url)
    if len(set(urls)) != len(urls):
        raise ValueError('duplicate_documentary_evidence')
    decision = value['decision']
    if kind == 'edition':
        fields(decision, {'metadata', 'applies_to_all_passages',
                          'missing_metadata_reviewed', 'translation_credit_reviewed'})
        if any(decision[k] is not True for k in (
                'applies_to_all_passages', 'missing_metadata_reviewed',
                'translation_credit_reviewed')):
            raise ValueError('incomplete_documentary_edition_review')
        metadata = decision['metadata']
        fields(metadata, COMMON_EDITION_FIELDS)
        for item in metadata.values():
            if item is not None:
                nonempty(item)
        if (metadata['link'] != document['url'] or document['url'] not in urls
                or not metadata['authors']
                or not (metadata['work'] or metadata['article'])):
            raise ValueError('documentary_edition_identity_mismatch')
    elif kind == 'passage':
        fields(decision, {'status', 'edition_attestation_sha256', 'page', 'location',
                          'same_work_and_authorship_confirmed',
                          'full_meaning_and_boundaries_confirmed',
                          'passage_metadata_reviewed'})
        if decision['status'] not in ('confirmed', 'denied', 'unresolved'):
            raise ValueError('invalid_documentary_passage_status')
        require_digest(decision['edition_attestation_sha256'])
        for name in ('page', 'location'):
            if decision[name] is not None:
                nonempty(decision[name])
        checks = ('same_work_and_authorship_confirmed',
                  'full_meaning_and_boundaries_confirmed', 'passage_metadata_reviewed')
        if any(type(decision[name]) is not bool for name in checks):
            raise ValueError('invalid_documentary_passage_review')
        if decision['status'] == 'confirmed' and not all(decision[name] for name in checks):
            raise ValueError('incomplete_documentary_passage_review')
        if document['url'] not in urls:
            raise ValueError('documentary_passage_missing_target_evidence')
    elif kind == 'retention':
        fields(decision, {'status', 'basis', 'conditions',
                          'local_storage_allowed', 'encrypted_transfer_allowed',
                          'conditions_satisfied'})
        if (decision['status'] not in ('retention_reviewed', 'denied', 'unresolved')
                or decision['basis'] not in (None, 'public_domain', 'compatible_license', 'explicit_permission')):
            raise ValueError('invalid_documentary_retention_status')
        nonempty(decision['conditions'])
        for name in ('local_storage_allowed', 'encrypted_transfer_allowed', 'conditions_satisfied'):
            if type(decision[name]) is not bool:
                raise ValueError('invalid_documentary_retention_permission')
        if decision['status'] == 'retention_reviewed':
            if (decision['basis'] is None or not decision['local_storage_allowed']
                    or not decision['conditions_satisfied']):
                raise ValueError('incomplete_documentary_retention_review')
        elif decision['local_storage_allowed'] or decision['encrypted_transfer_allowed']:
            raise ValueError('negative_documentary_retention_cannot_grant_permission')
        if decision['encrypted_transfer_allowed'] and not decision['local_storage_allowed']:
            raise ValueError('documentary_retention_transfer_without_storage')
    else:
        fields(decision, {'status', 'basis', 'conditions',
                          'all_passages_covered', 'all_conditions_representable'})
        status, basis = decision['status'], decision['basis']
        if status not in ('reuse_reviewed', 'denied', 'unresolved'):
            raise ValueError('invalid_documentary_rights_status')
        if basis is not None and basis not in RIGHTS_BASES:
            raise ValueError('invalid_documentary_rights_basis')
        nonempty(decision['conditions'])
        if type(decision['all_conditions_representable']) is not bool:
            raise ValueError('invalid_documentary_rights_conditions')
        # A reviewed quotation exception is contextual, never edition-wide.
        if (decision['all_passages_covered'] is not (kind == 'rights_document')
                or (kind == 'rights_document' and basis == 'reviewed_quotation_exception')):
            raise ValueError('documentary_rights_scope_too_broad')
        if status == 'reuse_reviewed' and (
                basis is None or decision['all_conditions_representable'] is not True):
            raise ValueError('incomplete_documentary_rights_review')
    return key


class DocumentaryAttestations:
    """Additive, append-only table in CitationRegistry's WorkLibrary DB.

    No migration or rewriting of prepared_citations_v1. Distinct decisions are
    deliberately not resolved by recency. Transport must validate and carry
    origin receipts as well as all competing attestations.
    """
    def __init__(self, registry):
        self.db = registry.db
        with self.db:
            self.db.execute(
                'CREATE TABLE IF NOT EXISTS ' + TABLE +
                ' (attestation_sha256 TEXT PRIMARY KEY, scope_key TEXT NOT NULL,'
                ' entry TEXT NOT NULL)')
            self.db.execute('CREATE INDEX IF NOT EXISTS documentary_scope_v1 ON '
                            + TABLE + '(scope_key)')

    def _receipt(self, receipt_sha256):
        # Import lazily: the transfer module owns the existing complete receipt
        # validator. This avoids reimplementing its proof checks.
        from registry_transfer import validate_entry
        require_digest(receipt_sha256)
        row = self.db.execute(
            'SELECT source_key,entry FROM prepared_citations_v1 WHERE entry_sha256=?',
            (receipt_sha256,)).fetchone()
        if row is None:
            raise ValueError('documentary_origin_receipt_missing')
        source_key, raw = row
        entry = json.loads(raw)
        if validate_entry(receipt_sha256, entry) != source_key or encode(entry) != raw:
            raise ValueError('documentary_origin_receipt_corrupt')
        return entry

    def _validate_origin(self, value):
        if self._receipt(value['origin_receipt_sha256'])['target']['document'] != value['document']:
            raise ValueError('documentary_origin_document_mismatch')

    def record_in_transaction(self, value):
        """Shared insertion primitive; the caller owns commit and rollback."""
        if not self.db.in_transaction:
            raise ValueError('documentary_transaction_required')
        key = validate_attestation(value)
        self._validate_origin(value)
        digest = fingerprint(value)
        raw = encode(value)
        existing = self.db.execute(
            'SELECT scope_key,entry FROM ' + TABLE + ' WHERE attestation_sha256=?',
            (digest,)).fetchone()
        if existing is not None and tuple(existing) != (key, raw):
            raise ValueError('documentary_attestation_integrity_mismatch')
        cur = self.db.execute('INSERT OR IGNORE INTO ' + TABLE + ' VALUES (?,?,?)',
                              (digest, key, raw))
        # Retention permissions are distinct from publication rights. A
        # conflicting new retention review must invalidate the cached text,
        # atomically with recording that review. Keep all review metadata.
        if value['scope']['kind'] == 'retention' and cur.rowcount:
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                               "AND name='retained_passages_v1'").fetchone():
                self.db.execute(
                    'DELETE FROM retained_passages_v1 WHERE receipt_sha256=? '
                    'AND retention_sha256<>?', (value['origin_receipt_sha256'], digest))
        return digest, cur.rowcount == 1

    def record(self, value):
        if self.db.in_transaction:
            raise ValueError('documentary_requires_clean_transaction')
        self.db.execute('BEGIN IMMEDIATE')
        with self.db:
            digest, _ = self.record_in_transaction(value)
        return digest

    def record_many(self, values, expected_sha):
        """Atomic, explicit recording of privately prepared reviews.

        A trusted review package is the input. Do not interpret a missing
        attestation or a reviewed linguistic receipt as a rights decision.
        """
        require_digest(expected_sha)
        fields(values, {'schema', 'attestations'})
        rows = values['attestations']
        if (values['schema'] != 'wikidebia-documentary-review-batch-1'
                or not isinstance(rows, list) or len(rows) > 50000
                or fingerprint(values) != expected_sha):
            raise ValueError('invalid_documentary_review_batch')
        if self.db.in_transaction:
            raise ValueError('documentary_requires_clean_transaction')
        self.db.execute('BEGIN IMMEDIATE')
        with self.db:
            keys = set()
            inserted = 0
            for value in rows:
                digest, added = self.record_in_transaction(value)
                if digest in keys:
                    raise ValueError('duplicate_documentary_review_batch_entry')
                keys.add(digest)
                inserted += int(added)
        return {'batch_sha256': expected_sha, 'attestations': len(rows),
                'inserted': inserted, 'already_present': len(rows) - inserted,
                'auto_publish': False, 'fresh_documentary_verification': False}

    def query_many(self, request, expected_sha, *, as_of):
        """Retrieve scoped reviews and their origin receipts, without text.

        Use one transaction and one private registry for the whole Work. This
        is an evidence packet, not an editorial decision or a source audit.
        The consumer must independently rebind it to its fresh candidates.
        """
        require_digest(expected_sha)
        iso_date(as_of)
        fields(request, {'schema', 'target_origin', 'target_policy_sha256', 'items'})
        items = request['items']
        if (request['schema'] != 'wikidebia-documentary-query-1'
                or not isinstance(items, list) or len(items) > 50000
                or fingerprint(request) != expected_sha):
            raise ValueError('invalid_documentary_query')
        validate_scope({'kind': 'rights_document', 'target_origin': request['target_origin'],
                        'target_policy_sha256': request['target_policy_sha256']})
        if self.db.in_transaction:
            raise ValueError('documentary_requires_clean_transaction')
        results, receipts, attestations, seen = [], {}, {}, set()
        self.db.execute('BEGIN')
        with self.db:
            for item in items:
                fields(item, {'id', 'receipt_sha256', 'document', 'use_sha256'})
                nonempty(item['id'], 200)
                if item['id'] in seen:
                    raise ValueError('duplicate_documentary_query_item')
                seen.add(item['id'])
                evidence = self.applicability(item['receipt_sha256'], item['document'],
                    target_origin=request['target_origin'],
                    target_policy_sha256=request['target_policy_sha256'],
                    use_sha256=item['use_sha256'], as_of=as_of)
                # Keep each private attestation only once in a batch. The
                # consumer resolves the references before independent checks.
                for scope in evidence['scopes'].values():
                    refs = []
                    for row in scope['attestations']:
                        key, entry = row['attestation_sha256'], row['entry']
                        if key in attestations and attestations[key] != entry:
                            raise ValueError('documentary_query_attestation_mismatch')
                        attestations[key] = entry
                        refs.append(key)
                        origin = entry['origin_receipt_sha256']
                        if origin not in receipts:
                            receipts[origin] = self._receipt(origin)
                    scope['attestation_sha256s'] = refs
                    del scope['attestations']
                results.append({'id': item['id'], 'applicability': evidence})
        return {'schema': 'wikidebia-documentary-query-result-1',
                'request_sha256': expected_sha, 'as_of': as_of,
                'rows': results, 'origin_receipts': receipts,
                'attestations': attestations,
                'auto_publish': False, 'fresh_documentary_verification': False}

    def _validated_row(self, digest, key, raw):
        value = json.loads(raw)
        if (validate_attestation(value) != key or fingerprint(value) != digest
                or encode(value) != raw):
            raise ValueError('documentary_attestation_integrity_mismatch')
        self._validate_origin(value)
        return {'attestation_sha256': digest, 'entry': value}

    def transfer_rows(self, *, limit):
        """Canonical full export, preserving competing and negative decisions."""
        if type(limit) is not int or limit < 0:
            raise ValueError('invalid_documentary_transfer_limit')
        rows = []
        for digest, key, raw in self.db.execute(
                'SELECT attestation_sha256,scope_key,entry FROM ' + TABLE +
                ' ORDER BY attestation_sha256'):
            if len(rows) >= limit:
                raise ValueError('documentary_transfer_entry_limit')
            rows.append(self._validated_row(digest, key, raw))
        return rows

    def _lookup_scope(self, document, scope, as_of):
        key = scope_key(document, scope)
        records = []
        for digest, raw in self.db.execute(
                'SELECT attestation_sha256,entry FROM ' + TABLE +
                ' WHERE scope_key=? ORDER BY attestation_sha256', (key,)):
            records.append(self._validated_row(digest, key, raw))
        if not records:
            return {'status': 'missing', 'attestations': []}
        if len(records) != 1:
            return {'status': 'competing_attestations', 'attestations': records}
        review = records[0]['entry']['review']
        if as_of < iso_date(review['reviewed_on']):
            status = 'not_yet_valid'
        elif review['valid_until'] is not None and as_of > iso_date(review['valid_until']):
            status = 'expired'
        else:
            status = 'attestation_found'
        return {'status': status, 'attestations': records}

    def lookup(self, receipt_sha256, document, *, target_origin,
               target_policy_sha256, use_sha256, as_of):
        """Return separately scoped evidence, never a publication decision.

        The caller supplies the exact document identity, target policy and
        digest of the contextual use. All scopes must be considered together;
        e.g. a contrary use-specific decision cannot be silently ignored in
        favour of a broader decision. No fallback to older competing records.
        """
        validate_document(document)
        if self._receipt(receipt_sha256)['target']['document'] != document:
            raise ValueError('documentary_lookup_document_mismatch')
        as_of = iso_date(as_of)
        rights_scope = {'target_origin': target_origin,
                        'target_policy_sha256': target_policy_sha256}
        edition = self._lookup_scope(document, {'kind': 'edition'}, as_of)
        rights_document = self._lookup_scope(
            document, {'kind': 'rights_document', **rights_scope}, as_of)
        rights_use = self._lookup_scope(
            document, {'kind': 'rights_use', **rights_scope,
                       'receipt_sha256': receipt_sha256, 'use_sha256': use_sha256}, as_of)
        passage = self._lookup_scope(
            document, {'kind': 'passage', 'receipt_sha256': receipt_sha256}, as_of)
        return {'edition': edition, 'passage': passage, 'rights_document': rights_document,
                'rights_use': rights_use, 'auto_publish': False,
                'fresh_documentary_verification': False}

    def applicability(self, receipt_sha256, document, *, target_origin,
                      target_policy_sha256, use_sha256, as_of):
        """Identify reusable reviews without writing or certifying a citation.

        A passage review remains bound to its original linguistic receipt and
        to the exact edition attestation it reviewed. The caller must supply
        a freshly revalidated receipt, the actual target policy and context.
        No result grants rights or skips the independent publication gates.
        """
        scopes = self.lookup(receipt_sha256, document, target_origin=target_origin,
                             target_policy_sha256=target_policy_sha256,
                             use_sha256=use_sha256, as_of=as_of)
        reasons = []
        selected = {}
        for kind in ('edition', 'passage', 'rights_document', 'rights_use'):
            row = scopes[kind]
            status = row['status']
            if status == 'missing' and kind.startswith('rights_'):
                continue
            if status != 'attestation_found':
                reasons.append(kind + ':' + status)
                continue
            attestation = row['attestations'][0]
            decision = attestation['entry']['decision']
            if kind == 'passage' and decision['status'] != 'confirmed':
                reasons.append(kind + ':' + decision['status'])
            elif kind.startswith('rights_') and decision['status'] != 'reuse_reviewed':
                reasons.append(kind + ':' + decision['status'])
            else:
                selected[kind] = attestation
        if not any(k in selected for k in ('rights_document', 'rights_use')):
            reasons.append('applicable_rights_missing')
        if 'edition' in selected and 'passage' in selected:
            if (selected['passage']['entry']['decision']['edition_attestation_sha256']
                    != selected['edition']['attestation_sha256']):
                reasons.append('passage:edition_attestation_mismatch')
            metadata = selected['edition']['entry']['decision']['metadata']
            credit = metadata['translation_credit']
            # No new MediaWiki field and no invented credit. The reviewed
            # edition may already represent the complete credit in an
            # existing bibliographic field; otherwise leave it pending.
            if credit is not None and not any(
                    credit in (metadata[name] or '')
                    for name in ('authors', 'article', 'work', 'publisher')):
                reasons.append('edition:translation_credit_not_represented')
        # Mechanical bibliographic projection only. The quotation itself
        # must still be reconstructed from the freshly verified fragments.
        projected = None
        if not reasons:
            projected = dict(selected['edition']['entry']['decision']['metadata'])
            del projected['translation_credit']
            passage = selected['passage']['entry']['decision']
            projected.update(page=passage['page'], location=passage['location'])
        return {'schema': 'wikidebia-documentary-applicability-1',
                'receipt_sha256': receipt_sha256, 'document': document,
                'target_origin': target_origin, 'target_policy_sha256': target_policy_sha256,
                'use_sha256': use_sha256, 'as_of': as_of,
                'status': 'reviews_available' if not reasons else 'documentary_review_required',
                'reasons': reasons,
                'scopes': {kind: scopes[kind] for kind in
                           ('edition', 'passage', 'rights_document', 'rights_use')},
                'projected_metadata': projected,
                'auto_publish': False, 'fresh_documentary_verification': False}
