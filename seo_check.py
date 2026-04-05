#!/usr/bin/env python
import argparse
import html
import re
import sys
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from hashlib import sha1
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse, urldefrag

import requests
from bs4 import BeautifulSoup
from urllib import robotparser

from internal_links import analyze_internal_links


USER_AGENT_DEFAULT = "TechSEOChecker/1.0 (+https://local)"
REQUEST_TIMEOUT = 15


@dataclass
class PageData:
    url: str
    status: int
    final_url: str
    redirect_chain: List[str] = field(default_factory=list)
    title: Optional[str] = None
    meta_description: Optional[str] = None
    h1_count: int = 0
    word_count: int = 0
    first_paragraph: Optional[str] = None
    canonicals: List[str] = field(default_factory=list)
    hreflangs: List[str] = field(default_factory=list)
    images: int = 0
    images_with_alt: int = 0
    images_lazy: int = 0
    images_modern: int = 0
    internal_links: Set[str] = field(default_factory=set)
    external_links: Set[str] = field(default_factory=set)
    has_table: bool = False
    jsonld_types: Set[str] = field(default_factory=set)
    has_author: bool = False
    has_date: bool = False
    noindex: bool = False
    nofollow: bool = False
    x_robots: Optional[str] = None
    text_hash: Optional[str] = None
    simhash: Optional[int] = None


@dataclass
class SiteData:
    pages: Dict[str, PageData] = field(default_factory=dict)
    broken_links: Dict[str, int] = field(default_factory=dict)
    redirect_chains: Dict[str, List[str]] = field(default_factory=dict)
    http_to_https_ok: Optional[bool] = None
    https_ok: Optional[bool] = None
    robots_ok: Optional[bool] = None
    robots_blocks: List[str] = field(default_factory=list)
    sitemap_urls: Set[str] = field(default_factory=set)
    sitemap_ok: Optional[bool] = None
    sitemap_in_robots: Optional[bool] = None
    cdn_detected: Optional[bool] = None
    compression: Optional[str] = None
    cache_control: Optional[str] = None
    www_nonwww_issue: Optional[bool] = None
    trailing_slash_issue: Optional[bool] = None
    canonical_issues: Dict[str, str] = field(default_factory=dict)
    canonical_duplicates: Dict[str, List[str]] = field(default_factory=dict)
    param_stats: Dict[str, int] = field(default_factory=dict)
    param_urls: List[str] = field(default_factory=list)
    psi_results: Dict[str, Dict[str, Optional[float]]] = field(default_factory=dict)
    psi_issues: List[str] = field(default_factory=list)
    canonical_status_issues: Dict[str, str] = field(default_factory=dict)
    canonical_mismatch: Dict[str, str] = field(default_factory=dict)
    hreflang_issues: List[str] = field(default_factory=list)
    robots_parser_used: Optional[str] = None
    url_structure_issues: List[str] = field(default_factory=list)
    duplicate_content: List[str] = field(default_factory=list)
    near_duplicate_content: List[str] = field(default_factory=list)
    noindex_pages: List[str] = field(default_factory=list)
    nofollow_pages: List[str] = field(default_factory=list)
    internal_link_report: Dict[str, List[str]] = field(default_factory=dict)


def normalize_url(url: str) -> str:
    url = urldefrag(url)[0]
    if url.endswith("/") and urlparse(url).path != "/":
        url = url[:-1]
    return url


def is_internal(url: str, root_host: str) -> bool:
    try:
        return urlparse(url).hostname == root_host
    except Exception:
        return False


def get_text_first_paragraph(soup: BeautifulSoup) -> Optional[str]:
    p = soup.find("p")
    if not p:
        return None
    text = p.get_text(" ", strip=True)
    return text or None


def extract_jsonld_types(soup: BeautifulSoup) -> Set[str]:
    types = set()
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = script.string
            if not data:
                continue
            # very lightweight parse without json for robustness
            for m in re.finditer(r'"@type"\s*:\s*"([^"]+)"', data):
                types.add(m.group(1))
        except Exception:
            continue
    return types


def detect_author_date(soup: BeautifulSoup) -> Tuple[bool, bool]:
    has_author = False
    has_date = False

    if soup.find(attrs={"rel": re.compile(r"author", re.I)}):
        has_author = True
    if soup.find("meta", attrs={"name": re.compile(r"author", re.I)}):
        has_author = True
    if soup.find("meta", attrs={"property": re.compile(r"author", re.I)}):
        has_author = True

    if soup.find("time", attrs={"datetime": True}):
        has_date = True
    if soup.find("meta", attrs={"property": re.compile(r"(published_time|modified_time|updated)", re.I)}):
        has_date = True
    if soup.find("meta", attrs={"name": re.compile(r"date", re.I)}):
        has_date = True

    return has_author, has_date


def parse_images(soup: BeautifulSoup) -> Tuple[int, int, int, int]:
    images = soup.find_all("img")
    total = len(images)
    with_alt = 0
    lazy = 0
    modern = 0
    for img in images:
        alt = img.get("alt")
        if alt and alt.strip():
            with_alt += 1
        loading = img.get("loading")
        if loading and loading.lower() == "lazy":
            lazy += 1
        src = (img.get("src") or "") + " " + (img.get("srcset") or "")
        if re.search(r"\.(webp|avif)\b", src, re.I):
            modern += 1
    return total, with_alt, lazy, modern


def resolve_base_url(domain: str) -> str:
    if domain.startswith("http://") or domain.startswith("https://"):
        return domain.rstrip("/")
    return "https://" + domain.strip("/")


def fetch(url: str, session: requests.Session) -> requests.Response:
    return session.get(url, allow_redirects=True, timeout=REQUEST_TIMEOUT)


def parse_x_robots(header_val: Optional[str]) -> Tuple[bool, bool]:
    if not header_val:
        return False, False
    val = header_val.lower()
    return ("noindex" in val), ("nofollow" in val)


def parse_meta_robots(soup: BeautifulSoup) -> Tuple[bool, bool]:
    noindex = False
    nofollow = False
    for meta in soup.find_all("meta", attrs={"name": re.compile(r"robots", re.I)}):
        content = (meta.get("content") or "").lower()
        if "noindex" in content:
            noindex = True
        if "nofollow" in content:
            nofollow = True
    return noindex, nofollow


def normalize_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text.strip().lower())
    return text


def compute_simhash(text: str, bits: int = 64) -> int:
    # Simple simhash based on word features
    if not text:
        return 0
    tokens = re.findall(r"\w+", text.lower())
    if not tokens:
        return 0
    weights = Counter(tokens)
    v = [0] * bits
    for token, weight in weights.items():
        h = int(sha1(token.encode("utf-8")).hexdigest(), 16)
        for i in range(bits):
            bit = (h >> i) & 1
            v[i] += weight if bit else -weight
    sim = 0
    for i in range(bits):
        if v[i] > 0:
            sim |= 1 << i
    return sim


def hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def is_valid_hreflang(code: str) -> bool:
    # Basic BCP47-ish validation: language or language-REGION
    return re.match(r"^[a-zA-Z]{2,3}(-[a-zA-Z]{2})?$", code) is not None


def parse_robots_strict(text: str) -> Tuple[Dict[str, List[Tuple[str, str]]], List[str]]:
    groups: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    sitemaps: List[str] = []
    current_agents: List[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if ":" not in line:
            continue
        field, value = line.split(":", 1)
        field = field.strip().lower()
        value = value.strip()
        if field == "user-agent":
            ua = value.lower()
            current_agents = [ua]
            if ua not in groups:
                groups[ua] = []
        elif field in ("disallow", "allow") and current_agents:
            for ua in current_agents:
                groups[ua].append((field, value))
        elif field == "sitemap":
            sitemaps.append(value)
    return groups, sitemaps


def robots_can_fetch_strict(groups: Dict[str, List[Tuple[str, str]]], ua: str, url_path: str) -> bool:
    ua = ua.lower()
    rules = groups.get(ua) or groups.get("*") or []
    if not rules:
        return True
    # Longest match wins; if equal length, Allow wins
    best = None
    for rule_type, path in rules:
        if path == "" and rule_type == "disallow":
            continue
        if url_path.startswith(path):
            length = len(path)
            if best is None or length > best[0] or (length == best[0] and rule_type == "allow"):
                best = (length, rule_type)
    if best is None:
        return True
    return best[1] == "allow"


def run_pagespeed(
    session: requests.Session,
    url: str,
    api_key: Optional[str],
    strategy: str,
    categories: List[str],
) -> Optional[Dict[str, Optional[float]]]:
    endpoint = "https://pagespeedonline.googleapis.com/pagespeedonline/v5/runPagespeed"
    params = {"url": url, "strategy": strategy}
    if api_key:
        params["key"] = api_key
    for c in categories:
        params.setdefault("category", [])
        params["category"].append(c)
    try:
        r = session.get(endpoint, params=params, timeout=REQUEST_TIMEOUT)
        if r.status_code >= 400:
            return None
        data = r.json()
    except Exception:
        return None

    audits = (data.get("lighthouseResult") or {}).get("audits") or {}
    lcp = audits.get("largest-contentful-paint", {}).get("numericValue")
    cls = audits.get("cumulative-layout-shift", {}).get("numericValue")
    inp = audits.get("interaction-to-next-paint", {}).get("numericValue")

    return {
        "lcp_ms": lcp,
        "cls": cls,
        "inp_ms": inp,
    }


def crawl_site(
    root_url: str,
    max_pages: int,
    keyword: Optional[str],
    psi_key: Optional[str],
    psi_strategy: str,
    psi_max_pages: int,
) -> SiteData:
    site = SiteData()
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT_DEFAULT})

    root_url = resolve_base_url(root_url)
    root_host = urlparse(root_url).hostname
    if not root_host:
        raise ValueError("Invalid domain")

    # HTTPS and HTTP redirect check
    https_url = "https://" + root_host + "/"
    http_url = "http://" + root_host + "/"
    try:
        r_https = fetch(https_url, session)
        site.https_ok = r_https.status_code < 400
    except Exception:
        site.https_ok = False

    try:
        r_http = fetch(http_url, session)
        site.http_to_https_ok = r_http.url.startswith("https://")
    except Exception:
        site.http_to_https_ok = False

    # Robots
    robots_url = urljoin(root_url + "/", "robots.txt")
    rp = robotparser.RobotFileParser()
    robots_groups = None
    try:
        r_robots = fetch(robots_url, session)
        site.robots_ok = r_robots.status_code == 200
        if site.robots_ok:
            rp.parse(r_robots.text.splitlines())
            robots_groups, robots_sitemaps = parse_robots_strict(r_robots.text)
            site.robots_parser_used = "strict"
            # check if root blocked for both '*' and our UA
            if not rp.can_fetch("*", root_url) or not rp.can_fetch(USER_AGENT_DEFAULT, root_url):
                site.robots_blocks.append(root_url)
    except Exception:
        site.robots_ok = False

    # Sitemap discovery
    sitemap_candidates = set()
    if site.robots_ok:
        if robots_groups is not None:
            for sm in robots_sitemaps:
                sitemap_candidates.add(sm)
        else:
            for line in r_robots.text.splitlines():
                if line.lower().startswith("sitemap:"):
                    sitemap_candidates.add(line.split(":", 1)[1].strip())
        site.sitemap_in_robots = len(sitemap_candidates) > 0

    sitemap_candidates.add(urljoin(root_url + "/", "sitemap.xml"))

    for sm in sitemap_candidates:
        try:
            r_sm = fetch(sm, session)
            if r_sm.status_code == 200 and "<urlset" in r_sm.text.lower():
                site.sitemap_ok = True
                for m in re.finditer(r"<loc>\s*([^<]+)\s*</loc>", r_sm.text, re.I):
                    loc = m.group(1).strip()
                    if is_internal(loc, root_host):
                        site.sitemap_urls.add(normalize_url(loc))
        except Exception:
            continue

    if site.sitemap_ok is None:
        site.sitemap_ok = False

    # Crawl
    queue = deque([normalize_url(root_url)])
    seen = set()

    while queue and len(seen) < max_pages:
        url = queue.popleft()
        if url in seen:
            continue
        seen.add(url)
        try:
            resp = fetch(url, session)
        except Exception:
            site.broken_links[url] = 0
            continue

        chain = [h.headers.get("Location", "") for h in resp.history if h.is_redirect]
        if len(resp.history) > 1:
            site.redirect_chains[url] = [h.url for h in resp.history] + [resp.url]

        if resp.status_code >= 400:
            site.broken_links[url] = resp.status_code
            continue

        if not resp.headers:
            continue

        soup = BeautifulSoup(resp.text, "lxml")
        page = PageData(
            url=url,
            status=resp.status_code,
            final_url=resp.url,
            redirect_chain=chain,
        )

        title_tag = soup.find("title")
        if title_tag:
            page.title = title_tag.get_text(strip=True)

        desc_tag = soup.find("meta", attrs={"name": "description"})
        if desc_tag and desc_tag.get("content"):
            page.meta_description = desc_tag.get("content").strip()

        page.h1_count = len(soup.find_all("h1"))
        page.first_paragraph = get_text_first_paragraph(soup)
        page.word_count = len(re.findall(r"\w+", soup.get_text(" ", strip=True)))
        text_norm = normalize_text(soup.get_text(" ", strip=True))
        page.text_hash = sha1(text_norm.encode("utf-8")).hexdigest() if text_norm else None
        page.simhash = compute_simhash(text_norm)

        for link in soup.find_all("link", attrs={"rel": re.compile(r"canonical", re.I)}):
            href = link.get("href")
            if href:
                page.canonicals.append(href.strip())

        for link in soup.find_all("link", attrs={"rel": re.compile(r"alternate", re.I)}):
            hreflang = link.get("hreflang")
            href = link.get("href")
            if hreflang and href:
                page.hreflangs.append(f"{hreflang}:{href}")

        page.images, page.images_with_alt, page.images_lazy, page.images_modern = parse_images(soup)
        page.has_table = soup.find("table") is not None
        page.jsonld_types = extract_jsonld_types(soup)
        page.has_author, page.has_date = detect_author_date(soup)
        page.noindex, page.nofollow = parse_meta_robots(soup)
        page.x_robots = resp.headers.get("X-Robots-Tag")
        x_noindex, x_nofollow = parse_x_robots(page.x_robots)
        page.noindex = page.noindex or x_noindex
        page.nofollow = page.nofollow or x_nofollow

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href.startswith("mailto:") or href.startswith("tel:") or href.startswith("#"):
                continue
            abs_url = urljoin(resp.url, href)
            abs_url = normalize_url(abs_url)
            if is_internal(abs_url, root_host):
                page.internal_links.add(abs_url)
                if abs_url not in seen:
                    queue.append(abs_url)
            else:
                page.external_links.add(abs_url)

        site.pages[url] = page

    # Compression / cache / CDN checks on homepage (best effort)
    try:
        r = fetch(root_url, session)
        enc = r.headers.get("Content-Encoding", "").lower()
        if "br" in enc:
            site.compression = "br"
        elif "gzip" in enc:
            site.compression = "gzip"
        else:
            site.compression = "none"

        site.cache_control = r.headers.get("Cache-Control", "")
        cdn_headers = [
            "cf-ray", "cf-cache-status", "x-cache", "x-served-by", "x-amz-cf-id",
            "x-fastly-request-id", "via", "x-cdn"
        ]
        site.cdn_detected = any(h in (k.lower() for k in r.headers.keys()) for h in cdn_headers)
    except Exception:
        pass

    # www/non-www and trailing slash check (homepage)
    try:
        bare = root_host
        www = "www." + root_host if not root_host.startswith("www.") else root_host
        urls = [
            "https://" + bare + "/",
            "https://" + www + "/",
            "http://" + bare + "/",
            "http://" + www + "/",
        ]
        results = []
        for u in urls:
            try:
                r = fetch(u, session)
                results.append((u, r.status_code, r.url))
            except Exception:
                continue
        # if multiple distinct final URLs with 200 -> potential duplicate
        finals = {final for _, status, final in results if status < 400}
        site.www_nonwww_issue = len(finals) > 1
    except Exception:
        site.www_nonwww_issue = None

    try:
        # check trailing slash on one internal page if available
        sample = next(iter(site.pages.keys()), root_url)
        if not sample.endswith("/"):
            with_slash = sample + "/"
        else:
            with_slash = sample
            sample = sample[:-1]
        r1 = fetch(sample, session)
        r2 = fetch(with_slash, session)
        if r1.status_code < 400 and r2.status_code < 400:
            site.trailing_slash_issue = normalize_url(r1.url) != normalize_url(r2.url)
    except Exception:
        site.trailing_slash_issue = None

    # Robots blocking check for crawled URLs
    if site.robots_ok:
        for url in site.pages.keys():
            if robots_groups is not None:
                path = urlparse(url).path or "/"
                if not robots_can_fetch_strict(robots_groups, USER_AGENT_DEFAULT, path):
                    site.robots_blocks.append(url)
            else:
                if not rp.can_fetch("*", url) or not rp.can_fetch(USER_AGENT_DEFAULT, url):
                    site.robots_blocks.append(url)

    # Hreflang validation (pairing and x-default)
    hreflang_map: Dict[str, Dict[str, str]] = {}
    for p in site.pages.values():
        lang_map: Dict[str, str] = {}
        for entry in p.hreflangs:
            try:
                lang, href = entry.split(":", 1)
                lang = lang.strip()
                href = normalize_url(urljoin(p.final_url, href.strip()))
                lang_map[lang] = href
            except Exception:
                continue
        if lang_map:
            hreflang_map[p.final_url] = lang_map
    for url, lang_map in hreflang_map.items():
        if len(lang_map) > 1 and "x-default" not in (k.lower() for k in lang_map.keys()):
            site.hreflang_issues.append(f"{url} -> нет x-default")
        for lang, href in lang_map.items():
            if lang.lower() == "x-default":
                continue
            if not is_valid_hreflang(lang):
                site.hreflang_issues.append(f"{url} -> неверный hreflang {lang}")
            # reciprocal check (only if target crawled)
            if href in hreflang_map:
                back_map = hreflang_map[href]
                if lang not in back_map and "x-default" not in (k.lower() for k in back_map.keys()):
                    site.hreflang_issues.append(f"{url} -> нет обратной ссылки hreflang на {href}")

    # Canonical checks
    canonical_map: Dict[str, List[str]] = defaultdict(list)
    for p in site.pages.values():
        if not p.canonicals:
            site.canonical_issues[p.url] = "canonical отсутствует"
            continue
        if len(p.canonicals) > 1:
            site.canonical_issues[p.url] = "несколько canonical"
        canon = p.canonicals[0]
        canon_abs = normalize_url(urljoin(p.final_url, canon))
        canonical_map[canon_abs].append(p.url)
        # canonical status and final URL check
        try:
            r_canon = fetch(canon_abs, session)
            if r_canon.status_code >= 400:
                site.canonical_status_issues[p.url] = f"{canon_abs} -> {r_canon.status_code}"
            else:
                if normalize_url(r_canon.url) != normalize_url(canon_abs):
                    site.canonical_mismatch[p.url] = f"{canon_abs} -> {r_canon.url}"
        except Exception:
            site.canonical_status_issues[p.url] = f"{canon_abs} -> error"
    for canon, sources in canonical_map.items():
        if len(sources) > 1:
            site.canonical_duplicates[canon] = sources

    # URL parameter analysis
    param_counter = Counter()
    param_urls = []
    junk_params = set()
    for p in site.pages.values():
        parsed = urlparse(p.final_url)
        if parsed.query:
            param_urls.append(p.final_url)
            for part in parsed.query.split("&"):
                key = part.split("=", 1)[0].strip()
                if key:
                    param_counter[key] += 1
                    if key.lower().startswith("utm_") or key.lower() in (
                        "gclid", "fbclid", "yclid", "mc_eid", "mc_cid", "ref", "referrer"
                    ):
                        junk_params.add(key)
    site.param_stats = dict(param_counter)
    site.param_urls = param_urls

    # URL structure checks (clean URLs)
    for p in site.pages.values():
        parsed = urlparse(p.final_url)
        issues = []
        if parsed.query:
            issues.append("есть параметры")
        if junk_params:
            if any(k in parsed.query for k in junk_params):
                issues.append("utm/мусорные параметры")
        path = parsed.path
        if re.search(r"[A-Z_]", path):
            issues.append("uppercase/underscore в пути")
        if re.search(r"/\\d{4,}/", path):
            issues.append("длинные числовые сегменты")
        if re.search(r"--", path):
            issues.append("двойные дефисы")
        if issues:
            site.url_structure_issues.append(f"{p.final_url} -> {', '.join(issues)}")

    # Duplicate / near-duplicate content
    hash_map: Dict[str, List[str]] = defaultdict(list)
    sim_list: List[Tuple[str, int]] = []
    for p in site.pages.values():
        if p.text_hash:
            hash_map[p.text_hash].append(p.final_url)
        if p.simhash is not None:
            sim_list.append((p.final_url, p.simhash))
    for h, urls in hash_map.items():
        if len(urls) > 1:
            site.duplicate_content.append(" <- ".join(urls[:5]))
    # near-duplicate: compare within limit
    for i in range(len(sim_list)):
        for j in range(i + 1, len(sim_list)):
            if hamming_distance(sim_list[i][1], sim_list[j][1]) <= 3:
                site.near_duplicate_content.append(f"{sim_list[i][0]} ~ {sim_list[j][0]}")
                if len(site.near_duplicate_content) >= 50:
                    break
        if len(site.near_duplicate_content) >= 50:
            break

    # noindex / nofollow
    site.noindex_pages = [p.final_url for p in site.pages.values() if p.noindex]
    site.nofollow_pages = [p.final_url for p in site.pages.values() if p.nofollow]

    # Internal linking analysis (module)
    try:
        site.internal_link_report = analyze_internal_links(site.pages)
    except Exception:
        site.internal_link_report = {}

    # PageSpeed Insights checks (limited)
    if psi_key is not None:
        psi_urls = list(site.pages.keys())[: max(0, psi_max_pages)]
        for u in psi_urls:
            result = run_pagespeed(session, u, psi_key, psi_strategy, ["performance"])
            if not result:
                continue
            site.psi_results[u] = result
            lcp_ms = result.get("lcp_ms")
            cls = result.get("cls")
            inp_ms = result.get("inp_ms")
            issues = []
            if lcp_ms is not None and lcp_ms > 2500:
                issues.append(f"LCP {lcp_ms/1000:.2f}s")
            if inp_ms is not None and inp_ms > 200:
                issues.append(f"INP {inp_ms:.0f}ms")
            if cls is not None and cls > 0.1:
                issues.append(f"CLS {cls:.3f}")
            if issues:
                site.psi_issues.append(f"{u} -> {', '.join(issues)}")

    return site


def summarize(site: SiteData, keyword: Optional[str]) -> Dict[str, List[str]]:
    pages = list(site.pages.values())
    notes: Dict[str, List[str]] = defaultdict(list)
    print("\n=== ТЕХНИЧЕСКОЕ SEO ===")
    print(f"HTTPS доступен: {'OK' if site.https_ok else 'ПРОБЛЕМА'}")
    print(f"HTTP -> HTTPS редирект: {'OK' if site.http_to_https_ok else 'ПРОБЛЕМА'}")
    print(f"robots.txt: {'OK' if site.robots_ok else 'ПРОБЛЕМА'}")
    if site.robots_blocks:
        print(f"robots.txt блокирует {len(site.robots_blocks)} URL")
        notes["robots_blocks"] = site.robots_blocks[:50]
    if site.robots_parser_used:
        print(f"robots.txt парсер: {site.robots_parser_used}")

    print(f"XML Sitemap: {'OK' if site.sitemap_ok else 'НЕ НАЙДЕН'}")
    print("Sitemap отправлена в GSC: ПРОВЕРИТЬ ВРУЧНУЮ")
    print("Core Web Vitals: ПРОВЕРИТЬ ВРУЧНУЮ (PSI/CrUX)")
    if site.psi_results:
        print(f"PageSpeed Insights (страниц): {len(site.psi_results)}")
        if site.psi_issues:
            print(f"PSI проблемы: {len(site.psi_issues)}")
            notes["psi_issues"] = site.psi_issues[:50]
    print("Mobile-friendly: ПРОВЕРИТЬ ВРУЧНУЮ")

    print(f"Broken links (4xx/5xx): {len(site.broken_links)}")
    if site.broken_links:
        for url, code in list(site.broken_links.items())[:10]:
            print(f"- {code} {url}")
        notes["broken_links"] = [f"{code} {url}" for url, code in list(site.broken_links.items())[:50]]

    print(f"Редирект-цепочки: {len(site.redirect_chains)}")
    if site.redirect_chains:
        for url, chain in list(site.redirect_chains.items())[:5]:
            print(f"- {url} -> {' -> '.join(chain)}")
        notes["redirect_chains"] = [f"{url} -> {' -> '.join(chain)}" for url, chain in list(site.redirect_chains.items())[:50]]

    hreflang_pages = sum(1 for p in pages if p.hreflangs)
    print(f"Hreflang: {'OK' if hreflang_pages else 'НЕ НАЙДЕН'}")
    if hreflang_pages:
        notes["hreflang_pages"] = [p.url for p in pages if p.hreflangs][:50]

    params_urls = [p.url for p in pages if urlparse(p.url).query]
    print(f"URL с параметрами: {len(params_urls)}")
    if site.param_stats:
        top_params = sorted(site.param_stats.items(), key=lambda x: x[1], reverse=True)[:10]
        print("Топ параметров:", ", ".join(f"{k}({v})" for k, v in top_params))
        notes["param_urls"] = site.param_urls[:50]

    print(f"www/non-www дубли: {'ПРОБЛЕМА' if site.www_nonwww_issue else 'OK'}")
    print(f"Trailing slash дубли: {'ПРОБЛЕМА' if site.trailing_slash_issue else 'OK'}")
    if site.canonical_issues:
        print(f"Canonical проблемы: {len(site.canonical_issues)}")
        notes["canonical_issues"] = [f"{url}: {issue}" for url, issue in list(site.canonical_issues.items())[:50]]
    if site.canonical_duplicates:
        print(f"Canonical дубли (несколько URL с одним canonical): {len(site.canonical_duplicates)}")
        notes["canonical_duplicates"] = [f"{canon} <- {', '.join(srcs[:5])}" for canon, srcs in list(site.canonical_duplicates.items())[:30]]
    if site.canonical_status_issues:
        print(f"Canonical статус/доступность: {len(site.canonical_status_issues)}")
        notes["canonical_status"] = [f"{url}: {issue}" for url, issue in list(site.canonical_status_issues.items())[:50]]
    if site.canonical_mismatch:
        print(f"Canonical не соответствует final URL: {len(site.canonical_mismatch)}")
        notes["canonical_mismatch"] = [f"{url}: {issue}" for url, issue in list(site.canonical_mismatch.items())[:50]]

    if site.compression:
        print(f"Сжатие: {site.compression}")
    if site.cache_control:
        print(f"Cache-Control: {site.cache_control}")
    if site.cdn_detected is not None:
        print(f"CDN обнаружен: {'ДА' if site.cdn_detected else 'НЕТ'}")

    lazy_ratio = 0
    modern_ratio = 0
    total_images = sum(p.images for p in pages)
    if total_images:
        lazy_ratio = sum(p.images_lazy for p in pages) / total_images
        modern_ratio = sum(p.images_modern for p in pages) / total_images
    print(f"Lazy-load изображений: {lazy_ratio:.0%}")
    print(f"Modern форматы (WebP/AVIF): {modern_ratio:.0%}")
    if site.url_structure_issues:
        print(f"Проблемы чистоты URL: {len(site.url_structure_issues)}")
        notes["url_structure"] = site.url_structure_issues[:50]

    # Orphans from sitemap
    if site.sitemap_urls:
        linked = set()
        for p in pages:
            linked.update(p.internal_links)
        orphans = [u for u in site.sitemap_urls if u not in linked]
        print(f"Orphan pages (sitemap без ссылок): {len(orphans)}")
        for u in orphans[:10]:
            print(f"- {u}")
        if orphans:
            notes["orphan_pages"] = orphans[:50]
    else:
        print("Orphan pages: ПРОВЕРИТЬ ВРУЧНУЮ (нет sitemap)")

    print("\n=== КОНТЕНТ И ON-PAGE ===")
    titles = [p.title for p in pages if p.title]
    title_counts = Counter(titles)
    duplicate_titles = [t for t, c in title_counts.items() if c > 1]
    bad_title_len = [p.url for p in pages if p.title and not (50 <= len(p.title) <= 60)]
    title_missing = [p.url for p in pages if not p.title]
    print(f"Title отсутствует: {len(title_missing)}")
    print(f"Title длина не 50-60: {len(bad_title_len)}")
    print(f"Title дубликаты: {len(duplicate_titles)}")
    if title_missing:
        notes["title_missing"] = title_missing[:50]
    if bad_title_len:
        notes["title_bad_len"] = bad_title_len[:50]
    if duplicate_titles:
        dup_items = []
        for t in duplicate_titles[:20]:
            urls = [p.url for p in pages if p.title == t][:5]
            dup_items.append(f"{t} <- {', '.join(urls)}")
        notes["title_duplicates"] = dup_items

    bad_desc_len = [p.url for p in pages if p.meta_description and not (120 <= len(p.meta_description) <= 160)]
    meta_missing = [p.url for p in pages if not p.meta_description]
    print(f"Meta Description отсутствует: {len(meta_missing)}")
    print(f"Meta Description длина не 120-160: {len(bad_desc_len)}")
    if meta_missing:
        notes["meta_missing"] = meta_missing[:50]
    if bad_desc_len:
        notes["meta_bad_len"] = bad_desc_len[:50]

    h1_missing = [p.url for p in pages if p.h1_count == 0]
    h1_multi = [p.url for p in pages if p.h1_count > 1]
    print(f"H1 отсутствует: {len(h1_missing)}")
    print(f"H1 больше одного: {len(h1_multi)}")
    if h1_missing:
        notes["h1_missing"] = h1_missing[:50]
    if h1_multi:
        notes["h1_multi"] = h1_multi[:50]

    if keyword:
        no_keyword = 0
        no_keyword_urls = []
        for p in pages:
            if p.first_paragraph and keyword.lower() not in p.first_paragraph.lower():
                no_keyword += 1
                no_keyword_urls.append(p.url)
        print(f"Ключ в первом абзаце: отсутствует на {no_keyword} страницах")
        if no_keyword_urls:
            notes["keyword_missing"] = no_keyword_urls[:50]
    else:
        print("Ключ в первом абзаце: ПРОВЕРИТЬ ВРУЧНУЮ (не задан ключ)")

    eeat_missing = [p.url for p in pages if not p.has_author or not p.has_date]
    print(f"E-E-A-T (автор/дата): отсутствует на {len(eeat_missing)} страницах")
    if eeat_missing:
        notes["eeat_missing"] = eeat_missing[:50]

    alt_missing = [p.url for p in pages if p.images and p.images_with_alt < p.images]
    print(f"Alt-тексты: проблемы на {len(alt_missing)} страницах")
    if alt_missing:
        notes["alt_missing"] = alt_missing[:50]

    no_internal_links = [p.url for p in pages if len(p.internal_links) == 0]
    print(f"Внутренняя перелинковка: нет ссылок на {len(no_internal_links)} страницах")
    if no_internal_links:
        notes["no_internal_links"] = no_internal_links[:50]

    thin = [p.url for p in pages if p.word_count < 300]
    print(f"Thin content (<300 слов): {len(thin)}")
    if thin:
        notes["thin_content"] = thin[:50]

    faq_candidates = sum(1 for p in pages if "FAQPage" in p.jsonld_types)
    table_pages = sum(1 for p in pages if p.has_table)
    print(f"FAQ schema найден: на {faq_candidates} страницах")
    print(f"Таблицы сравнения: на {table_pages} страницах")

    print("Обновление контента: ПРОВЕРИТЬ ВРУЧНУЮ")
    print("LSI термины: ПРОВЕРИТЬ ВРУЧНУЮ")

    print("\n=== СТРУКТУРИРОВАННЫЕ ДАННЫЕ ===")
    type_counts = Counter(t for p in pages for t in p.jsonld_types)
    for schema in [
        "Article", "BlogPosting", "FAQPage", "HowTo", "Product",
        "Review", "AggregateRating", "Organization", "LocalBusiness",
        "BreadcrumbList", "WebSite", "Event", "Speakable"
    ]:
        count = type_counts.get(schema, 0)
        status = "OK" if count > 0 else "НЕТ"
        print(f"{schema}: {status} (страниц: {count})")

    print("SiteLinks Searchbox: ПРОВЕРИТЬ ВРУЧНУЮ (обычно через WebSite schema)")
    print("Rich Results Test: ПРОВЕРИТЬ ВРУЧНУЮ")
    if site.hreflang_issues:
        print(f"Hreflang проблемы: {len(site.hreflang_issues)}")
        notes["hreflang_issues"] = site.hreflang_issues[:50]
    if site.duplicate_content:
        print(f"Дубли контента: {len(site.duplicate_content)}")
        notes["duplicate_content"] = site.duplicate_content[:50]
    if site.near_duplicate_content:
        print(f"Похожие страницы (simhash): {len(site.near_duplicate_content)}")
        notes["near_duplicate_content"] = site.near_duplicate_content[:50]
    if site.noindex_pages:
        print(f"noindex: {len(site.noindex_pages)}")
        notes["noindex_pages"] = site.noindex_pages[:50]
    if site.nofollow_pages:
        print(f"nofollow: {len(site.nofollow_pages)}")
        notes["nofollow_pages"] = site.nofollow_pages[:50]
    if site.internal_link_report.get("low_inlinks"):
        print(f"Слабая перелинковка (inlinks <=1): {len(site.internal_link_report['low_inlinks'])}")
        notes["low_inlinks"] = site.internal_link_report["low_inlinks"][:50]
    return notes


def build_recommendations(notes: Dict[str, List[str]], site: SiteData, keyword: Optional[str]) -> List[str]:
    recs: List[str] = []
    if notes.get("robots_blocks"):
        recs.append("robots.txt блокирует нужные страницы: проверьте правила Disallow и исключите важные разделы.")
    if notes.get("broken_links"):
        recs.append("Есть битые ссылки: исправить URL, настроить 301 на актуальные страницы или вернуть 410/404 для удалённых.")
    if notes.get("redirect_chains"):
        recs.append("Есть редирект-цепочки: сократите до одного 301-редиректа.")
    if notes.get("canonical_issues") or notes.get("canonical_duplicates") or notes.get("canonical_status") or notes.get("canonical_mismatch"):
        recs.append("Проблемы с canonical: один canonical на страницу, canonical должен быть доступен (200) и совпадать с final URL.")
    if notes.get("param_urls"):
        recs.append("URL с параметрами: добавьте правила canonical/robots, настроьте параметризацию в GSC.")
    if notes.get("url_structure"):
        recs.append("Чистота URL: уберите UTM/мусорные параметры, избегайте uppercase/underscore и длинных числовых сегментов.")
    if notes.get("orphan_pages"):
        recs.append("Есть orphan pages: добавьте внутренние ссылки на эти страницы.")
    if notes.get("title_missing") or notes.get("title_bad_len") or notes.get("title_duplicates"):
        recs.append("Title: сделайте уникальные тайтлы 50–60 символов с ключом.")
    if notes.get("meta_missing") or notes.get("meta_bad_len"):
        recs.append("Meta Description: заполните 120–160 символов с CTA и уникальностью.")
    if notes.get("h1_missing") or notes.get("h1_multi"):
        recs.append("H1: одна H1 на страницу, логичная структура H2–H6.")
    if notes.get("keyword_missing") and keyword:
        recs.append("Ключ в первом абзаце: добавьте ключевую фразу в первом экране/абзаце.")
    if notes.get("eeat_missing"):
        recs.append("E-E-A-T: добавьте автора, дату публикации/обновления и источники.")
    if notes.get("alt_missing"):
        recs.append("Alt-тексты: пропишите информативные alt для значимых изображений.")
    if notes.get("no_internal_links"):
        recs.append("Внутренние ссылки: добавьте навигационные и контекстные ссылки.")
    if notes.get("low_inlinks"):
        recs.append("Перелинковка: страницы с низким числом входящих ссылок усилить из релевантных страниц.")
    if notes.get("thin_content"):
        recs.append("Thin content: расширьте страницы до 300+ слов с ценностью и структурой.")
    if site.psi_issues:
        recs.append("Core Web Vitals: улучшить LCP/INP/CLS на проблемных страницах (оптимизация изображений, JS, CSS).")
    if not notes.get("hreflang_pages"):
        recs.append("Hreflang: если сайт мультиязычный — добавьте hreflang и x-default.")
    if notes.get("hreflang_issues"):
        recs.append("Hreflang: исправьте неверные коды и добавьте парные ссылки между версиями.")
    if notes.get("duplicate_content") or notes.get("near_duplicate_content"):
        recs.append("Дубли контента: объедините или канонизируйте похожие страницы, добавьте уникальность.")
    if notes.get("noindex_pages"):
        recs.append("noindex: убедитесь, что важные страницы не закрыты.")
    if notes.get("nofollow_pages"):
        recs.append("nofollow: проверьте, не блокируются ли внутренние ссылки.")
    return recs


def render_html_report(
    site: SiteData,
    notes: Dict[str, List[str]],
    keyword: Optional[str],
    out_path: str,
) -> None:
    def h(text: str) -> str:
        return html.escape(text, quote=True)

    pages = list(site.pages.values())
    total_images = sum(p.images for p in pages)
    lazy_ratio = sum(p.images_lazy for p in pages) / total_images if total_images else 0
    modern_ratio = sum(p.images_modern for p in pages) / total_images if total_images else 0

    def list_section(items: List[str]) -> str:
        if not items:
            return "<p>Нет</p>"
        return "<ul>" + "".join(f"<li>{h(i)}</li>" for i in items) + "</ul>"

    html_out = f"""
<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Tech SEO Report</title>
  <style>
    :root {{ --bg:#0b0d10; --card:#151a21; --text:#e7edf4; --muted:#9fb0c2; --accent:#7fd1ae; --warn:#ffb44d; --bad:#ff6b6b; }}
    body {{ margin:0; font-family: "Segoe UI", Tahoma, sans-serif; background: radial-gradient(circle at 10% 10%, #17202a, #0b0d10); color:var(--text); }}
    header {{ padding:24px 20px; border-bottom:1px solid #223; }}
    h1 {{ margin:0 0 6px; font-size:28px; }}
    .meta {{ color:var(--muted); font-size:14px; }}
    .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(280px,1fr)); gap:16px; padding:20px; }}
    .card {{ background:var(--card); border:1px solid #223; border-radius:12px; padding:16px; }}
    .ok {{ color:var(--accent); }} .warn {{ color:var(--warn); }} .bad {{ color:var(--bad); }}
    h2 {{ margin:6px 0 12px; font-size:18px; }}
    h3 {{ margin:14px 0 6px; font-size:15px; color:var(--muted); }}
    ul {{ margin:8px 0 0 18px; }}
    .small {{ font-size:13px; color:var(--muted); }}
  </style>
</head>
<body>
  <header>
    <h1>Tech SEO Report</h1>
    <div class="meta">Страниц просканировано: {len(site.pages)} | Keyword: {h(keyword) if keyword else "(не задан)"}</div>
  </header>

  <div class="grid">
    <div class="card">
      <h2>Техническое SEO</h2>
      <p>HTTPS: <strong class="{'ok' if site.https_ok else 'bad'}">{'OK' if site.https_ok else 'ПРОБЛЕМА'}</strong></p>
      <p>HTTP→HTTPS: <strong class="{'ok' if site.http_to_https_ok else 'bad'}">{'OK' if site.http_to_https_ok else 'ПРОБЛЕМА'}</strong></p>
      <p>robots.txt: <strong class="{'ok' if site.robots_ok else 'bad'}">{'OK' if site.robots_ok else 'ПРОБЛЕМА'}</strong></p>
      <p>XML Sitemap: <strong class="{'ok' if site.sitemap_ok else 'bad'}">{'OK' if site.sitemap_ok else 'НЕ НАЙДЕН'}</strong></p>
      <p>Broken links: <strong class="{'ok' if len(site.broken_links)==0 else 'bad'}">{len(site.broken_links)}</strong></p>
      <p>Redirect chains: <strong class="{'ok' if len(site.redirect_chains)==0 else 'warn'}">{len(site.redirect_chains)}</strong></p>
      <p>Canonical issues: <strong class="{'ok' if len(site.canonical_issues)==0 else 'warn'}">{len(site.canonical_issues)}</strong></p>
      <p>Canonical duplicates: <strong class="{'ok' if len(site.canonical_duplicates)==0 else 'warn'}">{len(site.canonical_duplicates)}</strong></p>
      <p>Param URLs: <strong class="{'ok' if len(site.param_urls)==0 else 'warn'}">{len(site.param_urls)}</strong></p>
      <p>www/non-www: <strong class="{'ok' if not site.www_nonwww_issue else 'warn'}">{'OK' if not site.www_nonwww_issue else 'ПРОБЛЕМА'}</strong></p>
      <p>Trailing slash: <strong class="{'ok' if not site.trailing_slash_issue else 'warn'}">{'OK' if not site.trailing_slash_issue else 'ПРОБЛЕМА'}</strong></p>
      <p>Compression: <strong>{h(site.compression or 'n/a')}</strong></p>
      <p>Cache-Control: <strong>{h(site.cache_control or 'n/a')}</strong></p>
      <p>CDN: <strong>{'ДА' if site.cdn_detected else 'НЕТ' if site.cdn_detected is not None else 'n/a'}</strong></p>
      <p>Lazy-load: <strong>{lazy_ratio:.0%}</strong></p>
      <p>WebP/AVIF: <strong>{modern_ratio:.0%}</strong></p>
      <p>PageSpeed Insights: <strong>{len(site.psi_results)}</strong></p>
      <p>PSI проблемы: <strong class="{'ok' if len(site.psi_issues)==0 else 'warn'}">{len(site.psi_issues)}</strong></p>
      <p class="small">Core Web Vitals, Mobile-friendly, GSC и Rich Results — вручную.</p>
    </div>

    <div class="card">
      <h2>Контент и On-Page</h2>
      <p>Title отсутствует: <strong>{sum(1 for p in pages if not p.title)}</strong></p>
      <p>Title длина не 50–60: <strong>{sum(1 for p in pages if p.title and not (50 <= len(p.title) <= 60))}</strong></p>
      <p>Meta Description отсутствует: <strong>{sum(1 for p in pages if not p.meta_description)}</strong></p>
      <p>Meta Description длина не 120–160: <strong>{sum(1 for p in pages if p.meta_description and not (120 <= len(p.meta_description) <= 160))}</strong></p>
      <p>H1 отсутствует: <strong>{sum(1 for p in pages if p.h1_count == 0)}</strong></p>
      <p>H1 больше одного: <strong>{sum(1 for p in pages if p.h1_count > 1)}</strong></p>
      <p>Alt-тексты: проблемы на <strong>{sum(1 for p in pages if p.images and p.images_with_alt < p.images)}</strong> страницах</p>
      <p>Thin content (&lt;300 слов): <strong>{sum(1 for p in pages if p.word_count < 300)}</strong></p>
      <p>E-E-A-T (автор/дата): отсутствует на <strong>{sum(1 for p in pages if not p.has_author or not p.has_date)}</strong> страницах</p>
      <p>FAQ schema: <strong>{sum(1 for p in pages if "FAQPage" in p.jsonld_types)}</strong></p>
      <p>Таблицы: <strong>{sum(1 for p in pages if p.has_table)}</strong></p>
    </div>

    <div class="card">
      <h2>Детали</h2>
      <h3>robots.txt блокировки</h3>
      {list_section(notes.get("robots_blocks", []))}
      <h3>Broken links</h3>
      {list_section(notes.get("broken_links", []))}
      <h3>Redirect chains</h3>
      {list_section(notes.get("redirect_chains", []))}
      <h3>Orphan pages</h3>
      {list_section(notes.get("orphan_pages", []))}
      <h3>Hreflang найден</h3>
      {list_section(notes.get("hreflang_pages", []))}
      <h3>Canonical issues</h3>
      {list_section(notes.get("canonical_issues", []))}
      <h3>Canonical duplicates</h3>
      {list_section(notes.get("canonical_duplicates", []))}
      <h3>Canonical статус/доступность</h3>
      {list_section(notes.get("canonical_status", []))}
      <h3>Canonical не совпадает с final URL</h3>
      {list_section(notes.get("canonical_mismatch", []))}
      <h3>URL с параметрами</h3>
      {list_section(notes.get("param_urls", []))}
      <h3>Чистота URL</h3>
      {list_section(notes.get("url_structure", []))}
      <h3>PSI проблемы</h3>
      {list_section(notes.get("psi_issues", []))}
      <h3>Hreflang проблемы</h3>
      {list_section(notes.get("hreflang_issues", []))}
      <h3>Дубли контента</h3>
      {list_section(notes.get("duplicate_content", []))}
      <h3>Похожие страницы (simhash)</h3>
      {list_section(notes.get("near_duplicate_content", []))}
      <h3>noindex</h3>
      {list_section(notes.get("noindex_pages", []))}
      <h3>nofollow</h3>
      {list_section(notes.get("nofollow_pages", []))}
      <h3>Слабая перелинковка (inlinks &lt;=1)</h3>
      {list_section(notes.get("low_inlinks", []))}
      <h3>Title отсутствует</h3>
      {list_section(notes.get("title_missing", []))}
      <h3>Title длина не 50–60</h3>
      {list_section(notes.get("title_bad_len", []))}
      <h3>Title дубликаты</h3>
      {list_section(notes.get("title_duplicates", []))}
      <h3>Meta Description отсутствует</h3>
      {list_section(notes.get("meta_missing", []))}
      <h3>Meta Description длина не 120–160</h3>
      {list_section(notes.get("meta_bad_len", []))}
      <h3>H1 отсутствует</h3>
      {list_section(notes.get("h1_missing", []))}
      <h3>H1 больше одного</h3>
      {list_section(notes.get("h1_multi", []))}
      <h3>Ключ не в первом абзаце</h3>
      {list_section(notes.get("keyword_missing", []))}
      <h3>E-E-A-T (автор/дата) отсутствует</h3>
      {list_section(notes.get("eeat_missing", []))}
      <h3>Alt-тексты отсутствуют</h3>
      {list_section(notes.get("alt_missing", []))}
      <h3>Нет внутренних ссылок</h3>
      {list_section(notes.get("no_internal_links", []))}
      <h3>Thin content (&lt;300 слов)</h3>
      {list_section(notes.get("thin_content", []))}
    </div>
  </div>
</body>
</html>
"""

    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html_out)


def main() -> int:
    parser = argparse.ArgumentParser(description="Tech SEO Checker")
    parser.add_argument("domain", help="Domain или URL сайта")
    parser.add_argument("--max-pages", type=int, default=100, help="Лимит страниц для краулинга")
    parser.add_argument("--keyword", type=str, default=None, help="Ключевое слово для проверки первого абзаца")
    parser.add_argument("--html", type=str, default=None, help="Путь для HTML-отчета")
    parser.add_argument("--psi-key", type=str, default=None, help="API key для PageSpeed Insights (v5)")
    parser.add_argument("--psi-strategy", type=str, default="mobile", choices=["mobile", "desktop"], help="PSI стратегия")
    parser.add_argument("--psi-max-pages", type=int, default=10, help="Сколько страниц проверить через PSI")
    args = parser.parse_args()

    start = time.time()
    try:
        site = crawl_site(
            args.domain,
            args.max_pages,
            args.keyword,
            args.psi_key,
            args.psi_strategy,
            args.psi_max_pages,
        )
    except Exception as e:
        print(f"Ошибка: {e}")
        return 1

    notes = summarize(site, args.keyword)
    recommendations = build_recommendations(notes, site, args.keyword)
    if recommendations:
        print("\n=== РЕКОМЕНДАЦИИ ===")
        for r in recommendations:
            print(f"- {r}")
    if args.html:
        try:
            render_html_report(site, notes, args.keyword, args.html)
            print(f"HTML-отчет сохранен: {args.html}")
        except Exception as e:
            print(f"Не удалось сохранить HTML-отчет: {e}")
    print(f"\nГотово за {time.time() - start:.1f}с. Просканировано страниц: {len(site.pages)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
