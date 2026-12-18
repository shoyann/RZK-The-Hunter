from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import unicodedata
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

COMPACT_TOOL_FIELDS = ('id', 'name', 'url', 'risk_tier', 'score')
TOOL_OUTPUT_FIELDS = COMPACT_TOOL_FIELDS + (
    'domain', 'category', 'subcategory', 'description', 'tags',
    'risk_flags', 'risk_reasons', 'signals', 'source_line',
)


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError('must be a positive integer') from exc
    if number < 1:
        raise argparse.ArgumentTypeError('must be a positive integer')
    return number


def output_fields(value: str) -> tuple[str, ...]:
    fields = tuple(dict.fromkeys(field.strip() for field in value.split(',')))
    invalid = [field for field in fields if field not in TOOL_OUTPUT_FIELDS]
    if invalid:
        raise argparse.ArgumentTypeError(
            f"unknown or empty fields: {', '.join(repr(field) for field in invalid)}; "
            f"choose from {', '.join(TOOL_OUTPUT_FIELDS)}")
    return fields


def add_json_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--json', action='store_true',
                        help='Output JSON; tool fields default to id,name,url,risk_tier,score')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--fields', type=output_fields, metavar='FIELD,...',
                       help='Select comma-separated tool fields; requires --json')
    group.add_argument('--full', action='store_true',
                       help='Include all tool fields in pretty JSON (legacy detail format); requires --json')


def validate_json_arguments(parser: argparse.ArgumentParser, args) -> None:
    if (args.fields is not None or args.full) and not args.json:
        parser.error('--fields and --full require --json')


def project_tool(tool: dict, fields: tuple[str, ...] | None = None, full: bool = False) -> dict:
    if full:
        return tool
    return {field: tool[field] for field in (fields or COMPACT_TOOL_FIELDS)}


SKIP_TOP = {'📖 Table of Contents', 'Contributing', 'Credits', 'License'}
GUARDED_CATEGORIES = {
    'Data Breach Search Engines', 'Dark Web Search Engines', 'Pastebins',
    'Social Media Tools', 'Major Social Networks',
    'Real-Time Search, Social Media Search, and General Social Media Tools',
    'Username Check', 'People Investigations', 'Email Search / Email Check',
    'Phone Number Research', 'Vehicle / Automobile Research',
    'Domain and IP Research', 'Threat Intelligence', 'Threat Actor Search',
}
RESTRICTED_PATTERNS = [
    r'\bdox(?:bin|xing)?\b', r'password breach', r'credential',
    r'infostealer', r'stealer logs?', r'breach data', r'leak database',
    r'darknet-exposed', r'malware samples?', r'download confirmed malware',
    r'adult content', r'face search', r'facial recognition', r'face recognition', r'by face',
    r'search(?:ing)?.*people.*photo', r'people.*by photo', r'find.*by face',
    r'real[- ]time.*phone', r'live location',
]
CATEGORY_TAGS = {
    'General Search': ['search', 'discovery'], 'Google Dorks Tools': ['search-operators', 'query-building'],
    'Main National Search Engines': ['regional-search', 'search'], 'Meta Search': ['metasearch', 'search'],
    'Privacy Focused Search Engines': ['privacy', 'search'], 'Data Breach Search Engines': ['breach-exposure', 'defensive'],
    'Speciality Search Engines': ['specialized-search'], 'Dark Web Search Engines': ['dark-web', 'high-risk'],
    'Visual Search and Clustering Search Engines': ['visual-search', 'clustering'], 'Similar Sites Search': ['related-sites'],
    'Document and Slides Search': ['documents', 'pdf', 'slides'], 'Threat Actor Search': ['threat-actor', 'cti'],
    'Live Cyber Threat Maps': ['threat-map', 'cti'], 'File Search': ['file-search', 'open-directories'],
    'Pastebins': ['paste-sites', 'high-risk'], 'Code Search': ['code-search', 'repositories'],
    'Major Social Networks': ['social-media'], 'Real-Time Search, Social Media Search, and General Social Media Tools': ['social-media', 'realtime-search'],
    'Social Media Tools': ['social-media'], 'Blog Search': ['blogs', 'search'],
    'Forums and Discussion Boards Search': ['forums', 'communities'], 'Username Check': ['username', 'account-discovery'],
    'People Investigations': ['people', 'public-records', 'pii-sensitive'], 'Email Search / Email Check': ['email', 'pii-sensitive'],
    'Phone Number Research': ['phone', 'pii-sensitive'], 'Vehicle / Automobile Research': ['vehicle', 'public-records'],
    'Expert Search': ['experts', 'people'], 'Company Research': ['company', 'business'],
    'Job Search Resources': ['jobs', 'employment'], 'Q&A Sites': ['qa', 'communities'],
    'Domain and IP Research': ['domain', 'dns', 'ip', 'infrastructure'], 'Keywords Discovery and Research': ['keywords', 'search'],
    'Web History and Website Capture': ['web-archive', 'preservation'], 'Language Tools': ['translation', 'language'],
    'Image Search': ['image', 'reverse-image'], 'Image Analysis': ['image', 'metadata', 'forensics'],
    'Video Search and Other Video Tools': ['video', 'verification'], 'Academic Resources and Grey Literature': ['academic', 'grey-literature'],
    'Geospatial Research and Mapping Tools': ['geospatial', 'maps', 'geolocation'], 'News': ['news', 'media'],
    'News Digest and Discovery Tools': ['news', 'discovery'], 'Fact Checking': ['fact-checking', 'verification'],
    'Data and Statistics': ['data', 'statistics'], 'Web Monitoring': ['monitoring', 'alerts'],
    'Browsers': ['browser', 'opsec'], 'Offline Browsing': ['archiving', 'offline'],
    'VPN Services': ['privacy', 'network'], 'Infographics and Data Visualization': ['visualization', 'reporting'],
    'Social Network Analysis': ['network-analysis', 'graph'], 'Privacy and Encryption Tools': ['privacy', 'encryption', 'opsec'],
    'DNS': ['dns', 'infrastructure'], 'Maritime': ['maritime', 'geospatial'], 'Other Tools': ['misc'],
    'Threat Intelligence': ['cti', 'ioc'], 'Gaming Platforms': ['gaming', 'social-media'],
    'Music Streaming Services': ['music', 'social-media'], 'OSINT Videos': ['training', 'video'],
    'OSINT Blogs': ['training', 'blogs'], 'OSINT RSS Feeds': ['training', 'rss'],
    'Other Resources': ['training', 'resources'], 'Related Awesome Lists': ['resources', 'catalogs'],
}
KEYWORD_TAGS = [
    ('api', r'\bapi\b'), ('cli', r'\bcli\b|command[- ]line'), ('open-source', r'open[- ]source|github\.com|gitlab\.com'),
    ('free', r'\bfree\b|no[- ]signup|no registration|without registration'), ('paid', r'\bpaid\b|premium|subscription|credits?'),
    ('registration', r'registration required|account required|sign[- ]?up'), ('whois', r'\bwhois\b|\brdap\b'),
    ('certificate', r'certificate transparency|ssl|tls|crt\.sh'), ('asn-bgp', r'\basn\b|\bbgp\b'),
    ('exif', r'\bexif\b|metadata'), ('archive', r'archive|wayback|historical'),
    ('reverse-search', r'reverse image|reverse search'), ('malware', r'\bmalware\b|yara'),
    ('cve', r'\bcve\b|vulnerabilit'), ('ioc', r'\bioc\b|indicator of compromise'),
    ('rss', r'\brss\b|feed'), ('mapping', r'\bmap\b|mapping|geograph|satellite'),
]

CHINESE_EXPANSIONS = {
    '域名': 'domain dns whois rdap certificate ip infrastructure',
    '网站': 'website domain web archive search', '证书': 'certificate ssl tls transparency crt',
    '历史': 'history archive wayback historical', '快照': 'archive wayback snapshot capture historical',
    '存档': 'archive wayback historical capture', '用户名': 'username nickname handle social account',
    '账号': 'account username social profile', '社交': 'social media network profile',
    '人物': 'people public records biography', '邮箱': 'email mail breach validation',
    '邮件': 'email mail', '电话': 'phone number', '手机': 'phone mobile number',
    '公司': 'company business registry corporate', '企业': 'company business registry corporate',
    '股权': 'company ownership subsidiaries corporate registry', '法人': 'company registry legal entity corporate',
    '制裁': 'sanctions corporate compliance registry', '法院': 'court legal records filings',
    '裁判': 'court legal filings public records', '专利': 'patent intellectual property academic',
    '商标': 'trademark company brand registry', '图片': 'image reverse image metadata exif',
    '照片': 'image photo reverse metadata exif', '视频': 'video keyframe verification',
    '地理': 'geospatial map geolocation location', '定位': 'geolocation location map',
    '地图': 'map geospatial satellite', '卫星': 'satellite imagery geospatial earth map',
    '航拍': 'aerial satellite imagery map geospatial', '街景': 'street view mapillary geolocation map',
    '阴影': 'sun shadow azimuth geolocation suncalc', '太阳': 'sun shadow azimuth suncalc geolocation',
    '车牌': 'vehicle license plate registration', '车辆': 'vehicle automobile registration',
    '船舶': 'maritime vessel ship ais tracking', '海事': 'maritime vessel ship ais',
    '航空': 'aviation flight aircraft adsb', '航班': 'flight aircraft aviation adsb',
    '二维码': 'qr barcode image analysis forensics', '元数据': 'exif metadata forensics image',
    '取证': 'forensics metadata image analysis verification', '篡改': 'forensics manipulation verification image',
    '新闻': 'news media', '核查': 'fact checking verification', '事实': 'fact checking verification',
    '谣言': 'fact checking verification misinformation', '时间线': 'timeline archive history verification',
    '威胁': 'threat intelligence cti ioc', '漏洞': 'cve vulnerability threat',
    '恶意软件': 'malware threat intelligence', '文档': 'document pdf slides',
    '监控': 'monitoring alerts rss change detection', '代码': 'code search repository github',
    '图谱': 'graph network analysis visualization', '基础设施': 'infrastructure domain ip asn bgp dns',
    '反查': 'reverse lookup search investigation', '开源情报': 'osint intelligence investigation',
}

def clean_heading(raw: str) -> str:
    return re.sub(r'^\[↑\]\([^)]*\)\s*', '', raw).strip()

def parse_readme(text: str, generated_at: str, source_url: str, repository: str, license_name: str = 'CC BY-SA 4.0') -> dict:
    items, current = [], []
    for line_no, line in enumerate(text.splitlines(), 1):
        hm = re.match(r'^(#{2,4})\s+(.+?)\s*$', line)
        if hm:
            level, title = len(hm.group(1)), clean_heading(hm.group(2))
            if level == 2: current = [title]
            elif level == 3: current = current[:1] + [title]
            elif level == 4: current = current[:2] + [title]
            continue
        m = re.match(r'^\s*[*-]\s+\[([^\]]+)\]\(([^)]+)\)(?:\s*-\s*(.*))?\s*$', line)
        vals = None
        if m:
            vals = m.groups()
        else:
            mm = re.match(r'^\s*[*-]\s+\[([^\]]+)\]\s+(https?://\S+)(?:\s+-\s+(.*))?\s*$', line)
            if mm: vals = mm.groups()
        if not vals or not current or current[0] in SKIP_TOP:
            continue
        name, url, desc = vals[0].strip(), vals[1].strip(), (vals[2] or '').strip()
        url = re.sub(r'\s+[\"\'].*$', '', url).strip()
        top, sub = current[0], current[1] if len(current) > 1 else ''
        searchable = f'{name} {desc} {top} {sub} {url}'.lower()
        flags = {
            'pii_sensitive': top in {'People Investigations', 'Email Search / Email Check', 'Phone Number Research', 'Username Check'} or bool(re.search(r'people|email|phone|username|face', searchable)),
            'breach_or_credentials': bool(re.search(r'breach|credential|password|leak|infostealer|stealer log', searchable)),
            'dark_web': top == 'Dark Web Search Engines' or bool(re.search(r'dark web|darknet|\.onion|tor hidden', searchable)),
            'malware': bool(re.search(r'malware|yara|virus|ransomware', searchable)),
            'biometric': bool(re.search(r'face search|facial|reverse face|search.*face', searchable)),
        }
        reasons = [pat for pat in RESTRICTED_PATTERNS if re.search(pat, searchable)]
        risk = 'restricted' if reasons else ('guarded' if top in GUARDED_CATEGORIES or any(flags.values()) else 'low')
        tags = list(CATEGORY_TAGS.get(top, []))
        if sub: tags.append(re.sub(r'[^a-z0-9]+', '-', sub.lower()).strip('-'))
        for tag, pat in KEYWORD_TAGS:
            if re.search(pat, searchable): tags.append(tag)
        tags = sorted(set(filter(None, tags)))
        parsed = urlparse(url if '://' in url else 'https://' + url.lstrip('/'))
        slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-') or 'tool'
        item_id = f"{slug[:60]}-{hashlib.sha1(f'{name}|{url}|{top}|{sub}'.encode()).hexdigest()[:8]}"
        items.append({
            'id': item_id, 'name': name, 'url': url, 'domain': parsed.netloc.lower().removeprefix('www.'),
            'category': top, 'subcategory': sub, 'description': desc, 'tags': tags, 'risk_tier': risk,
            'risk_flags': flags, 'risk_reasons': reasons,
            'signals': {'open_source': 'open-source' in tags, 'free_signal': 'free' in tags, 'paid_signal': 'paid' in tags,
                        'registration_signal': 'registration' in tags, 'api_signal': 'api' in tags, 'cli_signal': 'cli' in tags},
            'source_line': line_no,
        })
    seen, deduped = set(), []
    for item in items:
        key = (item['name'].casefold(), item['url'].casefold(), item['category'], item['subcategory'])
        if key not in seen:
            seen.add(key); deduped.append(item)
    items = deduped
    from collections import Counter
    cc, rc = Counter(i['category'] for i in items), Counter(i['risk_tier'] for i in items)
    order = []
    for i in items:
        if i['category'] not in order: order.append(i['category'])
    return {
        'schema_version': '1.0.0', 'generated_at': generated_at,
        'source': {'name': 'jivoi/awesome-osint', 'repository': repository, 'readme': source_url,
                   'license': license_name, 'retrieved_at': generated_at,
                   'snapshot_sha256': hashlib.sha256(text.encode()).hexdigest()},
        'stats': {'tools': len(items), 'categories': len(cc), 'risk_tiers': dict(sorted(rc.items()))},
        'categories': [{'name': c, 'count': cc[c], 'default_risk': 'guarded' if c in GUARDED_CATEGORIES else 'low'} for c in order],
        'tools': items,
    }

def load_catalog(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding='utf-8'))

FIELD_WEIGHTS = {'name': 8.0, 'category': 6.0, 'description': 3.0, 'tags': 4.0, 'domain': 2.0}
_NON_WORD_RE = re.compile(r'[^a-z0-9\u4e00-\u9fff]+')


def normalize(text: str) -> str:
    if text.isascii():
        return _NON_WORD_RE.sub(' ', text.casefold()).strip()
    text = unicodedata.normalize('NFKD', text.casefold())
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    return _NON_WORD_RE.sub(' ', text).strip()


def expand_query(query: str) -> str:
    extra = [v for k, v in CHINESE_EXPANSIONS.items() if k in query]
    return query + (' ' + ' '.join(extra) if extra else '')


def _tool_fields(tool: dict) -> dict[str, str]:
    return {
        'name': normalize(tool.get('name', '')),
        'category': normalize(tool.get('category', '') + ' ' + tool.get('subcategory', '')),
        'description': normalize(tool.get('description', '')),
        'tags': normalize(' '.join(tool.get('tags', []))),
        'domain': normalize(tool.get('domain', '')),
    }


def build_idf(tools: list[dict]) -> dict[str, float]:
    """Compute BM25-style inverse document frequency weights across a tool catalog."""
    n = len(tools)
    if n == 0:
        return {}
    df: Counter[str] = Counter()
    for tool in tools:
        doc_tokens: set[str] = set()
        for text in _tool_fields(tool).values():
            doc_tokens.update(t for t in text.split() if len(t) > 1)
        for tok in doc_tokens:
            df[tok] += 1
    return {tok: math.log(1.0 + (n - count + 0.5) / (count + 0.5)) for tok, count in df.items()}


def _token_field_match(token: str, field_tokens: list[str], field_token_set: set[str] | None = None) -> float:
    """Word-boundary aware token match; prevents short tokens like 'ip' matching 'wikipedia'."""
    if not field_tokens:
        return 0.0
    if (token in field_token_set) if field_token_set is not None else (token in field_tokens):
        return 1.0
    # Allow stem/prefix matches for meaningful longer tokens (>=4 chars), never mid-word substrings.
    if len(token) >= 4:
        for word in field_tokens:
            if word.startswith(token) or (len(word) >= 4 and token.startswith(word)):
                return 0.65
    return 0.0


def _score_prepared(
    fields: dict[str, str],
    tokenized: dict[str, list[str]],
    token_sets: dict[str, set[str]],
    risk_tier: str | None,
    tokens: list[str],
    phrase_re: re.Pattern | None,
    idf: dict[str, float] | None,
    default_idf: float,
) -> float:
    score = 0.0
    for token in tokens:
        rarity = idf.get(token, default_idf) if idf is not None else 1.0
        for field, text in fields.items():
            match_strength = _token_field_match(token, tokenized[field], token_sets[field])
            if match_strength > 0.0:
                score += FIELD_WEIGHTS[field] * match_strength * rarity
                if text.startswith(token):
                    score += 0.5 * rarity
    if phrase_re is not None:
        if phrase_re.search(fields['name']):
            score += 12.0
        if phrase_re.search(fields['description']):
            score += 5.0
    # Risk preference ranks relevant matches; it must not create a match.
    if score > 0 and risk_tier == 'low':
        score += 0.4
    return score


class CatalogIndex:
    """Single-pass normalized inverted index + BM25 IDF for sub-15ms catalog queries."""

    def __init__(self, tools: list[dict]):
        self.tools = tools
        n = len(tools)
        self._fields: list[dict[str, str]] = []
        self._tokenized: list[dict[str, list[str]]] = []
        self._token_sets: list[dict[str, set[str]]] = []
        self._postings: dict[str, list[int]] = {}
        self._prefix4: dict[str, set[int]] = {}
        df: Counter[str] = Counter()

        for idx, tool in enumerate(tools):
            fields = _tool_fields(tool)
            tokenized = {k: v.split() for k, v in fields.items()}
            token_sets = {k: set(v) for k, v in tokenized.items()}
            self._fields.append(fields)
            self._tokenized.append(tokenized)
            self._token_sets.append(token_sets)
            doc_tokens: set[str] = set()
            for tset in token_sets.values():
                for tok in tset:
                    if len(tok) > 1:
                        doc_tokens.add(tok)
            for tok in doc_tokens:
                df[tok] += 1
                self._postings.setdefault(tok, []).append(idx)
                if len(tok) >= 4:
                    self._prefix4.setdefault(tok[:4], set()).add(idx)

        self.idf = {tok: math.log(1.0 + (n - count + 0.5) / (count + 0.5)) for tok, count in df.items()}
        self._default_idf = max(self.idf.values()) if self.idf else 1.0

    def query_scores(self, query: str, allowed: set[int] | None = None) -> list[tuple[float, int]]:
        q = normalize(expand_query(query))
        tokens = list(dict.fromkeys(t for t in q.split() if len(t) > 1))
        if not tokens:
            return []
        cand_ids: set[int] = set()
        for tok in tokens:
            if tok in self._postings:
                cand_ids.update(self._postings[tok])
            if len(tok) >= 4 and tok[:4] in self._prefix4:
                cand_ids.update(self._prefix4[tok[:4]])
        if allowed is not None:
            cand_ids &= allowed
        if not cand_ids:
            return []
        phrase = normalize(query)
        phrase_re = re.compile(rf'(?<!\w){re.escape(phrase)}(?!\w)') if phrase else None
        out = []
        for idx in cand_ids:
            score = _score_prepared(
                self._fields[idx], self._tokenized[idx], self._token_sets[idx],
                self.tools[idx].get('risk_tier'), tokens, phrase_re, self.idf, self._default_idf,
            )
            if score > 0:
                out.append((score, idx))
        return out


def score_tool(tool: dict, query: str, idf: dict[str, float] | None = None) -> float:
    q = normalize(expand_query(query))
    tokens = list(dict.fromkeys(t for t in q.split() if len(t) > 1))
    if not tokens:
        return 0.0
    fields = _tool_fields(tool)
    tokenized = {k: v.split() for k, v in fields.items()}
    token_sets = {k: set(v) for k, v in tokenized.items()}
    phrase = normalize(query)
    phrase_re = re.compile(rf'(?<!\w){re.escape(phrase)}(?!\w)') if phrase else None
    default_idf = max(idf.values()) if idf else 1.0
    return _score_prepared(
        fields, tokenized, token_sets, tool.get('risk_tier'), tokens, phrase_re, idf, default_idf
    )
