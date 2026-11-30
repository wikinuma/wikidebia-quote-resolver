"""Metadata-only, append-only prepared correspondence index in the receipt DB.

A correspondence is not a receipt, a rights decision, or a publication proof.
The frozen source key is recomputed by the ordinary source binding path.
Known correspondences suppress new retrieval; only selected exact spans may
be mechanically reconstructed, with the existing document identity checks.
"""
import json
from urllib.parse import urlsplit

from alignment import text_and_starts
from alignment_store import encode
from citation_registry import check_target, fingerprint, require_digest
from resolver import sha

INDEX = 'wikidebia-published-campaign-reuse-index-1'
DISPOSITIONS = {'staged_compatible', 'staged_external', 'located_pending', 'unresolved'}
REQUIRED = {'case_id', 'source_key', 'citation_ref', 'wiki_title', 'cohort',
            'route', 'disposition', 'evidence', 'rights', 'auto_publish',
            'receipt_sha256', 'staging_report'}
OPTIONAL = {'previous_plan', 'mia_url', 'target_url', 'locator', 'fingerprints',
            'alignment_review', 'source_markers', 'editorial_rendering', 'note',
            'prior_plan_checked', 'prior_plan_records', 'prior_plan_status',
            'prior_selected_evidence', 'documentary_history'}
MAX_ROWS = 50000
MAX_ROW_BYTES = 256 * 1024


def metadata(value, depth=0):
    # This index is not a generic quotation storage or transport. Preserve
    # bounded editorial metadata, but never admit a quotation/document body.
    if depth > 16:
        raise ValueError('correspondence_metadata_depth')
    if isinstance(value, dict):
        for key, v in value.items():
            if key in {'text', 'quote', 'quotation', 'body', 'html', 'raw',
                       'english_text', 'source_text', 'normalized_text',
                       'fragments_text', 'published_passage', 'raw_text'}:
                raise ValueError('correspondence_text_not_permitted')
            if key == 'rendered_text' and (not isinstance(v, str) or len(v) > 256):
                raise ValueError('correspondence_editorial_text_limit')
            metadata(v, depth+1)
    elif isinstance(value, list):
        for v in value:
            metadata(v, depth+1)
    elif isinstance(value, str):
        if len(value) > 8192:
            raise ValueError('correspondence_metadata_string_limit')
    elif value is not None and type(value) not in (bool, int):
        raise ValueError('correspondence_metadata_type')


def validate_entry(entry):
    if (not isinstance(entry, dict) or not REQUIRED <= entry.keys()
            or not entry.keys() <= REQUIRED | OPTIONAL
            or entry['disposition'] not in DISPOSITIONS
            or entry['rights'] != 'unreviewed' or entry['auto_publish'] is not False):
        raise ValueError('invalid_correspondence_entry')
    for k in ('case_id', 'wiki_title', 'cohort', 'route'):
        if not isinstance(entry[k], str) or not entry[k].strip() or len(entry[k]) > 1024:
            raise ValueError('invalid_correspondence_label')
    require_digest(entry['source_key'])
    ref = entry['citation_ref']
    if (not isinstance(ref, dict) or set(ref) !=
            {'revision', 'template_index', 'template_sha256', 'quote_sha256'}
            or type(ref['revision']) is not int or ref['revision'] < 1
            or type(ref['template_index']) is not int or ref['template_index'] < 0):
        raise ValueError('invalid_correspondence_reference')
    require_digest(ref['template_sha256'])
    require_digest(ref['quote_sha256'])
    if entry['disposition'].startswith('staged_'):
        require_digest(entry['receipt_sha256'])
    elif entry['receipt_sha256'] is not None:
        raise ValueError('correspondence_is_not_receipt')
    url = entry.get('target_url')
    if url is not None:
        if not isinstance(url, str) or any(c.isspace() for c in url):
            raise ValueError('invalid_correspondence_target_url')
        p = urlsplit(url)
        if (p.scheme != 'https' or not p.hostname or p.username is not None
                or p.password is not None or p.port not in (None, 443)
                or not p.path or p.path == '/'):
            raise ValueError('invalid_correspondence_target_url')
    elif entry['disposition'] != 'unresolved':
        raise ValueError('correspondence_missing_selected_target')
    if len(encode(entry).encode()) > MAX_ROW_BYTES:
        raise ValueError('correspondence_row_limit')
    metadata(entry)
    return fingerprint(entry)


def validate_rows(rows, limit=MAX_ROWS):
    if not isinstance(rows, list) or len(rows) > limit:
        raise ValueError('invalid_correspondence_transfer_rows')
    keys = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'entry_sha256', 'entry'}:
            raise ValueError('invalid_correspondence_transfer_row')
        key = require_digest(row['entry_sha256'])
        if validate_entry(row['entry']) != key:
            raise ValueError('correspondence_digest_mismatch')
        keys.append(key)
    if keys != sorted(set(keys)):
        raise ValueError('noncanonical_correspondence_rows')
    return rows


def index_rows(index, expected_sha):
    if (fingerprint(index) != require_digest(expected_sha) or not isinstance(index, dict)
            or index.get('schema') != INDEX or not isinstance(index.get('entries'), list)):
        raise ValueError('invalid_correspondence_index')
    require_digest(index.get('inventory_sha256'))
    rows = []
    cases = set()
    for entry in index['entries']:
        key = validate_entry(entry)
        if entry['case_id'] in cases:
            raise ValueError('duplicate_correspondence_case')
        cases.add(entry['case_id'])
        rows.append({'entry_sha256': key, 'entry': entry})
    return validate_rows(sorted(rows, key=lambda row: row['entry_sha256']))


class PreparedCorrespondences:
    def __init__(self, registry):
        self.db = registry.db
        with self.db:
            self.db.execute('CREATE TABLE IF NOT EXISTS prepared_correspondences_v1 '
                            '(entry_sha256 TEXT PRIMARY KEY, source_key TEXT NOT NULL, entry TEXT NOT NULL)')
            self.db.execute('CREATE INDEX IF NOT EXISTS prepared_correspondences_source_v1 '
                            'ON prepared_correspondences_v1(source_key)')

    def record_in_transaction(self, rows):
        inserted = 0
        for row in validate_rows(rows):
            key, entry = row['entry_sha256'], row['entry']
            expected = (entry['source_key'], encode(entry))
            old = self.db.execute('SELECT source_key,entry FROM prepared_correspondences_v1 '
                                  'WHERE entry_sha256=?', (key,)).fetchone()
            if old is not None:
                if tuple(old) != expected:
                    raise ValueError('correspondence_existing_entry_mismatch')
                continue
            self.db.execute('INSERT INTO prepared_correspondences_v1 VALUES (?,?,?)',
                            (key, *expected))
            inserted += 1
        return inserted

    def record_index(self, index, expected_sha):
        rows = index_rows(index, expected_sha)
        if self.db.in_transaction:
            raise ValueError('correspondence_requires_clean_transaction')
        self.db.execute('BEGIN IMMEDIATE')
        with self.db:
            inserted = self.record_in_transaction(rows)
        return {'correspondences': len(rows), 'correspondences_inserted': inserted,
                'correspondences_already_present': len(rows)-inserted,
                'rights': 'unreviewed', 'auto_publish': False}

    def transfer_rows(self, limit=MAX_ROWS):
        rows = []
        for key, source, raw in self.db.execute(
                'SELECT entry_sha256,source_key,entry FROM prepared_correspondences_v1 ORDER BY entry_sha256'):
            entry = json.loads(raw)
            if entry['source_key'] != source or encode(entry) != raw:
                raise ValueError('correspondence_registry_integrity_mismatch')
            rows.append({'entry_sha256': key, 'entry': entry})
            if len(rows) > limit:
                raise ValueError('correspondence_transfer_limit')
        return validate_rows(rows, limit)

    def lookup(self, case):
        rows = []
        for key, source, raw in self.db.execute(
                'SELECT entry_sha256,source_key,entry FROM prepared_correspondences_v1 '
                'WHERE source_key=? ORDER BY entry_sha256', (case['source_key'],)):
            entry = json.loads(raw)
            if (source != entry['source_key'] or encode(entry) != raw
                    or validate_entry(entry) != key):
                raise ValueError('correspondence_registry_integrity_mismatch')
            rows.append({'entry_sha256': key, 'entry': entry})
        if not rows:
            return None
        # Never use a competing source occurrence to choose a winner. A
        # changed revision can be recognised by its stable source key, but
        # it needs explicit rebinding before candidate text is supplied.
        if len(rows) != 1:
            return {'reason': 'prepared_correspondence_conflict', 'matches': len(rows)}
        row = rows[0]
        entry = row['entry']
        if entry['citation_ref'] != case['citation_ref']:
            return {'reason': 'prepared_correspondence_occurrence_changed',
                    'correspondence': row}
        return {'reason': 'prepared_correspondence_pending', 'correspondence': row}


def lookup_known(registry, case, audit):
    db = registry.db
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='prepared_correspondences_v1'").fetchone():
        return None
    found = PreparedCorrespondences(registry).lookup(case)
    if found is None or found['reason'] != 'prepared_correspondence_pending':
        return found
    if audit is None:
        return found
    entry = found['correspondence']['entry']
    # Preserve all unresolved/staged records as explicit reservations.
    # A staged receipt missing from the registry is not a new search miss.
    if (entry['disposition'] != 'located_pending'
            or entry['route'].endswith('_hold')):
        return found
    url = entry['target_url']
    # Reconstruct only one unambiguous set of previously recorded exact
    # parser spans from the selected edition. No approximate matching,
    # expansion, alternative edition lookup, or semantic approval.
    selections = {}
    for history in entry.get('documentary_history', []):
        ev = history.get('evidence', {})
        targets = ev.get('targets') or ([ev['target']] if ev.get('target') else [])
        if (isinstance(targets, list) and targets
                and all(isinstance(t, dict) and isinstance(t.get('document'), dict)
                        and t['document'].get('url') == url for t in targets)):
            selections[fingerprint(targets)] = targets
    if len(selections) != 1:
        return found
    try:
        from evidence_audit import document_provider
        document_provider(url, 'en')
        doc = audit.document(url, 'en')
        text, _ = text_and_starts(doc)
        fragments = []
        end = -1
        total_chars = 0
        for target in next(iter(selections.values())):
            check_target(doc, target)
            lo, hi = target['char_start'], target['char_end']
            if lo < end or hi > len(text) or hi <= lo:
                raise ValueError('prepared_correspondence_span_order')
            total_chars += hi - lo
            if total_chars > 15000:
                raise ValueError('prepared_correspondence_payload_limit')
            passage = text[lo:hi]
            if sha(passage.encode()) != target['text_sha256']:
                raise ValueError('prepared_correspondence_span_changed')
            fragments.append({'target': target, 'text': passage})
            end = hi
        found['reconstructed_fragments'] = fragments
        found['reason'] = 'prepared_correspondence_exact_fragments_pending'
    except (ValueError, KeyError, AttributeError, TypeError):
        found['reason'] = 'prepared_correspondence_documentary_retry'
    return found
