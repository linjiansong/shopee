"""Read the primary image declared by a public product page."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import ssl
from html import unescape
from html.parser import HTMLParser
from io import BytesIO

import httpx
from PIL import Image, ImageOps

from product_ai import image_data_url

logger = logging.getLogger(__name__)
IMAGE_DOMAINS = (
    "media-amazon.com", "ssl-images-amazon.com", "images-amazon.com",
    "alicdn.com", "lazcdn.com", "slatic.net",
    "tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com", "tiktokv.com", "ibytedtos.com",
    "ttcdn-us.com", "ttcdn.com", "susercontent.com", "shopeemobile.com",
)
PAGE_LIMIT = 4 * 1024 * 1024
IMAGE_LIMIT = 8 * 1024 * 1024


def indexed_main_image(market: str, raw: str | None) -> str:
    """Only read the individual product's gallery, never query-wide Tavily images."""
    if not isinstance(raw, str):
        return ""
    page = unescape(raw[:60000]).replace(r"\_", "_")
    if market == "lazada":
        gallery = re.search(r'<div\b[^>]*\bclass=["\']seo-gallery["\'][^>]*>', page, re.I)
        if gallery:
            first = re.search(r"<img\b[^>]*>", page[gallery.end():gallery.end() + 4000], re.I)
            if first:
                src = re.search(r"""\bsrc=["']((?:https:)?//[^"'\s]+)["']""", first[0], re.I)
                return src[1] if src else ""
    elif market == "amazon":
        # Main Amazon image sizes precede the thumbnail strip. Skip navigation and ads.
        for match in re.finditer(r"!\[[^\]\n]*\]\((https://[^/\s]+/images/I/[^\s)]+)\)", page):
            if re.search(r"\._AC_S[XY]\d{3,4}[_.,]", match[1]):
                following = page[match.end():match.end() + 1800]
                if "_AC_US" in following or "Click to see full view" in following:
                    return match[1]
    elif market == "tiktok":
        # TikTok's product gallery follows the shop logo and navigation icons.
        first = re.search(r"!\[Image \d+: [^\]\n]+\]\((https://p\d+-oec-[^/\s]+/[^\s)]+)\)", page)
        if first and "Related products" not in page[:first.start()]:
            return first[1]
    return ""


def _product_image(data) -> str:
    # Only consider the product itself, never recommendation lists or seller logos.
    for node in data if isinstance(data, list) else [data]:
        if not isinstance(node, dict):
            continue
        if node.get("@type") in ("Product", "ProductGroup", "https://schema.org/Product"):
            image = node.get("image")
            if isinstance(image, list) and image:
                image = image[0]
            if isinstance(image, dict):
                image = image.get("contentUrl") or image.get("url")
            if isinstance(image, str) and image.strip():
                return image.strip()
        for key in ("mainEntity", "@graph"):
            if key in node:
                found = _product_image(node[key])
                if found:
                    return found
    return ""


class ProductPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.primary = ""
        self.structured = ""
        self.metadata = {}
        self.in_json = False

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "script":
            self.in_json = (fields.get("type") or "").lower() == "application/ld+json"
        elif tag == "img" and fields.get("id") in ("landingImage", "imgBlkFront", "main-image", "mainImage"):
            self.primary = fields.get("data-old-hires") or fields.get("data-src") or fields.get("src") or ""
        elif tag == "link" and fields.get("rel") == "image_src" and fields.get("href"):
            self.metadata.setdefault("image_src", fields["href"])
        elif tag == "meta" and fields.get("content"):
            name = fields.get("property") or fields.get("name") or ""
            self.metadata.setdefault(name.lower(), fields["content"].strip())

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_json = False

    def handle_data(self, data):
        if self.in_json and not self.structured:
            try:
                self.structured = _product_image(json.loads(data))
            except (ValueError, RecursionError):
                pass

    def main_image(self) -> str:
        return (self.primary or self.structured or self.metadata.get("image_src") or self.metadata.get("og:image")
                or self.metadata.get("og:image:url") or self.metadata.get("og:image:secure_url") or "")


async def _download(client: httpx.AsyncClient, url: httpx.URL, domains: tuple[str, ...],
                    limit: int) -> tuple[httpx.URL, bytes]:
    for _ in range(4):
        if (url.scheme not in ("http", "https") or url.userinfo or url.port is not None
                or not any(url.host == d or url.host.endswith("." + d) for d in domains)):
            raise ValueError("不支持的商品页或图片地址")
        async with client.stream("GET", url, follow_redirects=False) as response:
            if response.has_redirect_location:
                url = url.join(response.headers["location"])
                continue
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > limit:
                    raise ValueError("下载内容过大")
                body.extend(chunk)
            return url, bytes(body)
    raise ValueError("重定向过多")


def _prepare_image(data: bytes) -> str:
    with Image.open(BytesIO(data), formats=("JPEG", "WEBP", "PNG", "GIF", "AVIF")) as image:
        if min(image.size) < 96 or image.width * image.height > 20_000_000:
            raise ValueError("图片尺寸异常")
        image.thumbnail((768, 768))
        image = ImageOps.exif_transpose(image).convert("RGBA")
        canvas = Image.new("RGB", image.size, "white")
        canvas.paste(image, mask=image.getchannel("A"))
        output = BytesIO()
        canvas.save(output, "JPEG", quality=88)
        return image_data_url(output.getvalue(), "image/jpeg")


_IMAGE_ERRORS = (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, Image.DecompressionBombError,
                 SyntaxError, AssertionError)


async def fetch_main_image(client: httpx.AsyncClient, url: str, domains: tuple[str, ...],
                           indexed: str = "") -> str | None:
    try:
        original = httpx.URL(url)
        if indexed:
            # The indexed page may contain the gallery even when the live page needs JS.
            try:
                _, data = await _download(client, original.join(indexed), IMAGE_DOMAINS, IMAGE_LIMIT)
                return await asyncio.to_thread(_prepare_image, data)
            except _IMAGE_ERRORS as exc:
                reason = type(exc).__name__
                cause = exc
                while cause:
                    if isinstance(cause, ssl.SSLCertVerificationError):
                        reason = "TLS 证书校验失败"
                        break
                    cause = cause.__cause__
                logger.info("索引主图不可用（%s），尝试商品详情页 %s", reason, url)
        page_url, html = await _download(client, original, domains, PAGE_LIMIT)
        if page_url.path.rstrip("/") != original.path.rstrip("/"):
            logger.info("跳过主图：商品页跳转到其他路径 %s", url)
            return None
        page = ProductPage()
        await asyncio.to_thread(page.feed, html.decode("utf-8", "replace"))
        source = page.main_image()
        if not source:
            logger.info("跳过主图：公开商品页未提供主图地址 %s", url)
            return None
        _, data = await _download(client, page_url.join(source), domains + IMAGE_DOMAINS, IMAGE_LIMIT)
        return await asyncio.to_thread(_prepare_image, data)
    except _IMAGE_ERRORS as exc:
        logger.info("跳过无法读取主图的商品 (%s) %s", type(exc).__name__, url)
        return None
