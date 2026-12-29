import hashlib
import io
import os
import re
import smtplib
import ssl
import sys
import traceback
from datetime import datetime, timezone
from email.message import EmailMessage
from html import escape

import requests
from bs4 import BeautifulSoup
from ebooklib import epub

ARTICLE_URL = (
    "https://www.theguardian.com/commentisfree/2026/dec/29/"
    "80-generation-hope-had-it-all-wealth-health-polly-toynbee"
)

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

EMAIL_REQUIRED_VARS = (
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASS",
    "MAIL_FROM",
    "KINDLE_EMAIL",
)


def fetch_html(url):
    resp = requests.get(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "X-Return-Format": "html",
        },
        timeout=30,
    )
    print(f"[FETCH] 抓取状态: HTTP {resp.status_code}，响应字节数: {len(resp.content)}，URL: {url}")
    if resp.status_code != 200:
        raise RuntimeError(
            f"抓取返回非 200 状态码 HTTP {resp.status_code}，"
            f"响应前 200 字符: {resp.text[:200]!r}"
        )
    return resp.text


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

        text = re.sub(r"\s+", " ", p.get_text("", strip=False)).strip()
        if not text:
            continue
        low = text.lower()
        if (
            low.startswith("skip past newsletter")
            or low.startswith("after newsletter promotion")
            or low.startswith("thank you for your feedback")
        ):
            continue
        if text in seen:
            continue
        seen.add(text)
        paragraphs.append(text)
    return paragraphs


def extract_article(html):
    soup = BeautifulSoup(html, "lxml")

    title = ""
    h1 = soup.select_one("h1[data-gu-name='headline']") or soup.select_one("article h1") or soup.find("h1")
    if h1:
        title = h1.get_text(" ", strip=True)
    if not title:
        og_title = soup.select_one('meta[property="og:title"]')
        if og_title and og_title.get("content"):
            title = og_title["content"].strip()
    if not title and soup.title:
        title = soup.title.get_text(" ", strip=True)
    title = re.sub(r"\s*\|\s*(?:Opinion\s*\|\s*)?The Guardian.*$", "", title).strip()
    if not title:
        raise RuntimeError("标题提取失败：og:title、h1、<title> 均为空")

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
    date_match = re.search(r"\d{4}-\d{2}-\d{2}", raw_date or "")
    date = date_match.group(0) if date_match else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not date_match:
        print(f"[EXTRACT] 未取到原始发布日期，回退使用当天 UTC 日期: {date}")

    candidate_results = []
    for selector in BODY_SELECTORS:
        containers = soup.select(selector)
        p_nodes = []
        for c in containers:
            p_nodes.extend([c] if c.name == "p" else c.select("p"))
        cleaned = _clean_paragraphs(p_nodes)
        preview = (cleaned[0][:77] + "...") if cleaned and len(cleaned[0]) > 80 else (cleaned[0] if cleaned else "(空)")
        print(
            f"[EXTRACT] 候选选择器 {selector!r}: 容器数={len(containers)}，"
            f"有效段落数={len(cleaned)}，首段预览={preview!r}"
        )
        candidate_results.append((selector, cleaned))

    chosen_selector = None
    paragraphs = []
    for selector, cleaned in candidate_results:
        if cleaned:
            chosen_selector = selector
            paragraphs = cleaned
            break

    if not paragraphs:
        paragraphs = _clean_paragraphs(soup.select("article p"))
        print(f"[EXTRACT] 保底选择器 'article p': 有效段落数={len(paragraphs)}")
        chosen_selector = "article p" if paragraphs else None

    print(f"[EXTRACT] 标题={title!r}，作者={author or '(未取到)'}，日期={date}，采用选择器={chosen_selector!r}")
    if not paragraphs:
        raise RuntimeError("正文提取失败：候选选择器与保底 article p 均无有效正文段落")

    return title, author, date, paragraphs


def build_epub(title, source, date, paragraphs):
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
            "p { margin: 0 0 1em 0; text-align: left; }"
        ).encode("utf-8"),
    )
    book.add_item(css)

    body_parts = [
        f"<h1>{escape(full_title)}</h1>",
        f"<p class=\"meta\">{escape(source)} · {escape(date)} · 约 {word_count} 词</p>",
    ]
    body_parts.extend(f"<p>{escape(p)}</p>" for p in paragraphs)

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
    msg.add_attachment(
        epub_bytes,
        maintype="application",
        subtype="epub+zip",
        filename=filename,
    )

    context = ssl.create_default_context()
    ssl_error = None
    try:
        with smtplib.SMTP_SSL(smtp_host, primary_port, timeout=30, context=context) as server:
            server.login(smtp_user, smtp_pass)
            _deliver_message(server, msg)
        result = f"成功（SMTP_SSL {smtp_host}:{primary_port}）"
        print(f"[SMTP] SMTP 发送结果: {result}")
        return result
    except Exception as exc:
        ssl_error = f"{type(exc).__name__}: {exc}"
        print(f"[SMTP] SMTP_SSL 465/{primary_port} 发送失败: {ssl_error}；改试 STARTTLS 587")

    fallback_port = 587 if primary_port in (465, 587) else primary_port
    try:
        with smtplib.SMTP(smtp_host, fallback_port, timeout=30) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(smtp_user, smtp_pass)
            _deliver_message(server, msg)
        result = f"成功（STARTTLS {smtp_host}:{fallback_port}）"
        print(f"[SMTP] SMTP 发送结果: {result}")
        return result
    except Exception as tls_exc:
        raise RuntimeError(
            f"SMTP 两次发送均失败；SMTP_SSL({primary_port}) 根因: {ssl_error}；"
            f"STARTTLS({fallback_port}) 根因: {type(tls_exc).__name__}: {tls_exc}"
        ) from tls_exc


def main():
    stage = "抓取 (fetch_html)"
    try:
        try:
            html = fetch_html(ARTICLE_URL)
            fetch_status = "HTTP 200（直连）"
        except Exception as direct_exc:
            print(f"[FETCH] 直连未成功（{type(direct_exc).__name__}: {direct_exc}），回退 Jina Reader 只读转发获取同一篇文章")
            html = fetch_html("https://r.jina.ai/" + ARTICLE_URL)
            fetch_status = "HTTP 200（经 Jina Reader 转发）"

        stage = "正文提取 (extract_article)"
        title, author, date, paragraphs = extract_article(html)
        word_count = sum(len(p.split()) for p in paragraphs)

        stage = "EPUB 生成 (build_epub)"
        source = "The Guardian Opinion" + (f" · {author}" if author else "")
        full_title = f"{date} | {title} | 约 {word_count} 词"
        epub_bytes = build_epub(title, source, date, paragraphs)
        print(f"[EPUB] EPUB 字节数: {len(epub_bytes)}，EPUB 标题: {full_title}")

        stage = "SMTP 发送 (send_email)"
        smtp_result = send_email(epub_bytes, full_title)

        print("===== 运行结果汇总 =====")
        print(f"抓取状态: {fetch_status}")
        print(f"正文段落数: {len(paragraphs)}")
        print(f"词数: {word_count}")
        print(f"EPUB 字节数: {len(epub_bytes)}")
        print(f"SMTP 发送结果: {smtp_result}")
    except Exception as exc:
        print("===== 运行失败 =====", file=sys.stderr)
        print(f"失败阶段: {stage}", file=sys.stderr)
        print(f"根因类型: {type(exc).__name__}", file=sys.stderr)
        print(f"根因信息: {exc}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
