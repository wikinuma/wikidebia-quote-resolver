"""Exact-address English documentary witnesses for reviewed receipt replay.

Not a generic web provider or new retrieval route. The nine addresses were
previously exercised by bounded HTML probes. Extraction only establishes a
document identity; bilingual decisions, provenance review and rights remain
separate. Raw body and block digests must still match on receipt reuse.
"""
import re
from urllib.parse import parse_qs, unquote, urlsplit

from bs4 import BeautifulSoup

MAX_BYTES = 4_000_000
SCAN = 'Lenin_-_The_State_and_Revolution.pdf'
WS_BASE = 'https://en.wikisource.org/wiki/The_State_and_Revolution_(n._d.)/Chapter_'
WIKISOURCE = {WS_BASE + str(ch): rev for ch, rev in ((3,11985554),(5,11985563),(6,11985566))}
SPGB = 'https://www.worldsocialism.org/spgb/'
SPGB_CAPITAL = SPGB + 'kautsky-on-capitalist-class-1908/'
SPGB_WORKERS = SPGB + 'kautsky-on-working-class-1908/'
SPGB_SERIAL = SPGB + 'socialist-standard/1900s/1908/no-50-october-1908/the-capitalist-class-by-karl-kautsky-continued-2/'
WL_BASE = 'https://archive.workersliberty.org/'
WL_MAG = WL_BASE + 'wlmags/solid/kautsky.htm'
WL_BOOK = WL_BASE + 'publications/solidarity/kautsky.htm'
SP_TROTSKY = 'https://www.socialistparty.org.uk/articles/100606/25-08-2000/stalinism-and-bolshevism/'
# Page-specific title/author markers, not a claim of legal or editorial approval.
EDITORIAL = {
    SPGB_CAPITAL: ('kautsky', 'capitalist class'),
    SPGB_WORKERS: ('kautsky', 'working class'),
    SPGB_SERIAL: ('kautsky', 'capitalist class'),
    WL_MAG: ('kautsky',),
    WL_BOOK: ('kautsky',),
    SP_TROTSKY: ('trotsky', 'stalinism and bolshevism'),
}
SELECTORS = {
    'www.worldsocialism.org': ('.entry-content', 'article', 'main', 'body'),
    'www.socialistparty.org.uk': ('.td-post-content', '.entry-content', 'article', 'main', 'body'),
    'archive.workersliberty.org': ('body',),
}
CODECS = {'utf8':'utf-8','utf-8':'utf-8','windows-1252':'cp1252','cp1252':'cp1252',
          'iso-8859-1':'iso-8859-1','latin1':'iso-8859-1','latin-1':'iso-8859-1',
          'us-ascii':'ascii','ascii':'ascii'}


def external_provider(url):
    # Literal equality: never accept another path, an API, query, fragment,
    # altered host, port, credentials or encoded alias merely by hostname.
    if not isinstance(url, str):
        return None
    if url in WIKISOURCE:
        return 'wikisource-proofread'
    if url in EDITORIAL:
        return 'editorial-html'
    return None


def codec(label):
    try:
        return CODECS[label.lower().replace('_','-')]
    except KeyError:
        raise ValueError('external_charset_unsupported') from None


def decode_body(body, url):
    if not external_provider(url) or not isinstance(body, bytes) or not 0 < len(body) <= MAX_BYTES:
        raise ValueError('external_body_or_url_invalid')
    labels = re.findall(rb'<meta\b[^>]*\bcharset\s*=\s*["\']?([a-zA-Z0-9_-]+)',body[:16384],re.I)
    encodings = {codec(s.decode('ascii')) for s in labels}
    if body.startswith(b'\xef\xbb\xbf') or url in WIKISOURCE:
        encodings.add('utf-8')
    if len(encodings)>1:
        raise ValueError('external_charset_conflict')
    encoding = next(iter(encodings),'utf-8')
    basis = 'declared' if encodings else 'utf8_default'
    try:
        return body.decode('utf-8-sig' if encoding=='utf-8' else encoding,'strict'),encoding,basis
    except UnicodeDecodeError:
        if not encodings and url in (WL_MAG, WL_BOOK):
            # Match the previously tested legacy pilot. Explicitly identify
            # this deterministic fallback for subsequent provenance review.
            try:
                return body.decode('cp1252','strict'),'cp1252','legacy_fallback_unconfirmed'
            except UnicodeDecodeError:
                pass
        raise ValueError('external_decode_failed') from None


def validate_http(body, url, content_type):
    """Keep the extraction reproducible from cached raw bytes alone."""
    if content_type.split(';',1)[0].strip().lower()!='text/html':
        raise ValueError('external_non_html_response')
    text, _, _ = decode_body(body,url)
    labels = re.findall(r'\bcharset\s*=\s*["\']?([a-zA-Z0-9_-]+)',content_type,re.I)
    for label in labels:
        enc=codec(label)
        try:
            decoded=body.decode('utf-8-sig' if enc=='utf-8' else enc,'strict')
        except UnicodeDecodeError:
            raise ValueError('external_http_charset_conflict') from None
        if decoded!=text:
            raise ValueError('external_http_charset_conflict')


def proofread_root(soup, revision):
    revs={m.get('content','') for m in soup.select('meta[property="mw:revisionId"]')}
    for a in soup.select('#t-permalink a[href]'):
        revs.update(parse_qs(urlsplit(a['href']).query).get('oldid',[]))
    if revs!={str(revision)}:
        raise ValueError('external_revision_unverified')
    roots=soup.select('.mw-parser-output .prp-pages-output')
    if len(roots)!=1:
        raise ValueError('external_transclusion_unverified')
    root=roots[0]
    pages=set()
    markers=root.select('.ws-pagenum, .pagenum')
    if not markers:
        raise ValueError('external_scan_binding_unverified')
    for marker in markers:
        if marker.parent is None or marker.select('.ws-pagenum, .pagenum'):
            raise ValueError('external_scan_binding_unverified')
        attrs=[marker.get(k,'') for k in ('data-page-name','title','href')]
        attrs += [a.get('href','') for a in marker.select('a[href]')]
        names=[unquote(x).replace(' ','_') for x in attrs]
        pattern=r'(?:^|Page:)'+re.escape(SCAN)+r'/([1-9][0-9]*)(?:$|[?#])'
        found={int(m.group(1)) for x in names for m in re.finditer(pattern,x)}
        if len(found)!=1 or not 1<=next(iter(found))<=120:
            raise ValueError('external_scan_binding_unverified')
        if not re.fullmatch(r'(?:\[\d+\]|\d+)?',marker.get_text().replace('\u200b','').strip()):
            raise ValueError('external_unexpected_page_marker_text')
        pages.update(found)
        marker.decompose()
    return root,sorted(pages)


def extract_document(body, url):
    """Return one whitespace-normalized text block, revision and metadata.

    One block deliberately preserves the exact text coordinate system of
    the successful documentary pilots. Do not reuse it as a retrieval index.
    No punctuation, spelling, hyphenation or arbitrary annotation repair.
    """
    text, encoding, basis=decode_body(body,url)
    soup=BeautifulSoup(text,'html.parser')
    revision=WIKISOURCE.get(url)
    meta={'provider':external_provider(url),'encoding':encoding,'encoding_basis':basis,
          'documentary_provenance_review_required':True}
    if revision is not None:
        root,pages=proofread_root(soup,revision)
        meta.update(container_selector='.mw-parser-output .prp-pages-output',
                    scan_file=SCAN,scan_pages_observed=pages,
                    chapter_revision=revision,
                    transcluded_page_revisions_pinned=False)
    else:
        visible=' '.join(soup.get_text(' ',strip=True).lower().split())
        if any(marker not in visible for marker in EDITORIAL[url]):
            raise ValueError('external_edition_markers_missing')
        for selector in SELECTORS[urlsplit(url).hostname]:
            roots=soup.select(selector)
            if len(roots)>1:
                raise ValueError('external_ambiguous_container')
            if roots:
                root=roots[0]
                break
        else:
            raise ValueError('external_container_unverified')
        meta.update(container_selector=selector,container_is_document_body=selector=='body')
    for t in root.select('script,style,noscript,template'):
        if t.parent:
            t.decompose()
    boundaries='p,div,h1,h2,h3,h4,h5,h6,li,blockquote,tr,td,br'
    if revision is None:
        boundaries+=',hr'
    for t in root.select(boundaries):
        t.insert_before('\n')
        t.insert_after('\n')
    normalized=' '.join(root.get_text().split())
    if not normalized or (revision is not None and '\u200b' in normalized):
        raise ValueError('external_text_unverified')
    return [normalized],revision,meta
