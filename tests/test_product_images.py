import base64
from io import BytesIO

import httpx
import pytest
from PIL import Image

from product_images import ProductPage, fetch_main_image


@pytest.mark.parametrize("html,expected", [
    ('<meta property="og:image" content="/share"><img id="landingImage" src="/thumb" data-old-hires="/big">', "/big"),
    ('<meta property="og:image" content="/share"><script type="application/ld+json">'
     '{"@graph":[{"@type":"Organization","image":"logo"},{"@type":"Product","image":[{"url":"/first"},"/other"]}]}'
     '</script>', "/first"),
    ('<script type="application/ld+json">invalid</script><meta property="og:image" content="/main">', "/main"),
    ('<img src="/ads"><script type="application/ld+json">{"@type":"ItemList","image":"banner"}</script>', ""),
])
def test_only_uses_page_main_image(html, expected):
    page = ProductPage()
    page.feed(html)
    assert page.main_image() == expected


@pytest.mark.anyio
async def test_reads_main_image_from_marketplace_cdn():
    def serve(request):
        if request.url.host == "shopee.ph":
            return httpx.Response(200, text='<meta content="//down-ph.img.susercontent.com/file/123" property="og:image">')
        assert str(request.url) == "https://down-ph.img.susercontent.com/file/123"
        photo = BytesIO()
        Image.new("RGB", (1600, 800), "red").save(photo, "PNG")
        return httpx.Response(200, content=photo.getvalue())

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        result = await fetch_main_image(client, "https://shopee.ph/product/1/2", ("shopee.ph",))
    with Image.open(BytesIO(base64.b64decode(result.split(",")[1]))) as image:
        assert image.format == "JPEG" and image.size == (768, 384)


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["unsupported", "redirect", "invalid", "private", "timeout", "login"])
async def test_unavailable_or_untrusted_images_are_skipped(case):
    visited = []

    def serve(request):
        visited.append(request.url.host)
        if request.url.path == "/product/1/2":
            if case == "login":
                return httpx.Response(302, headers={"Location": "/login"})
            if case == "unsupported":
                return httpx.Response(200, text="<title>Sorry, this browser is no longer supported</title>")
            source = "http://127.0.0.1/private" if case == "private" else "/main"
            return httpx.Response(200, text=f'<meta property="og:image" content="{source}">')
        if request.url.path == "/login":
            return httpx.Response(200, text='<meta property="og:image" content="/logo">')
        assert request.url.path != "/logo"
        if case == "redirect":
            return httpx.Response(302, headers={"Location": "https://shopee.ph.example.org/image"})
        if case == "timeout":
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(200, content=b"invalid image")

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        result = await fetch_main_image(client, "https://shopee.ph/product/1/2", ("shopee.ph",))
    assert result is None
    assert set(visited) == {"shopee.ph"}


@pytest.mark.parametrize("market,raw,expected", [
    ("lazada", r'&lt;div class="seo-gallery"&gt;&lt;img src="https://img.lazcdn.com/g/p/a.jpg\_720.webp"&gt;'
               r'&lt;img src="https://img.lazcdn.com/other.jpg"&gt;', "https://img.lazcdn.com/g/p/a.jpg_720.webp"),
    ("lazada", '&lt;img class="logo" src="https://s.alicdn.com/logo.jpg"&gt;', ""),
    ("amazon", "![promo](https://m.media-amazon.com/images/I/ad.jpg)\n"
               "![fan](https://m.media-amazon.com/images/I/main._AC_SY300_SX300_.jpg)\n"
               "![](https://m.media-amazon.com/images/I/thumb._AC_US100_.jpg)",
               "https://m.media-amazon.com/images/I/main._AC_SY300_SX300_.jpg"),
    ("amazon", "![](https://m.media-amazon.com/images/I/thumb._AC_US100_.jpg)", ""),
    ("tiktok", "![Image 1: Logo](https://logo.tiktokcdn.com/logo.jpg)\n"
               "![Image 3: Fan](https://p16-oec-general.ttcdn-us.com/fan.webp?a=1&amp;b=2)",
               "https://p16-oec-general.ttcdn-us.com/fan.webp?a=1&b=2"),
    ("shopee", "![Download app](https://down-ph.img.susercontent.com/file/app.png)", ""),
])
def test_indexed_gallery(market, raw, expected):
    from product_images import indexed_main_image
    assert indexed_main_image(market, raw) == expected


@pytest.mark.anyio
@pytest.mark.parametrize("indexed", ["https://img.lazcdn.com/hero", "http://127.0.0.1/private",
                                      "https://img.lazcdn.com/missing"])
async def test_indexed_image_or_live_fallback(indexed):
    visited = []

    def serve(request):
        visited.append(str(request.url))
        if request.url.path == "/missing":
            return httpx.Response(404)
        if request.url.path == "/products/i123.html":
            return httpx.Response(200, text='<meta property="og:image" content="/live">')
        photo = BytesIO()
        Image.new("RGB", (150, 150), "blue").save(photo, "PNG")
        return httpx.Response(200, content=photo.getvalue())

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        result = await fetch_main_image(client, "https://lazada.com.ph/products/i123.html", ("lazada.com.ph",), indexed)
    assert result.startswith("data:image/jpeg;base64,")
    assert not any("127.0.0.1" in url for url in visited)
    if indexed.endswith("/hero"):
        assert visited == [indexed]
    else:
        assert visited[-1] == "https://lazada.com.ph/live"
