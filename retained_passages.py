"""Optional, explicitly authorised cache of exact selected English fragments.

Same private SQLite database, never a generic translation memory. No complete
document, candidate outside the selected ranges, or newly inferred permission
is stored. The caller still has to rebind the French occurrence and revalidate
the current English document before using the cached text in a handoff.
"""
from datetime import datetime, timezone
import json

from alignment_store import encode
from citation_registry import fingerprint, require_digest
from documentary_attestations import DocumentaryAttestations, fields, iso_date
from resolver import sha

TABLE = 'retained_passages_v1'
BATCH = 'wikidebia-retained-passage-batch-1'
MAX_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 50000


def utc_day():
    return datetime.now(timezone.utc).date().isoformat()


def validate_fragments(entry, fragments):
    expected = entry['fragments']
    if not isinstance(fragments, list) or len(fragments) != len(expected):
        raise ValueError('retained_fragment_coverage_mismatch')
    for fragment, original in zip(fragments, expected):
        fields(fragment, {'char_start', 'char_end', 'text_sha256', 'text'})
        text = fragment['text']
        if (not isinstance(text, str) or not text.strip()
                or len(text) != original['char_end'] - original['char_start']
                or sha(text.encode('utf-8')) != original['text_sha256']
                or type(fragment['char_start']) is not int
                or type(fragment['char_end']) is not int
                or {k: v for k, v in fragment.items() if k != 'text'} != original):
            raise ValueError('retained_fragment_identity_mismatch')


class RetainedPassages:
    def __init__(self, registry):
        self.db = registry.db
        if self.db.in_transaction:
            raise ValueError('retained_passages_requires_clean_transaction')
        self.reviews = DocumentaryAttestations(registry)
        with self.db:
            self.db.execute('CREATE TABLE IF NOT EXISTS ' + TABLE +
                            ' (receipt_sha256 TEXT PRIMARY KEY, retention_sha256 TEXT NOT NULL,'
                            ' fragments_sha256 TEXT NOT NULL, fragments TEXT NOT NULL)')

    def permission(self, receipt_sha, *, as_of, transfer=False):
        """Check the sole current explicit retention decision, not wiki rights.

        Initial durable caching is deliberately limited to permissions without
        an expiry date. Time-limited retention would need enforced lifecycle
        and backup deletion; merely refusing reads after expiry is insufficient.
        """
        entry = self.reviews._receipt(receipt_sha)
        scope = {'kind': 'retention', 'receipt_sha256': receipt_sha}
        result = self.reviews._lookup_scope(entry['target']['document'], scope, iso_date(as_of))
        if result['status'] != 'attestation_found':
            return None
        row = result['attestations'][0]
        review, decision = row['entry']['review'], row['entry']['decision']
        if (review['valid_until'] is not None or decision['status'] != 'retention_reviewed'
                or decision['local_storage_allowed'] is not True
                or decision['conditions_satisfied'] is not True
                or (transfer and decision['encrypted_transfer_allowed'] is not True)):
            return None
        return row['attestation_sha256']

    def record_in_transaction(self, row, *, as_of, transfer=False):
        """Insert under caller's transaction, after current permission check."""
        if not self.db.in_transaction:
            raise ValueError('retained_passages_transaction_required')
        fields(row, {'receipt_sha256', 'retention_sha256', 'fragments'})
        receipt = require_digest(row['receipt_sha256'])
        retention = require_digest(row['retention_sha256'])
        if self.permission(receipt, as_of=as_of, transfer=transfer) != retention:
            raise ValueError('retained_passage_permission_required')
        fragments = row['fragments']
        validate_fragments(self.reviews._receipt(receipt), fragments)
        value = (receipt, retention, fingerprint(fragments), encode(fragments))
        prior = self.db.execute(
            'SELECT * FROM ' + TABLE + ' WHERE receipt_sha256=?', (receipt,)).fetchone()
        if prior is not None and tuple(prior) != value:
            raise ValueError('retained_passage_integrity_mismatch')
        cur = self.db.execute('INSERT OR IGNORE INTO ' + TABLE + ' VALUES (?,?,?,?)', value)
        return cur.rowcount

    def record_many(self, batch, expected_sha, *, as_of=None):
        require_digest(expected_sha)
        day = utc_day() if as_of is None else as_of
        iso_date(day)
        fields(batch, {'schema', 'passages'})
        rows = batch['passages']
        if (batch['schema'] != BATCH or not isinstance(rows, list) or len(rows) > MAX_ENTRIES
                or len(encode(batch).encode('utf-8')) > MAX_BYTES
                or fingerprint(batch) != expected_sha):
            raise ValueError('invalid_retained_passage_batch')
        if self.db.in_transaction:
            raise ValueError('retained_passages_requires_clean_transaction')
        self.db.execute('BEGIN IMMEDIATE')
        with self.db:
            seen, inserted = set(), 0
            for row in rows:
                fields(row, {'receipt_sha256', 'retention_sha256', 'fragments'})
                receipt = require_digest(row['receipt_sha256'])
                if receipt in seen:
                    raise ValueError('duplicate_retained_receipt')
                seen.add(receipt)
                inserted += self.record_in_transaction(row, as_of=day)
        return {'batch_sha256': expected_sha, 'passages': len(rows), 'inserted': inserted,
                'already_present': len(rows) - inserted, 'auto_publish': False,
                'fresh_documentary_verification': False}

    def transfer_rows(self, *, limit, as_of):
        """Only text with explicit current transfer permission, in key order."""
        if type(limit) is not int or limit < 0:
            raise ValueError('invalid_retained_transfer_limit')
        rows = []
        for receipt, retention in self.db.execute(
                'SELECT receipt_sha256,retention_sha256 FROM ' + TABLE + ' ORDER BY receipt_sha256'):
            fragments = self.load(receipt, as_of=as_of, transfer=True)
            if fragments is None:
                continue
            if len(rows) >= limit:
                raise ValueError('retained_transfer_entry_limit')
            rows.append({'receipt_sha256': receipt, 'retention_sha256': retention,
                         'fragments': fragments})
        return rows

    def load(self, receipt_sha, *, as_of=None, transfer=False):
        """Read only after current permission and every fragment digest match.

        A cache hit cannot establish that the current source is unchanged.
        Neither a cache miss nor the absence of retention rights is an absence
        of a published translation. Do not put this result in public logs.
        """
        day = utc_day() if as_of is None else as_of
        row = self.db.execute(
            'SELECT retention_sha256,fragments_sha256,fragments FROM ' + TABLE +
            ' WHERE receipt_sha256=?', (require_digest(receipt_sha),)).fetchone()
        if row is None:
            return None
        retention, digest, raw = row
        if self.permission(receipt_sha, as_of=day, transfer=transfer) != retention:
            return None
        fragments = json.loads(raw)
        if encode(fragments) != raw or fingerprint(fragments) != digest:
            raise ValueError('retained_passage_integrity_mismatch')
        validate_fragments(self.reviews._receipt(receipt_sha), fragments)
        return fragments
