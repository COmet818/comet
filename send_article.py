import hashlib
import io
import os
import re
import smtplib
import ssl
import time
import traceback
from datetime import datetime, timezone
from email.message import EmailMessage
from html import escape
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from ebooklib import epub

OFFICIAL_SECTIONS = {
    "commentisfree": ("https://www.theguardian.com/commentisfree", "The Guardian Opinion"),
    "business": ("https://www.theguardian.com/business", "The Guardian Business"),
    "technology": ("https://www.theguardian.com/technology", "The Guardian Technology"),
}
DOMESTIC_LIST_URL = "https://readen.cn/journals/guardian"
API_SEARCH_URL = "https://content.guardianapis.com/search"
VOCAB_NPEE_URL = "https://raw.githubusercontent.com/mahavivo/english-wordlists/master/NPEE_Wordlist.txt"
VOCAB_HS_URL = "https://raw.githubusercontent.com/mahavivo/english-wordlists/master/Highschool_edited.txt"
JINA_PREFIX = "https://r.jina.ai/"
HISTORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pushed_urls.txt")

MIN_WORDS = 400
MAX_WORDS = 700
FALLBACK_MIN_WORDS = 350
FALLBACK_MAX_WORDS = 780

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

BODY_SELECTORS = [
    "#article-body-blocks",
    "article [data-gu-name='body']",
    "article#article-body",
    "article .content__article-body",
]

TOPIC_GROUPS = {
    "经济": ["economy", "economic", "inflation", "tax", "budget", "market", "trade", "tariff", "growth", "gdp", "wage", "job", "labour", "labor", "prices", "debt", "housing", "spending", "wealth", "pension", "rent", "energy price"],
    "科技": ["technology", " tech ", "artificial intelligence", "ai ", "digital", "internet", "data", "algorithm", "robot", "cyber", "social media", "chip", "platform", "app "],
    "教育": ["education", "school", "student", "university", "college", "teacher", "learning", "curriculum", "exam", "tuition", "graduate"],
    "环境": ["climate", "environment", "carbon", "emission", "global warming", "green", "fossil", "nature", "biodiversity", "pollution", "planet", "renewable"],
    "社会": ["society", "social", "public", "welfare", "health", "nhs", "inequality", "democracy", "policy", "government", "community", "council", "poverty", "care", "housing"],
}

ARGUMENT_MARKERS = [
    "however", "therefore", "thus", "because", "consequently", "nevertheless", "nonetheless",
    "argue", "argument", "suggest", "evidence", "should", "must", "need to", "in fact",
    "for example", "for instance", "rather than", "instead", "the problem", "the point",
    "propose", "reform", "means that", "the reason", "in reality", "on the contrary", "the case is",
    "we should", "we must", "we need", "i believe", "in my view", "it is time", "cannot afford", "should not",
]

OFFTOPIC_KEYWORDS = [
    "football", "premier league", "cricket", "tennis", "celebrity", "fashion", "recipe",
    "wedding", "dating", "baby shower", "lipstick", "restaurant review", "album", "box office",
]

EMAIL_REQUIRED_VARS = (
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASS",
    "MAIL_FROM",
    "KINDLE_EMAIL",
)


def normalize_url(url):
    return url.split("#")[0].split("?")[0].rstrip("/")


def load_history():
    if not os.path.exists(HISTORY_FILE):
        return set()
    with open(HISTORY_FILE, encoding="utf-8") as f:
        return {normalize_url(line.strip()) for line in f if line.strip()}


def save_history_entry(url):
    url = normalize_url(url)
    existing = load_history()
    if url in existing:
        return
    lines = []
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
    lines.append(url)
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines[-1000:]) + "\n")


def fetch_html(url, timeout=25):
    resp = requests.get(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "X-Return-Format": "html",
        },
        timeout=timeout,
    )
    if resp.encoding is None or resp.encoding.lower() == "iso-8859-1":
        resp.encoding = "utf-8"
    print(f"[FETCH] HTTP {resp.status_code}，{len(resp.content)} 字节，{url}", flush=True)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:160]!r}")
    return resp.text


def fetch_official(url, direct_state):
    if direct_state.get("ok") is not False:
        try:
            html = fetch_html(url)
            direct_state["ok"] = True
            return html
        except Exception as exc:
            direct_state["ok"] = False
            print(f"[FETCH] 官方直连不可用（{str(exc)[:90]}），后续官方链接改用 Jina 只读转发", flush=True)
    html = fetch_html(JINA_PREFIX + url)
    time.sleep(2)
    return html


def _clean_paragraphs(p_nodes):
    paragraphs = []
    seen = set()
    for p in p_nodes:
        if p.find_parent(["figure", "figcaption", "aside", "nav", "footer", "li"]):
            continue
        in_promo = False
        for parent in list(p.parents):
            if getattr(parent, "name", None) not in ("div", "section", "form"):
                continue
            attrs_text = " ".join(
                [
                    " ".join(parent.get("class", [])),
                    str(parent.get("id", "")),
                    str(parent.get("data-gu-name", "")),
                    str(parent.get("data-component", "")),
                ]
            ).lower()
            if any(k in attrs_text for k in ("newsletter", "email-signup", "emailsignup", "promotion")):
                in_promo = True
                break
        if in_promo:
            continue
        text = re.sub(r"\s+", " ", p.get_text(" ", strip=False)).strip()
        if not text:
            continue
        low = text.lower()
        if low.startswith("skip past newsletter") or low.startswith("after newsletter promotion") or low.startswith("thank you for your feedback"):
            continue
        if text in seen:
            continue
        seen.add(text)
        paragraphs.append(text)
    return paragraphs


def _extract_common_meta(soup):
    h1 = soup.select_one("h1[data-gu-name='headline']") or soup.select_one("h1") or soup.find("h1")
    title = h1.get_text(" ", strip=True) if h1 else ""
    if not title:
        og_title = soup.select_one('meta[property="og:title"]')
        if og_title and og_title.get("content"):
            title = og_title["content"].strip()
    title = re.sub(r"\s*\|\s*(?:Opinion\s*\|\s*)?The Guardian.*$", "", title).strip()

    author = ""
    author_meta = soup.select_one('meta[name="author"]')
    if author_meta and author_meta.get("content"):
        author = author_meta["content"].strip()
    if not author:
        author_el = soup.select_one("[rel='author']") or soup.select_one('[data-component="meta-byline"]')
        if author_el:
            author = author_el.get_text(" ", strip=True)

    raw_date = ""
    pub_meta = soup.select_one('meta[property="article:published_time"]')
    if pub_meta and pub_meta.get("content"):
        raw_date = pub_meta["content"]
    if not raw_date:
        time_el = soup.select_one("time[datetime]") or soup.select_one("article time")
        if time_el:
            raw_date = time_el.get("datetime") or time_el.get_text(" ", strip=True)
    m = re.search(r"\d{4}-\d{2}-\d{2}", raw_date or "")
    date = m.group(0) if m else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return title, author, date


def extract_article(html):
    soup = BeautifulSoup(html, "lxml")
    title, author, date = _extract_common_meta(soup)
    if not title:
        raise RuntimeError("标题提取失败")

    paragraphs = []
    for selector in BODY_SELECTORS:
        containers = soup.select(selector)
        p_nodes = []
        for c in containers:
            p_nodes.extend([c] if c.name == "p" else c.select("p"))
        cleaned = _clean_paragraphs(p_nodes)
        if cleaned:
            paragraphs = cleaned
            break
    if not paragraphs:
        paragraphs = _clean_paragraphs(soup.select("article p"))
    if not paragraphs:
        raise RuntimeError("官方正文段落提取为空")
    return title, author, date, paragraphs


def extract_domestic_article(html):
    soup = BeautifulSoup(html, "lxml")
    title, author, date = _extract_common_meta(soup)
    container = soup.find("article") or soup.find("main")
    if not container:
        raise RuntimeError("转载页缺少 article 容器")

    paragraphs = []
    seen = set()
    for p in container.find_all("p"):
        if p.find_parent(["figure", "figcaption", "aside", "nav", "footer", "li"]):
            continue
        cls = " ".join(p.get("class", []))
        if "italic" in cls or "text-sm" in cls:
            continue
        t = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
        zh = len(re.findall(r"[\u4e00-\u9fff]", t))
        words = len(t.split())
        if zh >= 3 or words < 5:
            continue
        low = t.lower()
        if low.startswith("have an opinion") or "guardian today" in low or low.startswith("letters to the editor"):
            continue
        if t not in seen:
            seen.add(t)
            paragraphs.append(t)
    if not title or not paragraphs:
        raise RuntimeError("转载正文提取失败（标题或英文段落为空）")
    return title, author or "The Guardian（国内转载）", date, paragraphs


def score_paragraphs(title, paragraphs, level=""):
    text = " ".join(paragraphs)
    wc = sum(len(p.split()) for p in paragraphs)
    if 400 <= wc <= 700:
        wc_score = 40 - abs(wc - 550) * 0.03
    elif FALLBACK_MIN_WORDS <= wc <= FALLBACK_MAX_WORDS:
        wc_score = 24 - abs(wc - 550) * 0.02
    else:
        wc_score = 0

    title_low = f" {title.lower()} "
    body_low = f" {text[:4000].lower()} "
    topic_hits = 0
    for kws in TOPIC_GROUPS.values():
        for kw in kws:
            if kw.strip() in title_low:
                topic_hits += 4
            topic_hits += min(4, body_low.count(kw))
    topic_score = min(25, topic_hits * 0.8)

    offtopic_hits = sum(1 for kw in OFFTOPIC_KEYWORDS if kw in body_low)

    arg_hits = sum(body_low.count(m) for m in ARGUMENT_MARKERS)
    density = arg_hits * 100.0 / max(1, wc)
    arg_score = min(25, density * 8.5)

    words_alpha = re.findall(r"[A-Za-z]+", text)
    long_ratio = sum(1 for w in words_alpha if len(w) >= 9) / max(1, len(words_alpha))
    sents = [s for s in re.split(r"(?<=[.!?])\s+", text) if len(s.split()) >= 3]
    avg_sent = wc / max(1, len(sents))
    sent_penalty = max(0, abs(avg_sent - 21) - 4) * 0.7
    long_penalty = max(0.0, long_ratio - 0.24) * 120 + max(0.0, 0.11 - long_ratio) * 120
    read_score = max(0.0, 10 - sent_penalty - long_penalty)

    bonus = 4.0 if level == "B2" else (2.0 if level == "C1" else 0.0)
    if "the guardian view" in title_low:
        bonus += 12.0
    total = max(0.0, wc_score + topic_score + arg_score + read_score - offtopic_hits * 5 + bonus)
    info = {
        "wc": wc,
        "avg_sent": round(avg_sent, 1),
        "long_ratio": round(long_ratio * 100, 1),
        "arg_per_100w": round(density, 2),
        "topic": round(topic_score, 1),
        "offtopic": offtopic_hits,
    }
    return total, info


def parse_official_links(html, slug):
    soup = BeautifulSoup(html, "lxml")
    pat = re.compile(r"^https://www\.theguardian\.com/" + re.escape(slug) + r"/20\d{2}/[^/]+/[^/]+/[^/]+$")
    links = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith("/"):
            href = "https://www.theguardian.com" + href
        href = normalize_url(href)
        if not pat.match(href):
            continue
        if any(x in href for x in ("/live/", "/gallery/", "/video/", "/interactive/", "/audio/")):
            continue
        if href in seen:
            continue
        seen.add(href)
        links.append(href)
    return links


def select_official_section(slug, history, direct_state, max_fetch=8):
    list_url, label = OFFICIAL_SECTIONS[slug]
    html = fetch_official(list_url, direct_state)
    urls = [u for u in parse_official_links(html, slug) if u not in history]
    print(f"[SELECT] 官方栏目 {slug} 抓到 {len(urls)} 个未推送候选链接", flush=True)
    if not urls:
        return []

    scored = []
    for u in urls[:max_fetch]:
        try:
            art_html = fetch_official(u, direct_state)
            title, author, date, paras = extract_article(art_html)
            if "| letters" in title.lower() or "| letter" in title.lower():
                continue
            s, info = score_paragraphs(title, paras)
            wc = info["wc"]
            print(
                f"[SELECT] 官方候选 得分={s:.1f} 词数={wc} 段数={len(paras)} "
                f"均句长={info['avg_sent']} 长词比={info['long_ratio']}% 论证词频={info['arg_per_100w']} | {title[:70]}",
                flush=True,
            )
            if wc >= 320:
                scored.append((s, u, title, author, date, paras, label))
        except Exception as exc:
            print(f"[SELECT] 跳过候选 {u}：{str(exc)[:120]}", flush=True)
            if "AbuseAlleviationError" in str(exc) or "HTTP 403" in str(exc):
                time.sleep(1)
        valid_400_700 = [x for x in scored if 400 <= sum(len(p.split()) for p in x[5]) <= 700]
        if len(scored) >= 3 and len(valid_400_700) >= 2 and max(x[0] for x in valid_400_700) >= 78:
            break
    return scored


def _card_prelim_score(card_text, title_guess):
    low = card_text.lower()
    if (
        re.search(r"\bletters?\b", low)
        or "review –" in low or "review -" in low or "review:" in low
        or any(k in low for k in ("did you solve", "crossword", "country diary", "blind date", "the quiz"))
    ):
        return None
    m = re.search(r"(\d+)\s*词", card_text)
    wc_hint = int(m.group(1)) if m else 0
    lvl_m = re.search(r"\b(B1|B2|C1)\b", card_text)
    lvl = lvl_m.group(1) if lvl_m else ""

    tags = re.findall(r"#([^\s#]+)", card_text)
    tag_score = 0
    for t in tags:
        if any(g in t for g in ("社会", "科技", "教育", "环境", "经济", "商业")):
            tag_score += 10
    title_bonus = 0
    if "the guardian view" in low:
        title_bonus += 12
    title_low = " " + low + " "
    for kws in TOPIC_GROUPS.values():
        if any(kw.strip() in title_low for kw in kws[:8]):
            title_bonus += 4
    level_score = 8 if lvl == "B2" else (4 if lvl == "C1" else 0)
    if 400 <= wc_hint <= 700:
        wc_score = 20
    elif FALLBACK_MIN_WORDS <= wc_hint <= FALLBACK_MAX_WORDS:
        wc_score = 10
    else:
        return None
    return wc_score + tag_score + level_score + title_bonus, lvl, tags, wc_hint


def select_from_domestic(history):
    print("[SELECT] 切换到国内转载卫报源：readen.cn 卫报频道", flush=True)
    cards = {}
    for page in range(1, 9):
        url = DOMESTIC_LIST_URL if page == 1 else f"{DOMESTIC_LIST_URL}?page={page}"
        try:
            html = fetch_html(url, timeout=20)
        except Exception as exc:
            print(f"[SELECT] 国内列表第 {page} 页抓取失败：{str(exc)[:100]}", flush=True)
            break
        soup = BeautifulSoup(html, "lxml")
        page_new = 0
        for a in soup.find_all("a", href=True):
            href = normalize_url(urljoin(DOMESTIC_LIST_URL, a["href"]))
            if "/articles/" not in href or href in history or href in cards:
                continue
            txt = a.get_text(" ", strip=True)
            prelim = _card_prelim_score(txt, txt)
            if prelim is None:
                continue
            ps, lvl, tags, wc_hint = prelim
            cards[href] = (ps, lvl, tags, wc_hint)
            page_new += 1
        if page_new == 0 and page >= 3:
            break

    ranked = sorted(cards.items(), key=lambda kv: kv[1][0], reverse=True)
    print(f"[SELECT] 国内转载初筛候选 {len(ranked)} 个，准备细查前 14 篇正文", flush=True)
    scored = []
    for u, (ps, lvl, tags, wc_hint) in ranked[:14]:
        try:
            html = fetch_html(u, timeout=20)
            title, author, date, paras = extract_domestic_article(html)
            s, info = score_paragraphs(title, paras, level=lvl)
            wc = info["wc"]
            print(
                f"[SELECT] 国内候选 得分={s:.1f} 词数={wc} 标签={tags} 等级={lvl} "
                f"均句长={info['avg_sent']} 长词比={info['long_ratio']}% | {title[:70]}",
                flush=True,
            )
            if wc >= FALLBACK_MIN_WORDS:
                scored.append((s, u, title, author, date, paras, "The Guardian（国内转载）"))
        except Exception as exc:
            print(f"[SELECT] 国内候选抓取失败 {u}：{str(exc)[:100]}", flush=True)
        time.sleep(0.6)
    return scored


def _pick_best(items):
    in_range = [x for x in items if 400 <= sum(len(p.split()) for p in x[5]) <= 700]
    if in_range:
        return max(in_range, key=lambda x: x[0])
    fallback_range = [
        x for x in items
        if FALLBACK_MIN_WORDS <= sum(len(p.split()) for p in x[5]) <= FALLBACK_MAX_WORDS
    ]
    if fallback_range:
        return max(fallback_range, key=lambda x: x[0])
    return None


def select_via_api_section(section, history):
    key = os.environ.get("GUARDIAN_API_KEY", "").strip()
    if not key:
        return []
    label = OFFICIAL_SECTIONS[section][1]
    resp = requests.get(
        API_SEARCH_URL,
        params={
            "api-key": key,
            "section": section,
            "show-fields": "body,byline,wordcount",
            "page-size": 30,
            "order-by": "newest",
        },
        timeout=25,
    )
    print(f"[API] 官方 API 栏目 {section}: HTTP {resp.status_code}", flush=True)
    if resp.status_code != 200:
        raise RuntimeError(f"官方 API {section} 返回 HTTP {resp.status_code}: {resp.text[:150]!r}")
    results = resp.json().get("response", {}).get("results", [])

    scored = []
    for it in results:
        url = normalize_url(it.get("webUrl", ""))
        if not url or url in history:
            continue
        raw_title = it.get("webTitle", "")
        if re.search(r"\|\s*Letters?$", raw_title, re.I):
            continue
        f = it.get("fields", {}) or {}
        body_html = f.get("body") or ""
        wc_api = int(f.get("wordcount") or 0)
        if wc_api and not (FALLBACK_MIN_WORDS - 40 <= wc_api <= FALLBACK_MAX_WORDS + 40):
            continue
        if not body_html:
            continue
        soup = BeautifulSoup(body_html, "lxml")
        paras = _clean_paragraphs(soup.find_all("p"))
        title = re.sub(r"\s*\|\s*(?:Opinion\s*\|\s*)?The Guardian.*$", "", raw_title).strip()
        wc = sum(len(p.split()) for p in paras)
        if len(paras) < 4 or wc < FALLBACK_MIN_WORDS:
            continue
        date = (it.get("webPublicationDate") or "")[:10] or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        author = f.get("byline") or ""
        s, info = score_paragraphs(title, paras)
        print(
            f"[SELECT] 官方API候选({section}) 得分={s:.1f} 词数={wc} 段数={len(paras)} "
            f"均句长={info['avg_sent']} 长词比={info['long_ratio']}% | {title[:70]}",
            flush=True,
        )
        scored.append((s, url, title, author, date, paras, label))

    print(f"[SELECT] 官方 API 栏目 {section} 共筛出 {len(scored)} 篇候选正文", flush=True)
    return scored


def choose_article():
    history = load_history()
    print(f"[SELECT] 已推送历史记录 {len(history)} 篇（将自动跳过）", flush=True)

    if os.environ.get("GUARDIAN_API_KEY", "").strip():
        try:
            opinion_api = select_via_api_section("commentisfree", history)
            chosen = _pick_best(opinion_api)
            if chosen is None:
                print("[SELECT] 官方 API Opinion 无 400–700 词合适候选，降级官方 API 经济/科技", flush=True)
                econ_tech_api = []
                for sec in ("business", "technology"):
                    try:
                        econ_tech_api.extend(select_via_api_section(sec, history))
                    except Exception as exc:
                        print(f"[SELECT] 官方 API {sec} 失败：{str(exc)[:120]}", flush=True)
                chosen = _pick_best(econ_tech_api)
            if chosen is not None:
                score, url, title, author, date, paras, source = chosen
                print(f"[SELECT] 最终选定：来源={source}（官方API），URL={url}，标题={title!r}，词数={sum(len(p.split()) for p in paras)}，得分={score:.1f}", flush=True)
                return title, author, date, paras, source, url
        except Exception as exc:
            print(f"[SELECT] 官方 API 抓取异常：{str(exc)[:150]}，尝试后续备用通道", flush=True)
    else:
        print("[SELECT] 未配置 GUARDIAN_API_KEY，使用网页备用抓取", flush=True)

    direct_state = {"ok": True}

    opinion = []
    try:
        opinion = select_official_section("commentisfree", history, direct_state, max_fetch=8)
    except Exception as exc:
        print(f"[SELECT] 卫报官方 Opinion 列表/抓取异常：{str(exc)[:150]}", flush=True)

    chosen = _pick_best(opinion)
    if chosen is None:
        print("[SELECT] Opinion 未选出 400–700 词合适文章，降级卫报经济/科技栏目", flush=True)
        econ_tech = []
        for slug in ("business", "technology"):
            try:
                econ_tech.extend(select_official_section(slug, history, direct_state, max_fetch=5))
            except Exception as exc:
                print(f"[SELECT] 官方栏目 {slug} 抓取失败：{str(exc)[:120]}", flush=True)
        chosen = _pick_best(econ_tech)

    if chosen is None:
        domestic = select_from_domestic(history)
        chosen = _pick_best(domestic)
        if chosen is None and opinion:
            chosen = _pick_best(opinion)

    if chosen is None:
        raise RuntimeError("所有来源均未选出符合词数（约 400–700 词）且正文完整、未推送过的候选文章")

    score, url, title, author, date, paras, source = chosen
    print(f"[SELECT] 最终选定：来源={source}，URL={url}，标题={title!r}，词数={sum(len(p.split()) for p in paras)}，得分={score:.1f}", flush=True)
    return title, author, date, paras, source, url


def _fetch_word_set(url):
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=20)
    resp.encoding = "utf-8"
    if resp.status_code != 200:
        raise RuntimeError(f"词表下载失败 HTTP {resp.status_code}: {url}")
    words = set()
    for line in resp.text.splitlines():
        line = line.strip()
        if not line:
            continue
        first = line.split()[0].strip().lower()
        if re.fullmatch(r"[a-z]{3,}", first):
            words.add(first)
    return words


def load_core_vocab():
    try:
        npee = _fetch_word_set(VOCAB_NPEE_URL)
        hs = _fetch_word_set(VOCAB_HS_URL)
        core = npee - hs
        forms = set()
        for w in core:
            forms.add(w)
            forms.update([w + "s", w + "es", w + "ed", w + "d", w + "ing"])
            if w.endswith("e") and len(w) > 3:
                forms.update([w[:-1] + "ing", w[:-1] + "ed"])
            if w.endswith("y") and len(w) > 3 and w[-2] not in "aeiou":
                forms.update([w[:-1] + "ies", w[:-1] + "ied"])
            if len(w) >= 4 and w[-1] not in "aeiouwxy" and w[-2] in "aeiou" and w[-3] not in "aeiou":
                forms.update([w + w[-1] + "ed", w + w[-1] + "ing"])
        forms = {f for f in forms if len(f) >= 3}
        print(f"[VOCAB] 考研大纲词 {len(npee)}，剔除高中基础词后核心词 {len(core)}，含常见词形变化共 {len(forms)} 个匹配形", flush=True)
        return forms
    except Exception as exc:
        print(f"[VOCAB] 核心词表加载失败（降级不加粗继续推送）：{str(exc)[:120]}", flush=True)
        return None


def _render_paragraph_html(text, vocab_forms):
    if not vocab_forms:
        return escape(text), 0
    parts = re.split(r"([A-Za-z]+)", text)
    out = []
    hits = 0
    for i, seg in enumerate(parts):
        if not seg:
            continue
        if i % 2 == 1 and seg.lower() in vocab_forms:
            out.append(f"<b>{escape(seg)}</b>")
            hits += 1
        else:
            out.append(escape(seg))
    return "".join(out), hits


def build_epub(title, source, date, paragraphs, source_url="", vocab_forms=None):
    word_count = sum(len(p.split()) for p in paragraphs)
    full_title = f"{date} | {title} | 约 {word_count} 词"

    book = epub.EpubBook()
    book.set_identifier("guardian-" + hashlib.md5(full_title.encode("utf-8")).hexdigest()[:12])
    book.set_title(full_title)
    book.set_language("en")
    book.add_metadata("DC", "source", source)
    book.add_metadata("DC", "date", date)
    book.add_metadata("DC", "description", f"来源：{source}；日期：{date}；词数：约 {word_count} 词")

    css = epub.EpubItem(
        uid="style",
        file_name="style.css",
        media_type="text/css",
        content=(
            "body { font-family: serif; line-height: 1.6; margin: 1em; }"
            "h1 { font-size: 1.4em; line-height: 1.35; margin-bottom: 0.6em; }"
            ".meta { color: #555; font-size: 0.9em; margin-bottom: 1.2em; }"
            "b, strong { font-weight: bold; }"
            "p { margin: 0 0 1em 0; text-align: left; }"
        ).encode("utf-8"),
    )
    book.add_item(css)

    meta_line = f"{escape(source)} · {escape(date)} · 约 {word_count} 词"
    if vocab_forms:
        meta_line += " · 加粗为考研核心词"
    body_parts = [
        f"<h1>{escape(full_title)}</h1>",
        f"<p class=\"meta\">{meta_line}</p>",
    ]
    if source_url:
        body_parts.append(f"<p class=\"meta\">原文：<a href=\"{escape(source_url)}\">{escape(source_url)}</a></p>")
    total_bold = 0
    for p in paragraphs:
        p_html, hits = _render_paragraph_html(p, vocab_forms)
        total_bold += hits
        body_parts.append(f"<p>{p_html}</p>")
    if vocab_forms:
        print(f"[VOCAB] 本文加粗核心词（含词形变化）共 {total_bold} 处，约占正文词数 {total_bold * 100.0 / max(1, word_count):.1f}%", flush=True)

    chapter = epub.EpubHtml(title=full_title, file_name="article.xhtml", lang="en")
    chapter.content = "\n".join(body_parts)
    chapter.add_item(css)
    book.add_item(chapter)

    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", chapter]

    buf = io.BytesIO()
    epub.write_epub(buf, book)
    return buf.getvalue()


def _deliver_message(server, msg):
    refused = server.send_message(msg)
    refused_keys = {str(k).lower() for k in refused} if refused else set()
    if refused_keys:
        raise RuntimeError(f"SMTP 服务器拒绝收件人: {sorted(refused_keys)}")


def send_email(epub_bytes, title):
    missing = [k for k in EMAIL_REQUIRED_VARS if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f"缺少必需的环境变量 Secrets: {', '.join(missing)}")

    smtp_host = os.environ["SMTP_HOST"].strip()
    primary_port = int(os.environ["SMTP_PORT"].strip())
    smtp_user = os.environ["SMTP_USER"]
    smtp_pass = os.environ["SMTP_PASS"]
    mail_from = os.environ["MAIL_FROM"].strip()
    kindle_email = os.environ["KINDLE_EMAIL"].strip()

    date_match = re.search(r"\d{4}-\d{2}-\d{2}", title)
    filename = f"guardian-{date_match.group(0) if date_match else 'article'}.epub"

    msg = EmailMessage()
    msg["Subject"] = title
    msg["From"] = mail_from
    msg["To"] = kindle_email
    msg.set_content(f"{title}\n\nSee attached EPUB.")
    msg.add_attachment(epub_bytes, maintype="application", subtype="epub+zip", filename=filename)

    context = ssl.create_default_context()
    ssl_error = None
    try:
        with smtplib.SMTP_SSL(smtp_host, primary_port, timeout=30, context=context) as server:
            server.login(smtp_user, smtp_pass)
            _deliver_message(server, msg)
        result = f"成功（SMTP_SSL {smtp_host}:{primary_port}）"
        print(f"[SMTP] SMTP 发送结果: {result}", flush=True)
        return result
    except Exception as exc:
        ssl_error = f"{type(exc).__name__}: {exc}"
        print(f"[SMTP] SMTP_SSL 发送失败: {ssl_error}；改试 STARTTLS 587", flush=True)

    fallback_port = 587 if primary_port in (465, 587) else primary_port
    try:
        with smtplib.SMTP(smtp_host, fallback_port, timeout=30) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(smtp_user, smtp_pass)
            _deliver_message(server, msg)
        result = f"成功（STARTTLS {smtp_host}:{fallback_port}）"
        print(f"[SMTP] SMTP 发送结果: {result}", flush=True)
        return result
    except Exception as tls_exc:
        raise RuntimeError(
            f"SMTP 两次发送均失败；SMTP_SSL({primary_port}) 根因: {ssl_error}；"
            f"STARTTLS({fallback_port}) 根因: {type(tls_exc).__name__}: {tls_exc}"
        ) from tls_exc


def main():
    stage = "选文与抓取"
    try:
        title, author, date, paragraphs, source, url = choose_article()
        full_title = f"{date} | {title} | 约 {sum(len(p.split()) for p in paragraphs)} 词"

        stage = "EPUB 生成"
        vocab_forms = load_core_vocab()
        epub_bytes = build_epub(title, source, date, paragraphs, url, vocab_forms)
        print(f"[EPUB] 生成成功：{len(epub_bytes)} 字节，正文段落数={len(paragraphs)}，词数={sum(len(p.split()) for p in paragraphs)}")

        stage = "SMTP 发送"
        send_email(epub_bytes, full_title)

        save_history_entry(url)
        print(f"[SELECT] 已写入推送历史: {url}")
    except Exception as exc:
        print(f"\n========== 失败诊断 ==========")
        print(f"失败阶段: {stage}")
        print(f"根因信息: {type(exc).__name__}: {exc}")
        traceback.print_exc()
        raise SystemExit(1)


if __name__ == "__main__":
    main()
