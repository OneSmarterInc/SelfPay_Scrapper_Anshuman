"""Pinned, non-AI DOM extraction for the official Apify Web Scraper."""

import copy

from clearprice.cloud.plan import ACTOR_ID, LEGACY_ACTOR_ID

PAGE_FUNCTION = """async function pageFunction(context) {
    const requestedUrl = context.request.url;
    const root = document.documentElement.cloneNode(true);
    root.querySelectorAll('script:not([type="application/ld+json"]),style,noscript,iframe,svg').forEach(node => node.remove());
    const html = root.outerHTML;
    const links = Array.from(document.querySelectorAll('a[href]')).map(a => ({url:a.href,text:(a.innerText||'').trim()}));
    return {requestedUrl, url:location.href, title:document.title,
            html, content:document.body ? document.body.innerText : '',
            links, retrievedAt:new Date().toISOString(), extractionFormat:'clearprice-dom-v1'};
}"""


def defaults():
    return dict(
        runMode="PRODUCTION",
        pageFunction=PAGE_FUNCTION,
        proxyConfiguration={"useApifyProxy": True},
        linkSelector="",
        globs=[],
        pseudoUrls=[],
        respectRobotsTxtFile=True,
        injectJQuery=False,
        maxConcurrency=4,
        maxRequestRetries=1,
        pageLoadTimeoutSecs=60,
        pageFunctionTimeoutSecs=60,
        waitUntil=["networkidle2"],
        downloadMedia=False,
        downloadCss=True,
        debugLog=False,
        browserLog=False,
        keepUrlFragments=True,
    )


def input_payload(urls, snapshot):
    actor = snapshot.get("actor_id", LEGACY_ACTOR_ID)
    maximum = snapshot.get("schema_max_urls")
    limit = min(snapshot.get("batch_max", 10), maximum if maximum is not None else 100)
    if not 1 <= len(urls) <= limit:
        raise ValueError("Batch exceeds verified URL limit")
    payload = {"startUrls": [{"url": url} for url in urls]}
    if actor == ACTOR_ID:
        if not snapshot.get("input_defaults"):
            raise ValueError("Missing pinned extraction configuration")
        payload.update(copy.deepcopy(snapshot["input_defaults"]))
        payload.update(maxPagesPerCrawl=len(urls), maxResultsPerCrawl=len(urls))
    elif actor != LEGACY_ACTOR_ID:
        raise ValueError("Unsupported prepared actor")
    return payload
