"""Mirror publicly visible, owner-authored FITOSPA VK posts to static HTML."""
from __future__ import annotations
import argparse
import datetime as dt
import html
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

DOMAIN = "fitospa_art"
VK = "https://vk.ru/" + DOMAIN
SITE = "https://fitospa-art.ru"
API = "https://api.vk.com/method/wall.get"
VERSION = "5.199"
MAX_POSTS = 10000
MOSCOW = dt.timezone(dt.timedelta(hours=3))
SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"
URL_RE = re.compile(r'https?://[^\s<>"]+')
PHOTO_SUFFIXES = ("userapi.com", "vkuserphoto.ru", "vk-cdn.net", "vk.com", "vk.ru")
PHOTO_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}


def esc(value):
    return html.escape(str(value), quote=True)


def api_page(token, offset):
    data = urllib.parse.urlencode({
        "access_token": token, "v": VERSION, "domain": DOMAIN,
        "filter": "owner", "count": 100, "offset": offset,
    }).encode()
    request = urllib.request.Request(API, data=data, headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "FITOSPA-blog-sync/1.0",
    })
    # Never log the request, response body, or token.
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            body = json.load(response)
    except Exception as exc:
        raise RuntimeError("VK API request failed (" + type(exc).__name__ + ")") from None
    if "error" in body:
        code = body.get("error", {}).get("error_code", "unknown")
        raise RuntimeError(f"VK API error {code}; check the service token and public wall access")
    result = body.get("response")
    if not isinstance(result, dict) or not isinstance(result.get("items"), list) or not isinstance(result.get("count"), int):
        raise RuntimeError("Unexpected VK response; no content was changed")
    return result


def fetch_all(token):
    pages, offset, expected = [], 0, None
    while True:
        result = api_page(token, offset)
        count, items = result["count"], result["items"]
        if count < 0 or count > MAX_POSTS:
            raise RuntimeError("Wall size unavailable or exceeds safety limit")
        if expected is None:
            expected = count
        elif count != expected:
            raise RuntimeError("Wall changed during pagination; retry on next run")
        pages.extend(items)
        offset += len(items)
        if offset >= expected:
            break
        if not items:
            raise RuntimeError("Incomplete VK response; preserving the published blog")
        time.sleep(.4)
    unique = {(p.get("owner_id"), p.get("id")) for p in pages}
    # A moved/pinned post can cause a duplicate while paginating.
    if len(unique) < expected:
        raise RuntimeError("Incomplete or duplicate wall snapshot; preserving the published blog")
    return pages


def public_photo_url(url):
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    return (parsed.scheme == "https" and not parsed.username and not parsed.password
            and parsed.port in (None, 443) and any(host == s or host.endswith("." + s) for s in PHOTO_SUFFIXES)
            and not any(k.lower() in {"access_token", "token", "authorization"} for k, _ in urllib.parse.parse_qsl(parsed.query)))


class SafePhotoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_photo_url(newurl):
            raise ValueError("Unsafe photo redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def save_photo(photo, post_id, previous, target):
    photo_id = photo.get("id")
    if type(photo_id) is not int or photo_id < 1:
        return None
    key = f"{post_id}-{photo_id}"
    for ext in PHOTO_TYPES.values():
        existing = previous / (key + ext)
        if existing.is_file():
            shutil.copyfile(existing, target / existing.name)
            return "/blog/photos/" + existing.name
    variants = []
    for s in photo.get("sizes", []):
        try:
            url = s.get("url", "")
            width, height = int(s.get("width", 0)), int(s.get("height", 0))
            if public_photo_url(url):
                variants.append((width * height, url))
        except (ValueError, TypeError):
            continue
    # Prefer a readable, reasonably sized rendition.
    for _, url in sorted(variants, key=lambda v: abs(v[0] - 1_500_000))[:2]:
        try:
            opener = urllib.request.build_opener(SafePhotoRedirect())
            req = urllib.request.Request(url, headers={"User-Agent": "FITOSPA-blog-sync/1.0"})
            with opener.open(req, timeout=12) as res:
                ext = PHOTO_TYPES.get(res.headers.get_content_type())
                if not ext or not public_photo_url(res.geturl()):
                    continue
                content = res.read(8 * 1024 * 1024 + 1)
            if not content or len(content) > 8 * 1024 * 1024:
                continue
            # Reject a mislabeled HTML or script response.
            signatures = (content.startswith(b"\xff\xd8\xff"), content.startswith(b"\x89PNG\r\n\x1a\n"),
                          content.startswith(b"RIFF") and content[8:12] == b"WEBP")
            if not signatures[list(PHOTO_TYPES.values()).index(ext)]:
                continue
            filename = key + ext
            (target / filename).write_bytes(content)
            return "/blog/photos/" + filename
        except Exception:
            continue
    return None


def normalize(raw, previous, target, expected_owner=None, fetch_photos=True):
    by_id = {}
    owners = {p.get("owner_id") for p in raw}
    if raw and (len(owners) != 1 or type(next(iter(owners))) is not int or next(iter(owners)) >= 0):
        raise RuntimeError("Expected one VK community wall, not personal or mixed posts")
    owner = next(iter(owners), expected_owner)
    if expected_owner is not None and owner != expected_owner:
        raise RuntimeError("VK community ID changed; verify the source before publishing")
    for p in raw:
        if (p.get("is_private") or p.get("is_deleted") or p.get("is_archived") or p.get("is_donut")
                or (p.get("donut") or {}).get("is_donut") or p.get("post_type", "post") not in ("post", "copy")):
            continue
        # Never copy other authors' comments or reposted payloads. Only the wall owner's public post text/photos.
        if p.get("from_id", owner) != owner:
            continue
        post_id = p.get("id")
        stamp = p.get("date")
        if type(post_id) is not int or post_id < 1 or type(stamp) is not int or stamp < 1:
            raise RuntimeError("Invalid post ID or date")
        date = dt.datetime.fromtimestamp(stamp, MOSCOW)
        if date > dt.datetime.now(MOSCOW) + dt.timedelta(minutes=5):
            continue
        text = p.get("text", "")
        if not isinstance(text, str):
            raise RuntimeError("Unexpected post text")
        # Don't republish additional payloads (e.g. music, video, someone else's repost).
        attachments = p.get("attachments") or []
        images = []
        if fetch_photos:
            for a in attachments[:10]:
                if a.get("type") == "photo" and isinstance(a.get("photo"), dict):
                    path = save_photo(a["photo"], post_id, previous, target)
                    if path:
                        images.append(path)
        text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")
        title = first[:100].rstrip() + ("…" if len(first) > 100 else "") if first else f"Публикация FITOSPA · {date:%d.%m.%Y}"
        by_id[post_id] = {
            "id": post_id, "owner_id": owner, "date": date.isoformat(), "title": title,
            "text": text, "images": list(dict.fromkeys(images)),
            "source": f"https://vk.ru/wall{owner}_{post_id}",
            "path": f"/blog/vk{owner}_{post_id}.html",
        }
    return owner, sorted(by_id.values(), key=lambda p: (p["date"], p["id"]), reverse=True)


def linkify(text):
    pieces, pos = [], 0
    for match in URL_RE.finditer(text):
        pieces.append(esc(text[pos:match.start()]))
        url = match.group().rstrip(".,;:!?)]}")
        tail = match.group()[len(url):]
        try:
            valid = urllib.parse.urlsplit(url)
            ok = valid.scheme in ("http", "https") and valid.hostname and not valid.username and not valid.password
        except ValueError:
            ok = False
        pieces.append(f'<a href="{esc(url)}" rel="noopener noreferrer">{esc(url)}</a>{esc(tail)}' if ok else esc(match.group()))
        pos = match.end()
    pieces.append(esc(text[pos:]))
    return "".join(pieces)


def text_paragraphs(text):
    return "".join("<p>" + linkify(p).replace("\n", "<br>") + "</p>" for p in re.split(r"\n\s*\n", text) if p.strip())


def preview(text, size=240):
    normalized = " ".join(text.split())
    return (normalized[:size].rsplit(" ", 1)[0] + "…") if len(normalized) > size else normalized


def page(title, description, path, body, *, image=None, noindex=False, structured=None, article=False):
    image = SITE + (image or "/img/herbs.jpg")
    ld = json.dumps(structured, ensure_ascii=False).replace("<", "\\u003c") if structured else ""
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} | FITOSPA</title><meta name="description" content="{esc(description)}">
<link rel="canonical" href="{SITE}{esc(path)}">
<meta property="og:title" content="{esc(title)} | FITOSPA"><meta property="og:description" content="{esc(description)}">
<meta property="og:type" content="{'article' if article else 'website'}"><meta property="og:url" content="{SITE}{esc(path)}">
<meta property="og:image" content="{esc(image)}">
{'<meta name="robots" content="noindex,follow">' if noindex else ''}
<link rel="icon" type="image/png" sizes="48x48" href="/favicon.png"><link rel="stylesheet" href="/geo.css"><link rel="stylesheet" href="/blog.css">
{f'<script type="application/ld+json">{ld}</script>' if ld else ''}
</head><body><header><a class="brand" href="/">FITOSPA</a><nav aria-label="Основная навигация"><a href="/#catalog">Каталог</a><a href="/guide.html">SPA-гид</a><a href="/blog.html" {'aria-current="page"' if not article else ''}>Блог</a><a href="/faq.html">Вопросы и ответы</a><a href="/#cart">Корзина</a></nav></header>
<main>{body}</main>
<footer><a href="/producer.html">Производитель</a> · <a href="/delivery.html">Доставка и оплата</a> · <a href="/privacy.html">Конфиденциальность</a> · <a href="/#contact">Контакты</a> · <a href="{VK}" rel="noopener noreferrer">FITOSPA ВКонтакте</a></footer>
</body></html>
"""


def index_page(posts):
    desc = "Блог FITOSPA: публикации о растениях, банной культуре, домашнем SPA и wellness из нашего сообщества ВКонтакте."
    cards = []
    for p in posts:
        date = dt.datetime.fromisoformat(p["date"])
        cover = f'<img class="blog-cover" src="{esc(p["images"][0])}" loading="lazy" decoding="async" alt="Фото к публикации FITOSPA">' if p["images"] else ""
        cards.append(f'<article class="blog-card">{cover}<div class="blog-card-inner"><time datetime="{esc(p["date"])}">{date:%d.%m.%Y}</time><h2><a href="{esc(p["path"])}">{esc(p["title"])}</a></h2><p>{esc(preview(p["text"]) or "Публикация сообщества FITOSPA.")}</p><a class="blog-read" href="{esc(p["path"])}" aria-label="Читать: {esc(p["title"])}">Читать публикацию →</a></div></article>')
    cards_html = '<div class="blog-grid">' + "".join(cards) + "</div>" if cards else f'<div class="panel blog-empty"><h2>Публикации скоро появятся</h2><p>Здесь будут материалы нашего сообщества. Пока читайте FITOSPA <a href="{VK}">ВКонтакте</a>.</p></div>'
    body = f'<p class="crumb"><a href="/">Главная</a> / Блог</p><section class="blog-hero"><p class="blog-kicker">FITOSPA · Журнал</p><h1>Блог FITOSPA</h1><p>О природе, растениях и домашней культуре SPA. Публикации нашего сообщества ВКонтакте в одном месте.</p><a class="btn" href="{VK}" rel="noopener noreferrer">Сообщество ВКонтакте</a></section>{cards_html}'
    schema = {"@context": "https://schema.org", "@type": "Blog", "name": "Блог FITOSPA", "url": SITE + "/blog.html", "inLanguage": "ru"}
    return page("Блог", desc, "/blog.html", body, noindex=not posts, structured=schema)


def article_page(p):
    date = dt.datetime.fromisoformat(p["date"])
    gallery = "".join(f'<img src="{esc(src)}" alt="Фото к публикации FITOSPA" loading="lazy" decoding="async">' for src in p["images"])
    media = f'<div class="blog-gallery">{gallery}</div>' if gallery else ""
    paragraphs = text_paragraphs(p["text"])
    body = (f'<p class="crumb"><a href="/">Главная</a> / <a href="/blog.html">Блог</a> / Публикация</p>'
            f'<article class="blog-article"><p class="blog-kicker">FITOSPA · ВКонтакте</p><h1>{esc(p["title"])}</h1><time datetime="{esc(p["date"])}">{date:%d.%m.%Y}, МСК</time>'
            f'{media}<div class="blog-text">{paragraphs}</div><p class="blog-source">Источник: <a href="{esc(p["source"])}" rel="noopener noreferrer">оригинальная публикация ВКонтакте</a>. Аудио, видео, комментарии и содержимое репостов доступны только в оригинале.</p><p class="blog-note">Материал носит информационный характер и не заменяет медицинскую консультацию.</p><a class="btn" href="/blog.html">К другим публикациям</a></article>')
    desc = preview(p["text"], 155) or "Публикация сообщества FITOSPA."
    ld = {"@context": "https://schema.org", "@type": "BlogPosting", "headline": p["title"], "datePublished": p["date"], "url": SITE + p["path"], "mainEntityOfPage": SITE + p["path"], "inLanguage": "ru", "author": {"@type": "Organization", "name": "FITOSPA", "url": SITE}, "isBasedOn": p["source"], "description": desc}
    if p["images"]:
        ld["image"] = [SITE + src for src in p["images"]]
    return page(p["title"], desc, p["path"], body, image=p["images"][0] if p["images"] else None, structured=ld, article=True)


def sitemap(root, posts):
    ET.register_namespace("", SITEMAP_NS)
    old = ET.parse(root / "sitemap.xml")
    base = old.getroot()
    tag = lambda t: "{" + SITEMAP_NS + "}" + t
    for node in list(base):
        loc = node.findtext(tag("loc"), "")
        if loc == SITE + "/blog.html" or loc.startswith(SITE + "/blog/"):
            base.remove(node)
    if posts:
        for path, day in [("/blog.html", posts[0]["date"][:10])] + [(p["path"], p["date"][:10]) for p in posts]:
            node = ET.SubElement(base, tag("url"))
            ET.SubElement(node, tag("loc")).text = SITE + path
            ET.SubElement(node, tag("lastmod")).text = day
    ET.indent(old, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(base, encoding="unicode") + "\n"


def editorial_posts(root):
    """Keep manually reviewed articles when the VK import refreshes."""
    manifest = root / "blog" / "editorial.json"
    if not manifest.is_file():
        return []
    posts = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(posts, list):
        raise RuntimeError("Invalid editorial blog manifest")
    for post in posts:
        path = post.get("path", "")
        if not re.fullmatch(r"/blog/editorial-[a-z0-9-]+\.html", path):
            raise RuntimeError("Invalid editorial article path")
        if not (root / path.lstrip("/")).is_file():
            raise RuntimeError("An editorial article is missing")
        dt.datetime.fromisoformat(post["date"])
    return posts


def normalized_title(text):
    return re.sub(r"[^\w]+", "", text.casefold().replace("ё", "е"))


def combine_posts(imported, editorial):
    # A reviewed editorial version takes precedence if the same VK title is imported later.
    reviewed = {normalized_title(p.get("match_title", p["title"])) for p in editorial}
    kept = [p for p in imported if normalized_title(p["title"]) not in reviewed]
    combined = sorted(kept + editorial, key=lambda p: (p["date"], p.get("id", 0)), reverse=True)
    return kept, combined


def synchronize(root, raw, fetch_photos=True):
    blog = root / "blog"
    previous = blog / "photos"
    manifest = blog / "posts.json"
    old = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        tmp = Path(tmp)
        photos = tmp / "photos"
        photos.mkdir()
        owner, posts = normalize(raw, previous, photos, old.get("owner_id"), fetch_photos)
        if old.get("posts") and not posts:
            raise RuntimeError("Previously nonempty wall now empty; preserving published content pending review")
        editorial = editorial_posts(root)
        posts, all_posts = combine_posts(posts, editorial)
        for p in posts:
            (tmp / Path(p["path"]).name).write_text(article_page(p), encoding="utf-8")
        (tmp / "posts.json").write_text(json.dumps({"owner_id": owner, "posts": posts}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        index = index_page(all_posts)
        new_sitemap = sitemap(root, all_posts)
        # Publish only after the full wall snapshot and all output have been rendered.
        blog.mkdir(exist_ok=True)
        for p in blog.glob("vk-*_*.html"):
            if not (tmp / p.name).exists():
                p.unlink()
        for p in tmp.glob("*.html"):
            shutil.copyfile(p, blog / p.name)
        if previous.exists():
            shutil.rmtree(previous)
        shutil.copytree(photos, previous)
        shutil.copyfile(tmp / "posts.json", manifest)
        (root / "blog.html").write_text(index, encoding="utf-8")
        (root / "sitemap.xml").write_text(new_sitemap, encoding="utf-8")
    print(f"Generated {len(posts)} public FITOSPA posts; retained {len(editorial)} editorial articles")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--empty-index", action="store_true", help="Create only the initial blog page; no VK requests.")
    args = parser.parse_args()
    if args.empty_index:
        (args.root / "blog.html").write_text(index_page([]), encoding="utf-8")
        return
    token = os.environ.get("VK_SERVICE_TOKEN", "").strip()
    if not token:
        raise SystemExit("VK_SERVICE_TOKEN is not configured in repository secrets")
    try:
        synchronize(args.root, fetch_all(token))
    except Exception as exc:
        # RuntimeErrors contain only our sanitized diagnostics. Other errors never print remote data.
        raise SystemExit(str(exc) if isinstance(exc, RuntimeError) else "Sync failed: " + type(exc).__name__) from None


if __name__ == "__main__":
    main()
