"""Fetch unmodified responses from GSMArena, Wikidata and Wikipedia.

Run from the repository root with ``python src/ingest.py``. A trial run can use
``--max-models 10``; the default fetches every discovered model detail page.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urldefrag, urljoin, urlparse
from uuid import uuid4

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from db import parse_clock, retrieval_clock, utc_text
from pipeline_policy import (
    CATALOG_PAGE_BUDGET, GONE_BUDGET, MODEL_BUDGET, MODEL_WINDOW, SOURCE_WINDOW,
    SOURCES, WIKIDATA_PAGE_BUDGET, WIKIPEDIA_ARTICLE_BUDGET,
)

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
GSM = "https://www.gsmarena.com/"
WDQS = "https://query.wikidata.org/sparql"
WIKIPEDIA = "https://en.wikipedia.org/w/api.php"
# Slugs are not just [a-z0-9_]: at&t-phones-57.php, alcatel_pop_4+-7936.php and
# alcatel_3_(2025)-13886.php are real, and about 930 phones have such names.
BRAND = re.compile(r"^.+-phones-(\d+)\.php$", re.I)
PAGE = re.compile(r"^.+-phones-f-(\d+)-0-p\d+\.php$", re.I)
MODEL = re.compile(r"^.+-(\d+)\.php$", re.I)


class IngestError(RuntimeError):
    pass


class PageGone(IngestError):
    """The source says explicitly that this page does not exist (404 or 410)."""


def anchors(html: bytes, base: str, selector: str) -> set[str]:
    result = set()
    for anchor in BeautifulSoup(html, "html.parser").select(selector):
        if anchor.get("href"):
            # Paging links come both as p2.php and p2.php#; they are one page.
            url = urldefrag(urljoin(base, anchor["href"])).url
            if urlparse(url).netloc == "www.gsmarena.com":
                result.add(url)
    return result


def literal_get(url: str, agent: str, timeout: float) -> SimpleNamespace:
    """GET through urllib, which sends the path exactly as written.

    urllib3 percent-encodes "[" and "]", and GSMArena redirects that form of
    vivo_y20s_[g]-10847.php back to the literal one without end.
    """
    request = urllib.request.Request(url, headers={"User-Agent": agent})
    try:
        reply = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        reply = error  # 4xx and 5xx; also a response
    except OSError as exc:
        raise requests.ConnectionError(str(exc)) from exc
    with reply:
        return SimpleNamespace(status_code=reply.status, ok=reply.status < 400, url=reply.url,
                               headers=reply.headers, content=reply.read())


class Collector:
    def __init__(self, agent: str, delay: float, timeout: float, retries: int,
                 resume: bool = False):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = agent
        self.delay, self.timeout, self.retries = delay, timeout, retries
        self.last_request = 0.0
        self.counts: Counter[str] = Counter()
        self.failures: list[str] = []
        self.cached: dict[str, Path] = {}
        self.reused = 0
        if resume:
            for meta in sorted((RAW / "gsmarena").glob("*.meta.json")):
                try:
                    info = json.loads(meta.read_text(encoding="utf-8"))
                    path = meta.with_name(meta.name.replace(".meta.json", ".html"))
                    if path.is_file() and path.stat().st_size == info["bytes"]:
                        self.cached[info["url"]] = path
                        parsed = urlparse(info["url"])
                        if parsed.netloc == "m.gsmarena.com":
                            self.cached[parsed._replace(netloc="www.gsmarena.com").geturl()] = path
                except (OSError, ValueError, KeyError, TypeError):
                    continue

    def fetch(self, source: str, url: str, *, params: dict | None = None,
              kind: str = "html", check=None) -> bytes:
        if source == "gsmarena":
            # www answers non-browser clients with a 302 to the mobile site;
            # asking m.gsmarena.com directly halves the rate-limited requests.
            url = url.replace("://www.gsmarena.com/", "://m.gsmarena.com/", 1)
        request_url = requests.Request("GET", url, params=params).prepare().url
        literal = source == "gsmarena" and ("[" in url or "]" in url)
        if literal:
            request_url = url  # literal_get asks for it unencoded
        if source == "gsmarena" and request_url in self.cached:
            body = self.cached[request_url].read_bytes()
            if b"<" in body and b"please slow down" not in body.lower():
                self.reused += 1
                print(f"[gsmarena] Reusing {request_url}", flush=True)
                return body
        # SPARQL queries can take much longer than ordinary page fetches.
        timeout = (self.timeout, max(60, self.timeout)) if source == "wikidata" else self.timeout
        retry_base = 5 if source == "wikidata" else 1
        for attempt in range(self.retries + 1):
            remaining = self.delay - (time.monotonic() - self.last_request)
            if remaining > 0:
                time.sleep(remaining)
            print(f"[{source} #{self.counts[source] + 1}] GET {request_url} "
                  f"(attempt {attempt + 1}/{self.retries + 1})", flush=True)
            try:
                self.last_request = time.monotonic()
                response = literal_get(
                    url, self.session.headers["User-Agent"], self.timeout
                ) if literal else self.session.get(
                    url, params=params, timeout=timeout,
                    headers={"Accept": "application/sparql-results+json"}
                    if source == "wikidata" else None)
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt == self.retries:
                    raise IngestError(f"{source}: network failure: {url}: {exc}") from exc
                pause = min(60, retry_base * 2 ** attempt)
                print(f"[{source}] {type(exc).__name__}; retrying in {pause}s", flush=True)
                time.sleep(pause)
                continue
            if response.status_code in (401, 403):
                raise IngestError(f"{source}: HTTP {response.status_code}: {response.url}; stopping without retry")
            if response.status_code == 429 or 500 <= response.status_code <= 599:
                if attempt == self.retries:
                    raise IngestError(f"{source}: HTTP {response.status_code} after {attempt + 1} attempts: {response.url}")
                retry_after = response.headers.get("Retry-After", "")
                pause = int(retry_after) if retry_after.isdigit() else retry_base * 2 ** attempt
                pause = min(120, pause)
                print(f"[{source}] HTTP {response.status_code}; retrying in {pause}s", flush=True)
                time.sleep(pause)
                continue
            if response.status_code in (404, 410):
                raise PageGone(f"{source}: HTTP {response.status_code}: {response.url}")
            if not response.ok:
                raise IngestError(f"{source}: HTTP {response.status_code}: {response.url}")
            body = response.content
            if source == "gsmarena" and b"please slow down" in body.lower():
                if attempt == self.retries:
                    raise IngestError(f"GSMArena: rate limit after {attempt + 1} attempts: {response.url}")
                print("[gsmarena] Server requested a slowdown; retrying in 60s", flush=True)
                time.sleep(60)
                continue
            content_type = response.headers.get("Content-Type", "").lower()
            if not body.strip():
                raise IngestError(f"{source}: empty response: {response.url}")
            if kind == "json" and "json" not in content_type:
                raise IngestError(f"{source}: expected JSON, got {content_type}: {response.url}")
            if kind == "html" and "html" not in content_type:
                raise IngestError(f"{source}: expected HTML, got {content_type}: {response.url}")
            if check is not None:
                check(body)
            self.save(source, response.url, body, kind)
            print(f"[{source} #{self.counts[source]}] Saved {len(body):,} bytes "
                  f"to {RAW / source}", flush=True)
            return body
        raise AssertionError("unreachable retry state")

    def save(self, source: str, url: str, body: bytes, kind: str) -> None:
        folder = RAW / source
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        stem = f"{stamp}_{self.counts[source] + 1:06d}"
        # Write both parts out of sight. A ready directory is a journal for
        # interruption between the two publication renames.
        stage = folder / f".writing-{uuid4().hex}"
        stage.mkdir()
        (stage / f"{stem}.{kind}").write_bytes(body)
        metadata = {"source": source, "url": url, "retrieved_at_utc": stamp,
                    "bytes": len(body)}
        (stage / f"{stem}.meta.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        ready = stage.rename(folder / f".ready-{stem}")
        publish(ready)
        self.counts[source] += 1


def publish(ready):
    for path in sorted(ready.iterdir(), key=lambda p: not p.name.endswith(".meta.json")):
        if (ready.parent / path.name).exists():
            raise IngestError(f"raw publication would overwrite {path.name}")
        path.rename(ready.parent / path.name)
    ready.rmdir()


def wikidata_gsm_ids() -> set[str]:
    """GSMArena IDs (Wikidata P4723) in previously saved Wikidata responses."""
    ids = set()
    for path in (RAW / "wikidata").glob("*.json"):
        if path.name.endswith(".meta.json"):
            continue
        try:
            rows = json.loads(path.read_bytes())["results"]["bindings"]
            ids.update(row["gsmId"]["value"] for row in rows)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return ids


def gsm_id(url: str) -> str:
    return MODEL.fullmatch(Path(urlparse(url).path).name).group(1)


def fetch_order(models: set[str], linked: set[str]) -> list[str]:
    # Phones linked from Wikidata can be joined across all three sources, so
    # they come first; within each group the order stays alphabetical.
    return sorted(models, key=lambda url: (gsm_id(url) not in linked, url))


def ingest_gsm(c: Collector, max_models: int | None,
               max_brands: int | None, *, run_time=None, coverage=None) -> int:
    bounded = run_time is not None
    index = c.fetch("gsmarena", urljoin(GSM, "makers.php3"))
    brands = sorted(u for u in anchors(index, GSM, "a[href]")
                    if BRAND.fullmatch(Path(urlparse(u).path).name))
    if not brands:
        raise IngestError("GSMArena: brand index has no recognizable brand links")
    print(f"GSMArena: {len(brands)} brands discovered", flush=True)
    if max_brands:
        brands = brands[:max_brands]
    models: set[str] = set()
    catalog_pages = 0
    for brand in brands:
        brand_path = Path(urlparse(brand).path).name
        brand_id = BRAND.fullmatch(brand_path).group(1)
        pending = [brand]
        visited: set[str] = set()
        while pending:
            url = pending.pop(0)
            if url in visited:
                continue
            visited.add(url)
            catalog_pages += 1
            if bounded and catalog_pages > CATALOG_PAGE_BUDGET:
                raise IngestError("GSMArena catalog page budget exhausted before discovery finished")
            html = c.fetch("gsmarena", url)
            # Some brand pages no longer place model anchors under .makers.
            # Accept all model-shaped links, including subbrands such as Acerone.
            found = {u for u in anchors(html, url, "a[href]")
                     if (path := Path(urlparse(u).path).name)
                     and MODEL.fullmatch(path)
                     and not BRAND.fullmatch(path)
                     and not PAGE.fullmatch(path)
                     # Brand filter pages such as apple-phones-f-48-15.php also
                     # end in -<number>.php; model slugs never contain -phones-.
                     and not any(tag in path for tag in ("-review-", "-news-", "-opinions-", "-phones-"))}
            if not found:
                raise IngestError(f"GSMArena: no phone links on {url}; inspect saved HTML")
            models.update(found)
            pages = {u for u in anchors(html, url, "a[href]")
                     if (m := PAGE.fullmatch(Path(urlparse(u).path).name))
                     and m.group(1) == brand_id}
            pending.extend(sorted(pages - visited - set(pending)))
        print(f"GSMArena: {len(visited)} pages for {brand}; {len(models)} distinct models so far", flush=True)
    # A URL inventory is an ingestion checkpoint; it is not a cleaned phone table.
    inventory = RAW.parent / "discovery" if bounded else ROOT / "data" / "discovery"
    inventory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    with (inventory / f"{stamp}_gsmarena_model_urls.txt").open("x", encoding="utf-8") as file:
        file.write("\n".join(sorted(models)) + "\n")
    linked = wikidata_gsm_ids()
    ordered = fetch_order(models, linked)
    if bounded:
        # One URL per stable ID. Never age out an undiscovered or unfetched
        # candidate based on its announcement date.
        by_id = {gsm_id(url): url for url in reversed(ordered)}
        last = model_retrievals()
        ordered = sorted(by_id.values(), key=lambda url: (
            last.get(gsm_id(url), ("", ""))[0]
            if last.get(gsm_id(url), ("", ""))[1] == unquote(url) else "",
            gsm_id(url) not in linked,
            url,
        ))
        cutoff = utc_text(run_time - MODEL_WINDOW)
        absent = {key for key in by_id if key not in last}
        print(f"GSMArena completeness before: {len(absent)} missing / {len(by_id)} "
              f"discoverable; {sum(last.get(key, ('', ''))[0] < cutoff for key in by_id)} overdue")
    first = sum(gsm_id(url) in linked for url in ordered)
    print(f"GSMArena: fetching {first} Wikidata-linked models first", flush=True)
    chosen = ordered[:max_models] if max_models else ordered
    gone: set[str] = set()
    for number, url in enumerate(chosen, 1):
        if bounded:
            try:
                c.fetch("gsmarena", url, check=check_model)
            except PageGone as exc:
                # A listed page that no longer exists would stay first in the
                # queue and stop every later run at the same place.
                gone.add(gsm_id(url))
                print(f"WARN GSMArena listed model unavailable: {exc}", flush=True)
                if len(gone) > GONE_BUDGET:
                    raise IngestError(f"GSMArena: more than {GONE_BUDGET} listed models "
                                      "are unavailable; check the catalog") from exc
        else:
            check_model(c.fetch("gsmarena", url))
        if number % 100 == 0:
            print(f"GSMArena: fetched {number}/{len(chosen)} model details", flush=True)
    if bounded:
        absent.difference_update(map(gsm_id, chosen))
        active = by_id.keys() - gone
        print(f"GSMArena completeness after: {len(absent)} missing / {len(active)} "
              f"discoverable; {len(gone)} listed but unavailable")
        if absent:
            print(f"WARN GSMArena catch-up backlog: {len(absent)} model IDs pending next run")
        checkpoint = inventory / "m5_active_models.json"
        temp = checkpoint.with_suffix(".tmp")
        temp.write_text(json.dumps({"run_time": utc_text(run_time), "ids": sorted(active),
                                    "unavailable_ids": sorted(gone), **(coverage or {})}),
                        encoding="utf-8")
        temp.replace(checkpoint)
    return len(chosen) - len(gone)


def check_model(html):
    soup = BeautifulSoup(html, "html.parser")
    if not soup.select_one("h1") or not soup.select_one("[data-spec]"):
        raise IngestError("GSMArena: unexpected model page")


def model_retrievals():
    results = {}
    for path in (RAW / "gsmarena").glob("*.meta.json"):
        info = json.loads(path.read_bytes())
        parsed = urlparse(info["url"])
        name = Path(parsed.path).name
        match = MODEL.fullmatch(name)
        if not match or "-phones-" in name or info["bytes"] < 60:
            continue
        key = match.group(1)
        value = (utc_text(retrieval_clock(info["retrieved_at_utc"])),
                 unquote(parsed._replace(netloc="www.gsmarena.com").geturl()))
        if value > results.get(key, ("", "")):
            results[key] = value
    return results


def ingest_wikimedia(c: Collector, max_pages: int | None,
                     page_size: int = 500, max_articles: int | None = None,
                     *, coverage=None) -> tuple[int, int]:
    # Wikidata P4723 is the GSMArena phone ID; QIDs link to Wikipedia pages.
    entities: set[str] = set()
    articles: set[str] = set()
    article_ids: set[str] = set()
    unavailable = 0
    bounded = coverage is not None
    offset = 0
    while True:
        query = ("SELECT ?phone ?gsmId ?article WHERE { ?phone wdt:P4723 ?gsmId. "
                 "OPTIONAL { ?article schema:about ?phone; "
                 "schema:isPartOf <https://en.wikipedia.org/>. } } "
                 f"ORDER BY ?phone ?gsmId ?article LIMIT {page_size} OFFSET {offset}")
        options = {"check": wikidata_rows} if bounded else {}
        body = c.fetch("wikidata", WDQS, params={"query": query, "format": "json"},
                       kind="json", **options)
        rows = wikidata_rows(body)
        for row in rows:
            entities.add(row["phone"]["value"])
            if "article" in row:
                articles.add(row["article"]["value"])
        if len(rows) < page_size:
            break
        offset += page_size
        if bounded and offset // page_size >= WIKIDATA_PAGE_BUDGET:
            raise IngestError("Wikidata page budget exhausted before reaching the end")
        if max_pages is not None and offset // page_size >= max_pages:
            break
    if not entities:
        raise IngestError("Wikidata: no entities with GSMArena IDs")
    titles = sorted({unquote(urlparse(url).path.removeprefix("/wiki/")).replace("_", " ")
                     for url in articles if urlparse(url).netloc == "en.wikipedia.org"})
    if bounded and not 0 < len(titles) <= WIKIPEDIA_ARTICLE_BUDGET:
        raise IngestError(f"Wikipedia article count outside acquisition bounds: {len(titles)}")
    if max_articles is not None:
        titles = titles[:max_articles]
    for start in range(0, len(titles), 25):
        options = {"check": wikipedia_pages} if bounded else {}
        body = c.fetch("wikipedia", WIKIPEDIA, params={
            "action": "query", "format": "json", "formatversion": "2",
            "prop": "revisions|pageprops", "rvprop": "timestamp|content",
            "rvslots": "main", "titles": "|".join(titles[start:start + 25])},
            kind="json", **options)
        pages = wikipedia_pages(body)
        for page in pages:
            if "missing" in page:
                unavailable += 1
            else:
                article_ids.add(str(page["pageid"]))
    if bounded:
        coverage["wikidata_ids"] = sorted(url.rsplit("/", 1)[-1] for url in entities)
        coverage["wikipedia_ids"] = sorted(article_ids)
        print(f"Wikipedia completeness: {len(article_ids)} available pages; "
              f"{unavailable} explicitly unavailable")
    return len(entities), len(titles)


def wikidata_rows(body):
    try:
        rows = json.loads(body)["results"]["bindings"]
        if not isinstance(rows, list):
            raise TypeError("bindings is not a list")
        for row in rows:
            for name in ("phone", "gsmId", *(("article",) if "article" in row else ())):
                if not isinstance(row[name]["value"], str) or not row[name]["value"]:
                    raise ValueError(f"invalid {name}")
        return rows
    except (ValueError, KeyError, TypeError) as exc:
        raise IngestError("Wikidata: unexpected result") from exc


def wikipedia_pages(body):
    try:
        pages = json.loads(body)["query"]["pages"]
        if not isinstance(pages, list) or not pages:
            raise ValueError("no pages")
        for page in pages:
            if "missing" not in page:
                if type(page["pageid"]) is not int or page["pageid"] <= 0:
                    raise ValueError("invalid page ID")
                revision = page["revisions"][0]
                parse_clock(revision["timestamp"])
                if not isinstance(revision["slots"]["main"]["content"], str):
                    raise ValueError("invalid revision content")
        return pages
    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        raise IngestError("Wikipedia: empty or unexpected page response") from exc


def main() -> int:
    global RAW
    load_dotenv(ROOT / ".env", override=False)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-models", type=int, help="Fetch only N model details for a trial run")
    parser.add_argument("--max-brands", type=int, help="Discover only N brands for a trial run")
    parser.add_argument("--max-wikidata-pages", type=int, help="Fetch only N SPARQL pages for a trial run")
    parser.add_argument("--wikidata-page-size", type=int, default=500)
    parser.add_argument("--max-wikipedia-articles", type=int)
    parser.add_argument("--resume", action="store_true",
                        help="Reuse locally saved GSMArena responses")
    parser.add_argument("--scheduled-ingest", action="store_true",
                        help="Rediscover sources and drain a bounded model refresh queue")
    parser.add_argument("--raw", type=Path, default=RAW)
    parser.add_argument("--sources", nargs="+", choices=("gsmarena", "wikidata"),
                        default=["gsmarena", "wikidata"],
                        help="Wikidata also fetches linked Wikipedia articles")
    args = parser.parse_args()
    RAW = args.raw.resolve()
    if args.scheduled_ingest and (args.resume or args.max_models or args.max_brands
                                 or args.max_wikidata_pages or args.max_wikipedia_articles
                                 or set(args.sources) != {"gsmarena", "wikidata"}):
        parser.error("scheduled ingestion requires all sources and its own catch-up limits")
    if any(x is not None and x < 1 for x in
           (args.max_models, args.max_brands, args.max_wikidata_pages,
            args.wikidata_page_size, args.max_wikipedia_articles)):
        parser.error("trial limits must be positive")
    if args.wikidata_page_size > 500:
        parser.error("Wikidata page size must be at most 500")
    agent = os.environ.get("PHONE_DATA_USER_AGENT", "").strip()
    if not agent or "your-email@example.com" in agent.lower() or "YOUR_EMAIL" in agent:
        print("Set PHONE_DATA_USER_AGENT with your real contact address; see .env.example.", file=sys.stderr)
        return 2
    try:
        delay = float(os.environ.get("PHONE_DATA_DELAY_SECONDS", "1"))
        timeout = float(os.environ.get("PHONE_DATA_TIMEOUT_SECONDS", "20"))
        retries = int(os.environ.get("PHONE_DATA_RETRIES", "4"))
        if not math.isfinite(delay) or not math.isfinite(timeout) or delay < 0 or timeout <= 0 or not 0 <= retries <= 10:
            raise ValueError("out of range")
    except ValueError:
        print("Invalid delay, timeout or retry setting.", file=sys.stderr)
        return 2
    run_time = None
    if args.scheduled_ingest:
        run_time = parse_clock(os.environ["PHONE_PIPELINE_TIME"])
        delay = max(8, delay)
    c = Collector(agent, delay, timeout, retries, resume=args.resume)
    try:
        for source in SOURCES:
            for ready in (RAW / source).glob(".ready-*"):
                publish(ready)
        if run_time:
            for source in SOURCES:
                prior = [
                    retrieval_clock(json.loads(meta.read_bytes())["retrieved_at_utc"])
                    for meta in (RAW / source).glob("*.meta.json")
                ]
                latest = max(prior, default=None)
                if latest is None or latest < run_time - SOURCE_WINDOW:
                    print(f"WARN {source}: retrieval gap; last={latest}, "
                          f"run_time={utc_text(run_time)}; intermediate versions may be lost")
        sources = ("wikidata", "gsmarena") if run_time else dict.fromkeys(args.sources)
        coverage = {} if run_time else None
        for source in sources:
            try:
                if source == "gsmarena":
                    models = ingest_gsm(c, MODEL_BUDGET if run_time else args.max_models,
                                        args.max_brands, run_time=run_time, coverage=coverage)
                    print(f"Fetched {models} GSMArena model details", flush=True)
                else:
                    entities, articles = ingest_wikimedia(
                        c, args.max_wikidata_pages, args.wikidata_page_size,
                        args.max_wikipedia_articles, coverage=coverage)
                    print(f"Discovered {entities} Wikidata entities; requested {articles} Wikipedia articles", flush=True)
            except (IngestError, requests.RequestException) as exc:
                c.failures.append(str(exc))
                if run_time:
                    break
    finally:
        c.session.close()
    print("Raw responses saved: " + ", ".join(
        f"{name}={c.counts[name]}" for name in ("gsmarena", "wikidata", "wikipedia")))
    if args.resume:
        print(f"GSMArena responses reused: {c.reused}")
    for failure in c.failures:
        print(f"FAILED: {failure}", file=sys.stderr)
    return 1 if c.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
