import asyncio, re, yaml
from pathlib import Path
from typing import List, Dict, Optional, Any
from slugify import slugify
from playwright.async_api import async_playwright, Page, Browser, TimeoutError as PWTimeout

BASE = "https://www.jointaro.com"
COMPANIES_INDEX = f"{BASE}/interviews/companies/"

# -------- utils --------
def dedup(seq: List[Any]) -> List[Any]:
    seen: set[Any] = set()
    out: List[Any] = []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out

def norm_diff(text: Optional[str]) -> Optional[str]:
    if not text: return None
    m = re.search(r"\b(Easy|Medium|Hard)\b", text, re.I)
    return m.group(1).capitalize() if m else None

def get_existing_company_slugs(out_dir: Path) -> set[str]:
    """
    Return the set of company slugs that already have a YAML file in out_dir.
    We assume files are named <slug>.yaml (as in write_company_yaml).
    """
    if not out_dir.exists():
        return set()
    return {p.stem for p in out_dir.glob("*.yaml") if p.is_file()}

# -------- scrolling helpers --------
async def scroll_to_bottom(page: Page, max_steps: int = 30, pause_ms: int = 600):
    last_height = 0
    for _ in range(max_steps):
        h = await page.evaluate("document.body.scrollHeight")
        if h == last_height:
            break
        last_height = h
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await page.wait_for_timeout(pause_ms)

# -------- extractors --------
async def get_all_company_slugs(page: Page) -> List[str]:
    await page.goto(COMPANIES_INDEX, wait_until="networkidle", timeout=60_000)
    await scroll_to_bottom(page)
    hrefs = await page.eval_on_selector_all(
        "a[href*='/interviews/companies/']",
        "els => els.map(e => e.href)"
    )
    slugs: List[str] = []
    for href in hrefs:
        # expect .../interviews/companies/<slug>[/]
        m = re.search(r"/interviews/companies/([^/?#]+)/?", href)
        if m:
            slugs.append(m.group(1))
    return dedup(slugs)

async def get_question_links_for_company(page: Page, company_slug: str) -> List[str]:
    url = f"{BASE}/interviews/companies/{company_slug}/"
    await page.goto(url, wait_until="networkidle", timeout=60_000)
    await scroll_to_bottom(page)
    hrefs = await page.eval_on_selector_all(
        "a[href*='/interviews/questions/']",
        "els => els.map(e => e.href)"
    )
    # ensure company param present (some links already include ?company=)
    out: List[str] = []
    for href in hrefs:
        if "/interviews/questions/" in href:
            if "company=" not in href:
                sep = "&" if "?" in href else "?"
                href = f"{href}{sep}company={company_slug}"
            out.append(href)
    return dedup(out)

async def get_total_questions_for_taro_75(page: Page):
    url = f"{BASE}/interviews/taro-75"
    await page.goto(url, wait_until="networkidle", timeout=60_000)
    await scroll_to_bottom(page)
    hrefs = await page.eval_on_selector(
        "a[href*='/interviews/questions/']",
        "els => els.map(e => e.href)"
    )
    
    out: list[str] = []
    for href in hrefs:
            out.append(href)
    return dedup(out)


async def parse_question(page: Page) -> Dict[str, Any]:
    # title
    title = (await page.text_content("h1", timeout=10_000)) or ""
    title = title.strip()
    # difficulty (search anywhere)
    blob = (await page.text_content("main, body", timeout=10_000)) or ""
    difficulty = norm_diff(blob)
    # topics: try chips/tags or “Topics:” label neighbors
    topics = await page.eval_on_selector_all(
        "a[href*='/interviews/topics/'], .chip, .tag",
        "els => els.map(e => e.textContent.trim()).filter(Boolean)"
    )
    topics = dedup([re.sub(r"\s+", " ", t) for t in (topics or [])])[:6]
    # full text
    full_text = (await page.text_content("main, article, .content, .prose", timeout=10_000)) or blob
    full_text = re.sub(r"\n{3,}", "\n\n", full_text.strip())

    # short description (first sentence or two)
    sentences = re.split(r"(?<=[.!?])\s+", full_text)
    short = " ".join(sentences[:2]).strip()[:300] if sentences else None

    return {
        "title": title,
        "difficulty": difficulty,
        "topics": topics,
        "shortDescription": short,
        "fullExplanation": full_text
    }

# -------- scrape one company --------
async def scrape_company(browser: Browser, company_slug: str, max_questions: Optional[int], concurrency: int, delay_ms: int) -> Dict[str, Any]:
    context = await browser.new_context()
    list_page = await context.new_page()

    qlinks = await get_question_links_for_company(list_page, company_slug)
    if max_questions:
        qlinks = qlinks[:max_questions]

    sem = asyncio.Semaphore(concurrency)
    results: List[Dict[str, str]] = []

    async def worker(qurl: str):
        async with sem:
            p = await context.new_page()
            try:
                await p.goto(qurl, wait_until="networkidle", timeout=60_000)
                q: Dict[str, Any] = await parse_question(p)
                if not q.get("title"):
                    return
                q["id"] = slugify(text=q["title"])
                q["companies"] = [company_slug]
                q["reference_url"] = qurl
                # normalize difficulty capitalization
                if q.get("difficulty"):
                    q["difficulty"] = q["difficulty"].capitalize()
                results.append(q)
                await asyncio.sleep(delay_ms / 1000)
            except PWTimeout:
                pass
            finally:
                await p.close()

    await asyncio.gather(*(worker(u) for u in qlinks))
    await list_page.close()
    await context.close()

    return {
        "company": company_slug.replace("-", " ").title(),
        "slug": company_slug,
        "roles": [],
        "locale_support": ["en"],
        "questions": results
    }
# -------- get Taro 75 questions --------
async def scrape_taro_75(browser: Browser, concurrency: int, delay_ms: int) -> Dict[str, Any]:
    context = await browser.new_context()
    page = await context.new_page()
    qlinks = await get_total_questions_for_taro_75(page)
    print(f"Found {len(qlinks)} Taro 75 questions")
    return {}
# -------- write YAML --------
def write_company_yaml(doc: Dict[str, Any], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{doc['slug']}.yaml"
    with path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(doc, f, sort_keys=False, allow_unicode=True, width=1000)
    return path

# -------- main --------
async def main(companies: Optional[List[str]] = None, out_dir: str = "../data/companies",
               max_companies: Optional[int] = None, max_questions: Optional[int] = None,
               concurrency: int = 4, delay_ms: int = 400,
               skip_existing: bool = True, list_existing: bool = False):
    out_path = Path(out_dir)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context()
        page = await context.new_page()

        # if not companies:
        #     slugs = await get_all_company_slugs(page)
        # else:
        #     slugs = companies
        # if max_companies:
        #     slugs = slugs[:max_companies]
        # await page.close()
        # await context.close()

        # existing = get_existing_company_slugs(out_path)

        # if list_existing:
        #     if existing:
        #         print("Existing company YAMLs:", ", ".join(sorted(existing)),len(existing))
        #     else:
        #         print("No existing company YAMLs found.")
        #     await browser.close()
        #     return
        
        # if skip_existing:
        #     pending = [s for s in slugs if s not in existing]
        #     skipped = [s for s in slugs if s in existing]
        #     if skipped:
        #         print(f"Skipping (already built): {', '.join(skipped)}")
        #     slugs = pending
        # for slug in slugs:
        #     print(f"→ Scraping company: {slug}")
        #     doc = await scrape_company(browser, slug, max_questions=max_questions,
        #                                concurrency=concurrency, delay_ms=delay_ms)
        #     p = write_company_yaml(doc, out_path)
        #     print(f"   ✓ {slug}: {len(doc['questions'])} questions → {p}")
        taro = await scrape_taro_75(browser, concurrency=concurrency, delay_ms=delay_ms)
        print(f"Total Taro 75 questions: {len(taro)}")
        
        await browser.close()

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Scrape Jointaro Interviews (Playwright, Python) → YAML per company")
    ap.add_argument("--companies", nargs="*", help="Company slugs (default: auto-discover)")
    ap.add_argument("--skip-existing", action="store_true", default=True,
                help="Skip companies that already have a YAML file (default: True)")
    ap.add_argument("--force", action="store_true",
                help="Rebuild even if YAML exists (overrides --skip-existing)")
    ap.add_argument("--list-existing", action="store_true",
                help="Print the list of companies that already have YAML and exit")
    ap.add_argument("--out", default="../data/companies", help="Output dir")
    ap.add_argument("--max-companies", type=int, default=None)
    ap.add_argument("--max-questions", type=int, default=None)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--delay-ms", type=int, default=400, help="Delay between question fetches (ms)")
    args = ap.parse_args()
    asyncio.run(main(args.companies, args.out, args.max_companies, args.max_questions, args.concurrency, args.delay_ms,skip_existing=args.skip_existing and not args.force,list_existing=args.list_existing))
