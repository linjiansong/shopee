"""Read the primary image declared by a public product page."""
from __future__ import annotations

import asyncio
import json
import logging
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
    "susercontent.com", "shopeemobile.com",
)
PAGE_LIMIT = 4 * 1024 * 1024
IMAGE_LIMIT = 8 * 1024 * 1024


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


async def fetch_main_image(client: httpx.AsyncClient, url: str, domains: tuple[str, ...]) -> str | None:
    try:
        original = httpx.URL(url)
        page_url, html = await _download(client, original, domains, PAGE_LIMIT)
        # Never use a login page's share image or another product after a redirect.
        if page_url.path.rstrip("/") != original.path.rstrip("/"):
            return None
        page = ProductPage()
        await asyncio.to_thread(page.feed, html.decode("utf-8", "replace"))
        source = page.main_image()
        if not source:
            return None
        _, data = await _download(client, page_url.join(source), domains + IMAGE_DOMAINS, IMAGE_LIMIT)
        return await asyncio.to_thread(_prepare_image, data)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, Image.DecompressionBombError,
            SyntaxError, AssertionError) as exc:
        logger.info("跳过无法读取主图的商品 (%s) %s", type(exc).__name__, url)
        return None
