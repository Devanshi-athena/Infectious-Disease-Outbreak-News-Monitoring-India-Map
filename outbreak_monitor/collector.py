"""Collect disease-related articles from the configured sources into the database.

    python -m outbreak_monitor.collector              # one run
    python -m outbreak_monitor.collector --quick      # quick run: feeds and news sitemaps only (as "Refresh now")
    python -m outbreak_monitor.collector --backfill   # force an in-depth read of every listing
    python -m outbreak_monitor.scheduler              # run on a schedule

Only one run at a time: a run that starts while another is in progress stops at once (status "skipped").

A quick run (the dashboard's "Refresh now") reads only RSS feeds and news sitemaps, since shortly before
the last run: it picks up what was published since then in a few minutes. It reads no keyword pages or
archives, and leaves a re-processing after a configuration change to the next scheduled run.

One run:
 0. Plan: listings never read in depth (first run, a new source or search term, an archive that
    failed before) are read in depth over lookback_days ("backfill"); after a gap of more than
    CATCH_UP_AFTER, all archives and keyword pages are read back to the last run ("catch-up").
    If the configuration changed (diseases, relevance, locations, LGD, or the reference place data), the next
    full run re-processes the stored articles; if keywords changed, links rejected for lacking keywords are
    checked again when a listing shows them. A run records a heartbeat every minute; a run left "running"
    without one for 30 minutes (its process was stopped) no longer blocks the next.
 1. Discovery (per source, in parallel): RSS feeds, news sitemaps, keyword pages, and archive
    sitemaps when planned (see discovery.py). Only links on the source's own domain are kept.
 2. Pre-filter: skip links already stored or rejected and items older than lookback_days;
    RSS/sitemap items must contain a disease keyword in headline/summary/sitemap keywords/URL.
    Keyword-page links always go on (the publisher tagged them with the disease).
 3. Extraction (per source, in parallel): download the article page (robots.txt permitting) and
    extract text, canonical URL, title and date with Trafilatura.
 4. Store (as each source finishes): clean the headline; tag diseases from headline and article
    text only, recording the exact keywords; reject old items and duplicates (canonical URL,
    content fingerprint, same-source headline with the same figures); link the same story from
    other sources (story_id); classify relevance (relevance.py); find the outbreak location
    (location.py; Nominatim geocoding only for relevant articles); save. A temporarily failed
    download is retried in later runs (up to MAX_FETCH_ATTEMPTS) instead of being rejected.

Regional-language sources (language other than "en") are screened in their own language: native disease
names (diseases.yaml -> native_keywords) and screening words (fever, epidemic, ...). Only articles that
contain one are translated, and only their headline, opening and the sentences with such a word
(translate.py). Tagging uses the original and the English text; classification and location use the
English translation. Without the translation model, regional sources are skipped (never stored untranslated).
"""

import argparse
import hashlib
import logging
import re
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from urllib.parse import unquote, urlsplit

from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError

from .config import CONFIG_DIR, Source, load_disease_config, load_sources
from .db import (Article, CollectionRun, ListingStatus, SeenLink, get_session_factory, last_successful_run,
                 utcnow)
from .discovery import discover, keyword_page_templates
from .extractor import content_fingerprint, extract_article
from .gazetteer import FOREIGN_FILE, INDIA_FILE, LGD_NEW_DISTRICTS_FILE
from .location import LocationResolver, build_resolver
from .location import apply as apply_location
from .logs import setup_logging
from .matcher import KeywordMatcher, compile_phrases, normalise_text
from .official import collect_official
from .processing import (STORY_WINDOW, StoryIndex, classification_text, clean_headline, english_body,
                         tag_content)
from .relevance import RelevanceClassifier, apply, load_relevance_config
from .reprocess import reprocess
from .translate import Translator, get_translator, mostly_latin, select_sentences, split_sentences

log = logging.getLogger(__name__)

METADATA_FIELDS = ("headline", "published_at", "excerpt", "meta_keywords")
MAX_WORKERS = 64                       # threads for discovery/extraction (each site is rate-limited anyway)
MAX_FETCH_ATTEMPTS = 3                 # runs in which a temporarily failing article download is tried
CATCH_UP_AFTER = timedelta(hours=36)   # news sitemaps cover ~48 h; after a longer gap, read archives
CATCH_UP_MARGIN = timedelta(hours=12)  # overlap with the last successful run
LISTING_OVERLAP = timedelta(hours=6)   # sitemap entries are listed from this long before the last run
KEYWORD_PAGE_INTERVAL = timedelta(hours=3)  # a keyword page's first page is read at most this often
STALE_AFTER = timedelta(minutes=30)   # a "running" run with no heartbeat for this long has died
HEARTBEAT_SECONDS = 60                 # how often a run says it is alive
MAX_URL_LENGTH = 2000                  # longest URL the database stores (articles.article_url)
KEYWORD_FILES = (CONFIG_DIR / "diseases.yaml",)
CONFIG_FILES = KEYWORD_FILES + (CONFIG_DIR / "relevance.yaml", CONFIG_DIR / "locations.yaml", CONFIG_DIR / "lgd.yaml",
                                INDIA_FILE, FOREIGN_FILE, LGD_NEW_DISTRICTS_FILE)


def _digest(paths) -> str:
    digest = hashlib.sha256()
    for path in paths:   # line endings ignored: the same files on Windows (CRLF) and Linux (LF) match
        digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()[:32]


def config_hash() -> str:
    """Fingerprint of the configuration: first half keywords, second half everything that decides tags,
    classification and location. A keyword change re-checks rejected links; any change re-processes."""
    return _digest(KEYWORD_FILES) + _digest(CONFIG_FILES)


def merge_candidates(candidates: list[dict]) -> list[dict]:
    """Combine repeated sightings of one URL (e.g. in RSS and on a topic page) into one candidate."""
    merged: dict[str, dict] = {}
    for c in candidates:
        m = merged.get(c["url"])
        if m is None:
            merged[c["url"]] = {**c, "methods": [c["method"]]}
            continue
        if c["method"] not in m["methods"]:
            m["methods"].append(c["method"])
        for key in METADATA_FIELDS:
            if not m.get(key) and c.get(key):
                m[key] = c[key]
    return list(merged.values())


def _extract_all(candidates: list[dict]) -> list[tuple[dict, dict]]:
    """Download and extract each candidate (runs inside one source's worker thread)."""
    return [(c, extract_article(c["url"])) for c in candidates]


def plan_deep_reads(session, sources: list[Source], diseases, cutoff: datetime,
                    force: bool) -> tuple[str, dict[str, datetime]]:
    """Which archive sitemaps / keyword-page templates to read in depth, and back to when."""
    done = set(session.scalars(select(ListingStatus.url).where(ListingStatus.deep_read_at.is_not(None))))
    last = last_successful_run(session, full_only=True)   # a quick refresh reads no archives: it does not count
    gap_cutoff = None
    if last and utcnow() - last.started_at > CATCH_UP_AFTER:
        gap_cutoff = max(cutoff, last.started_at - CATCH_UP_MARGIN)
    mode, deep = "incremental", {}
    for source in sources:
        for url in source.archive_sitemaps + keyword_page_templates(source, diseases):
            if force or url not in done:
                deep[url], mode = cutoff, "backfill"
            elif gap_cutoff:
                deep[url] = gap_cutoff
                mode = "catch-up" if mode == "incremental" else mode
    return mode, deep


def other_active_run(session, me: CollectionRun) -> CollectionRun | None:
    """An earlier run that is still in progress, if any. A run left "running" with no heartbeat for STALE_AFTER
    (its process was stopped: a shutdown, a closed dashboard) is marked as failed on the way."""
    stale_before, active = utcnow() - STALE_AFTER, None
    for run in session.scalars(select(CollectionRun).where(CollectionRun.status == "running",
                                                           CollectionRun.run_id != me.run_id)):
        if (run.heartbeat_at or run.started_at) < stale_before:
            run.status, run.finished_at = "failed", run.finished_at or utcnow()
            run.errors = (run.errors or []) + [{"source": None, "url": None,
                                                "error": "Interrupted: the run did not finish"}]
        elif run.run_id < me.run_id and active is None:
            active = run
    session.commit()
    return active


def listing_cutoffs(session, cutoff: datetime) -> dict[str, datetime]:
    """Per listing: sitemap entries older than shortly before its last successful read were listed then, and
    are not parsed again. A listing that failed for a while is read back to its last good read; one never
    read successfully goes back to the lookback cutoff."""
    return {url: max(cutoff, last_ok - LISTING_OVERLAP)
            for url, last_ok in session.execute(select(ListingStatus.url, ListingStatus.last_ok_at)) if last_ok}


def recent_keyword_pages(session) -> frozenset[str]:
    """Keyword-page templates read successfully within KEYWORD_PAGE_INTERVAL: left out of this run."""
    since = utcnow() - KEYWORD_PAGE_INTERVAL
    return frozenset(session.scalars(select(ListingStatus.url).where(ListingStatus.kind == "keyword_page",
                                                                     ListingStatus.last_ok_at >= since)))


class _Run:
    """State and statistics for one collection run (used from the main thread only)."""

    def __init__(self, session, matcher: KeywordMatcher, classifier: RelevanceClassifier,
                 locator: LocationResolver, keywords: dict[str, list[str]], cutoff: datetime,
                 screening: dict[str, re.Pattern] | None = None, translator: Translator | None = None):
        self.session = session
        self.matcher = matcher
        self.classifier = classifier
        self.locator = locator
        self.keywords = keywords
        self.primary = {name: kws[0] for name, kws in keywords.items() if kws}  # English name of each disease
        self.cutoff = cutoff
        self.screening = screening or {}  # language -> native-language screening words (regional sources)
        self.translator = translator
        retry = (SeenLink.outcome == "fetch_failed") & (SeenLink.attempts < MAX_FETCH_ATTEMPTS)
        self.failed_attempts = {u: n or 1 for u, n in session.execute(select(SeenLink.url, SeenLink.attempts).where(retry))}
        self.known_urls = (set(session.scalars(select(Article.article_url)))
                           | set(session.scalars(select(Article.link_url)))
                           | set(session.scalars(select(SeenLink.url).where(~retry))))
        self.known_hashes = set(session.scalars(select(Article.content_hash).where(Article.content_hash.is_not(None))))
        self.stories = StoryIndex()
        recent = select(Article.source_name, Article.headline, Article.published_at, Article.story_id).where(
            or_(Article.published_at.is_(None), Article.published_at >= cutoff - STORY_WINDOW))
        for source_name, headline, published, story_id in session.execute(recent):
            self.stories.add(source_name, headline, published, story_id)
        self.stats = dict.fromkeys(["listings_ok", "listings_failed", "candidates", "already_known", "no_keyword",
                                    "too_old", "duplicates", "retry_later", "gave_up", "store_errors", "new",
                                    "text_ok", "text_missing", "shared_story", "translated",
                                    "translation_seconds"], 0)
        self.new_by_method: dict[str, int] = {}
        self.errors: list[dict] = []

    # ---------------------------------------------------------------- listings

    def record_listings(self, listings: list[dict]) -> None:
        now = utcnow()
        for listing in listings:
            row = self.session.get(ListingStatus, listing["url"]) or ListingStatus(
                url=listing["url"], source_name=listing["source"], kind=listing["kind"])
            if listing["ok"]:
                row.last_ok_at = now
                if listing["deep"]:
                    row.deep_read_at = now
            else:
                row.last_error_at, row.last_error = now, listing["error"]
                self.errors.append({"source": listing["source"], "url": listing["url"], "error": listing["error"]})
            self.stats["listings_ok" if listing["ok"] else "listings_failed"] += 1
            self.session.merge(row)
        self.session.commit()

    def _screened(self, language: str, *texts: str | None) -> bool:
        """A screening word of that language (fever, epidemic, ...) in any of the texts."""
        pattern = self.screening.get(language)
        return pattern is not None and any(t and pattern.search(normalise_text(t)) for t in texts)

    def prefilter(self, candidates: list[dict], language: str = "en") -> list[dict]:
        """Drop known links, old items, and listing items without a keyword (except keyword-page links).
        For a regional-language source a screening word of its language also lets an item through."""
        keep = []
        for c in merge_candidates(candidates):
            self.stats["candidates"] += 1
            listing_text = (c.get("headline"), c.get("excerpt"), c.get("meta_keywords"))
            if c["url"] in self.known_urls:
                self.stats["already_known"] += 1
            elif c.get("published_at") and c["published_at"] < self.cutoff:
                self.stats["too_old"] += 1
            elif ("keyword_page" not in c["methods"]
                  and not self.matcher.match(*listing_text, unquote(urlsplit(c["url"]).path))
                  and not self._screened(language, *listing_text)):
                self.stats["no_keyword"] += 1
            else:
                keep.append(c)
        return keep

    def _translate(self, language: str, headline: str, body: str | None) -> tuple[str, list[dict]] | None:
        """(English headline, translated sentences) of a regional-language article, or None if neither a
        native disease name nor a screening word occurs in it (then nothing is translated)."""
        def wanted(sentence: str) -> bool:
            return bool(self.matcher.mentions(sentence)) or self._screened(language, sentence)

        sentences = split_sentences(body)
        if not (wanted(headline) or any(map(wanted, sentences))):
            return None
        picked = select_sentences(sentences, wanted)
        started = time.monotonic()
        english = self.translator.translate(language, [headline] + picked)
        self.stats["translated"] += 1
        self.stats["translation_seconds"] += round(time.monotonic() - started)
        return english[0], [{"source": s, "english": e} for s, e in zip(picked, english[1:])]

    # ---------------------------------------------------------------- articles

    def _remember(self, url: str, outcome: str, attempts: int = 1) -> None:
        self.session.merge(SeenLink(url=url, outcome=outcome, attempts=attempts))
        try:
            self.session.commit()
        except IntegrityError:  # recorded meanwhile by a concurrent run
            self.session.rollback()
        if outcome != "fetch_failed" or attempts >= MAX_FETCH_ATTEMPTS:
            self.known_urls.add(url)

    @staticmethod
    def _canonical(source: Source, link: str, canonical: str | None) -> str:
        """The page's canonical URL, unless it points off-site or at a non-article page, or is longer than the
        database allows (a few sites put the whole headline and tracking codes in it)."""
        if not canonical or not source.owns(urlsplit(canonical).netloc) or len(canonical) > MAX_URL_LENGTH:
            return link
        if source.article_pattern:
            pattern = re.compile(source.article_pattern)
            if not pattern.search(urlsplit(canonical).path) and pattern.search(urlsplit(link).path):
                return link
        return canonical

    def store(self, source: Source, c: dict, info: dict) -> None:
        link, status = c["url"], info["extraction_status"]
        gave_up = False
        if status == "failed":  # temporary problem: try again in a later run
            attempts = self.failed_attempts.get(link, 0) + 1
            if attempts < MAX_FETCH_ATTEMPTS:
                self.stats["retry_later"] += 1
                return self._remember(link, "fetch_failed", attempts)
            gave_up = True
            self.stats["gave_up"] += 1

        page_title = info.get("title")
        use_title = page_title and (set(c["methods"]) & {"keyword_page", "archive"} or not c.get("headline"))
        headline = clean_headline((page_title if use_title else c.get("headline")) or "", source.name)
        text = info.get("article_text")
        original_body = text or c.get("excerpt")
        if (source.language != "en" and page_title and mostly_latin(headline) and not mostly_latin(page_title)):
            # Some regional sites list an English title in their sitemap for an article in their own language
            headline = clean_headline(page_title, source.name)
        canonical = self._canonical(source, link, info.get("canonical_url"))
        if c.get("published_at"):
            published, date_source = c["published_at"], "listing"
        else:
            published = info.get("published_at")
            date_source = "page" if published else None
        fingerprint = content_fingerprint(text)
        # Regional sites also publish some articles in English; those are processed as English. The text decides
        # (a listing title can be in English while the article is not).
        language = "en" if source.language == "en" or mostly_latin(original_body or headline) else source.language

        def reject(outcome: str, stat: str, attempts: int = 1) -> None:
            self.stats[stat] += 1
            self._remember(link, outcome, attempts)

        if source.language == "en" and (headline or original_body) and not mostly_latin(original_body or headline):
            # Not in English, and the source's language is not one that is translated: never stored untranslated.
            return reject("fetch_failed" if gave_up else "no_keyword", "no_keyword", MAX_FETCH_ATTEMPTS)
        headline_original = translation = None
        if language == "en":
            body = original_body
            tags, keywords = tag_content(self.matcher, headline, body)
            class_headline, class_body = headline, body
        else:
            # Checks that need no translation come first, so time is only spent on new articles.
            if not headline:
                return reject("fetch_failed" if gave_up else "no_keyword", "no_keyword", MAX_FETCH_ATTEMPTS)
            if published and published < self.cutoff:
                return reject("too_old", "too_old")
            if canonical in self.known_urls or (fingerprint and fingerprint in self.known_hashes):
                return reject("duplicate", "duplicates")
            translated = self._translate(language, headline, original_body)
            if translated is None:
                return reject("fetch_failed" if gave_up else "no_keyword", "no_keyword", MAX_FETCH_ATTEMPTS)
            headline_original, (headline, translation) = headline, translated
            body = english_body(translation)
            tags, keywords = tag_content(self.matcher, headline, body, headline_original, original_body)
            class_headline, class_body = classification_text(self.matcher, self.primary, headline_original,
                                                             headline, translation)

        if not headline or not tags:
            return reject("fetch_failed" if gave_up else "no_keyword", "no_keyword", MAX_FETCH_ATTEMPTS)
        if published and published < self.cutoff:
            return reject("too_old", "too_old")
        if (canonical in self.known_urls or (fingerprint and fingerprint in self.known_hashes)
                or self.stories.is_duplicate(source.name, headline, published)):
            return reject("duplicate", "duplicates")

        story_id = self.stories.find_story(source.name, headline, published)
        article = Article(
            headline=headline, source_name=source.name, article_url=canonical, link_url=link,
            collection_method=",".join(c["methods"]), listing_url=c.get("listing_url"),
            published_at=published, date_source=date_source, excerpt=c.get("excerpt"), article_text=text,
            extraction_status=status, content_hash=fingerprint, disease_tags=tags, matched_keywords=keywords,
            story_id=story_id, language=language, headline_original=headline_original, translation=translation)
        apply(article, self.classifier.classify(class_headline, class_body, canonical, published))
        apply_location(article, self.locator.locate_article(
            headline, body, article.relevant_diseases or tags, self.keywords,
            geocode=article.relevance == "relevant"))  # external geocoding only for relevant articles
        self.session.add(article)
        self.session.execute(delete(SeenLink).where(SeenLink.url == link))  # e.g. an earlier failed attempt
        try:
            self.session.flush()
            if article.story_id is None:
                article.story_id = article.article_id
            self.session.commit()
        except IntegrityError:  # stored meanwhile by a concurrent run
            self.session.rollback()
            self.stats["duplicates"] += 1
            return

        self.known_urls |= {canonical, link}
        if fingerprint:
            self.known_hashes.add(fingerprint)
        self.stories.add(source.name, headline, published, article.story_id)
        self.stats["new"] += 1
        self.stats["shared_story"] += story_id is not None
        self.stats["text_ok" if status == "ok" else "text_missing"] += 1
        for method in c["methods"]:
            self.new_by_method[method] = self.new_by_method.get(method, 0) + 1
        if status != "ok":
            log.info("Stored without text (%s): %s %s", status, link, info.get("error", ""))


def collect(session_factory=None, sources=None, disease_config=None, backfill: bool = False,
            translator: Translator | None = None, quick: bool = False) -> dict:
    """One collection run over all enabled sources (quick: feeds and news sitemaps only). Returns the run
    statistics; status "skipped" if another run was already in progress."""
    session_factory = session_factory or get_session_factory()
    sources = [s for s in (sources if sources is not None else load_sources()) if s.enabled]
    disease_config = disease_config or load_disease_config()
    diseases, settings = disease_config.diseases, disease_config.settings
    matcher = KeywordMatcher(diseases)
    classifier = RelevanceClassifier(diseases, load_relevance_config())
    locator = build_resolver(session_factory)
    keywords = {d.name: d.keywords for d in diseases}
    current_hash = config_hash()
    if any(s.language != "en" for s in sources):
        translator = translator or get_translator()
        if not translator.available():
            log.error("Translation model not installed (python -m outbreak_monitor.translate --download): "
                      "regional-language sources are skipped in this run")
            sources = [s for s in sources if s.language == "en"]
    screening = {lang: compile_phrases(words) for lang, words in disease_config.screening_patterns.items() if words}

    with session_factory() as session:
        cutoff = utcnow() - timedelta(days=settings.lookback_days)
        mode, deep, skip = ("quick", {}, frozenset()) if quick else \
            (*plan_deep_reads(session, sources, diseases, cutoff, backfill), recent_keyword_pages(session))
        run_record = CollectionRun(mode=mode, heartbeat_at=utcnow())
        session.add(run_record)
        session.commit()
        if other := other_active_run(session, run_record):
            log.info("Another collection run (started %s UTC) is still in progress: not starting a second one",
                     other.started_at.strftime("%Y-%m-%d %H:%M"))
            run_record.status, run_record.finished_at = "skipped", utcnow()
            session.commit()
            return {"mode": mode, "status": "skipped", "new": 0, "running_since": other.started_at}

        # The configuration the stored data was last processed with: from runs that got that far (not skipped,
        # failed or interrupted ones). A quick run leaves a change to the next full run, so it keeps the old one.
        previous_hash = session.scalar(
            select(CollectionRun.config_hash).where(CollectionRun.config_hash.is_not(None),
                                                    CollectionRun.status.not_in(["skipped", "failed", "running"]))
            .order_by(CollectionRun.run_id.desc()).limit(1))
        keywords_changed = previous_hash is not None and previous_hash[:32] != current_hash[:32]
        # Sitemap entries are listed from shortly before each listing's last good read; a backfill, and a full
        # run after a keyword change, check the whole lookback window instead
        cutoffs = {} if mode == "backfill" or (keywords_changed and not quick) else listing_cutoffs(session, cutoff)
        log.info("Starting %s run (articles since %s UTC, %d listings in depth, %d keyword pages read recently "
                 "left out)", mode, cutoff.strftime("%Y-%m-%d %H:%M"), len(deep), len(skip))

        def heartbeat(every: int = 0):
            """Record that the run is alive; with `every`, only if the last record is that many seconds old."""
            if every and (utcnow() - run_record.heartbeat_at).total_seconds() < every:
                return
            run_record.heartbeat_at = utcnow()
            session.commit()

        run, errors, pool = None, [], None
        try:
            has_articles = session.scalar(select(Article.article_id).limit(1)) is not None
            if not quick and previous_hash != current_hash and (previous_hash is not None or has_articles):
                if keywords_changed:
                    log.info("Keywords changed: re-checking links rejected for having no keyword")
                    session.execute(delete(SeenLink).where(SeenLink.outcome == "no_keyword"))
                    session.commit()
                if has_articles and (previous_hash or "")[32:] != current_hash[32:]:   # not yet done by reprocess.py
                    log.info("Configuration changed: re-processing stored articles")
                    reprocess(session, matcher, classifier, locator, keywords, progress=heartbeat)
            run_record.config_hash = previous_hash if quick else current_hash
            session.commit()

            run = _Run(session, matcher, classifier, locator, keywords, cutoff, screening, translator)
            # Each source goes through discovery -> extraction -> storage on its own, so a slow site
            # never holds up the others. Workers only talk to their own site (per-domain rate limit
            # in fetch.py); all database work (and translation) happens here in the main thread.
            pool = ThreadPoolExecutor(max_workers=min(MAX_WORKERS, 2 * max(1, len(sources))))
            known = frozenset(run.known_urls)
            pending = {pool.submit(discover, s, diseases, cutoff=cutoff, cutoffs=cutoffs, deep=deep,
                                   max_pages=settings.backfill_max_pages, known_urls=known, skip=skip, quick=quick):
                       ("discovered", s) for s in sources}
            listings: dict[str, list[dict]] = {}
            while pending:
                done, _ = wait(pending, timeout=HEARTBEAT_SECONDS, return_when=FIRST_COMPLETED)
                heartbeat()
                for future in done:
                    # Many sites can finish at once (e.g. when every download is done) and storing and
                    # translating them all takes long, so the run also says it is alive between sites
                    heartbeat(every=HEARTBEAT_SECONDS)
                    stage, source = pending.pop(future)
                    if stage == "discovered":
                        found = future.result()
                        listings[source.name] = found.listings
                        candidates = run.prefilter(found.candidates, source.language)
                        log.info("%-20s %5d links found, %4d to fetch", source.name,
                                 len(found.candidates), len(candidates))
                        pending[pool.submit(_extract_all, candidates)] = ("extracted", source)
                        continue
                    before = run.stats["new"]
                    for candidate, info in future.result():
                        try:
                            run.store(source, candidate, info)
                        except Exception as exc:  # one bad article must not stop the run
                            session.rollback()
                            run.stats["store_errors"] += 1
                            run.errors.append({"source": source.name, "url": candidate["url"],
                                               "error": f"store: {type(exc).__name__}: {exc}"[:500]})
                            log.exception("Could not store %s", candidate["url"])
                    # Only now (everything found has been stored) does a listing count as read; if
                    # the run stops earlier, the next run reads it again.
                    run.record_listings(listings.pop(source.name))
                    log.info("%-20s %4d new articles", source.name, run.stats["new"] - before)
            pool.shutdown()

            failed = run.stats["listings_failed"] + run.stats["store_errors"]
            run_record.status = "success" if not failed else ("partial" if run.stats["listings_ok"] else "failed")
        except BaseException as exc:   # also Ctrl+C and SystemExit: the run is marked failed, never left "running"
            log.exception("Collection run aborted")
            session.rollback()
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)   # do not wait for the remaining sites
            run_record.status = "failed"
            errors.append({"source": None, "url": None, "error": f"{type(exc).__name__}: {exc}"[:500]})
            if not isinstance(exc, Exception):
                raise
        finally:
            run_record.finished_at = utcnow()
            stats = {**run.stats, "new_by_method": run.new_by_method} if run else {}
            run_record.stats = stats
            run_record.errors = (run.errors if run else []) + errors
            session.commit()
        return {"mode": run_record.mode, "status": run_record.status, "new": 0, **stats}


def run_and_report(session_factory=None, backfill: bool = False, quick: bool = False) -> dict:
    """One collection run with a summary in the log."""
    session_factory = session_factory or get_session_factory()
    result = collect(session_factory, backfill=backfill, quick=quick)
    if result["status"] == "skipped":
        return result
    try:  # official reports are a separate stage: a slow or failing NCDC site never blocks news collection
        result["official"] = collect_official(session_factory)
    except Exception as exc:
        log.exception("Official reports failed")
        result["official"] = {"errors": [{"source": "official", "error": f"{type(exc).__name__}: {exc}"[:500]}]}
    with session_factory() as session:
        last = last_successful_run(session)
    log.info("Run finished: %s", result)
    log.info("Last successful refresh: %s UTC", last.finished_at if last else "never")
    return result


def main():
    parser = argparse.ArgumentParser(description="Collect outbreak news articles once.")
    parser.add_argument("--backfill", action="store_true",
                        help="read every archive sitemap and keyword page in depth over the lookback window")
    parser.add_argument("--quick", action="store_true",
                        help="feeds and news sitemaps only, since the last run (as the dashboard's Refresh now)")
    args = parser.parse_args()
    setup_logging()
    run_and_report(backfill=args.backfill, quick=args.quick)


if __name__ == "__main__":
    main()
