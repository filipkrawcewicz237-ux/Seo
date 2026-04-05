from collections import Counter, defaultdict
from typing import Dict, List, Set


def analyze_internal_links(pages) -> Dict[str, List[str]]:
    # pages: Dict[str, PageData] - uses .internal_links and .final_url
    inlinks = Counter()
    for p in pages.values():
        for u in p.internal_links:
            inlinks[u] += 1

    report: Dict[str, List[str]] = defaultdict(list)

    low_inlinks = []
    for url in pages.keys():
        if inlinks.get(url, 0) <= 1:
            low_inlinks.append(f"{url} -> inlinks {inlinks.get(url, 0)}")
    if low_inlinks:
        report["low_inlinks"] = low_inlinks[:50]

    # Hub pages (most inlinks)
    top = [f"{url} -> inlinks {count}" for url, count in inlinks.most_common(20)]
    if top:
        report["top_inlinks"] = top

    return report
