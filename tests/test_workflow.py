import base64
import json
import re
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from openai import AsyncOpenAI
from PIL import Image

import main

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGP4DwABAQEAsTj2FAAAAABJRU5ErkJggg=="
URLS = {
    "lazada.com.ph": "https://lazada.com.ph/products/hat-i{}.html",
    "seller-ph.tiktok.com": "https://www.tiktok.com/shop/pdp/hat/{}",
    "amazon.com": "https://amazon.com/dp/B{:09d}",
    "seller.shopee.ph": "https://shopee.ph/product/123/{}",
}


@pytest.mark.anyio
@pytest.mark.parametrize("include_image", [False, True])
@pytest.mark.parametrize("mode", ["responses", "chat"])
async def test_upload_to_standalone_page(monkeypatch, tmp_path, include_image, mode):
    """Use the real OpenAI SDK, FastAPI and file downloads with offline HTTP transports."""
    monkeypatch.setattr(main, "PRODUCT_DIR", tmp_path / "products")
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.setenv("OPENAI_API_MODE", mode)
    monkeypatch.setenv("TAVILY_API_KEY", "offline")
    searches, batches, synthesis = [], [], []

    def tavily(request):
        assert request.url == main.TAVILY_URL
        assert request.headers["authorization"] == "Bearer offline"
        payload = json.loads(request.content)
        domain = payload["include_domains"][0]
        searches.append((domain, payload["query"]))
        # 32 unique results in round one, 28 new results in round two.
        start = 1 if payload["query"] == "hat" else 8
        return httpx.Response(200, json={"results": [
            {"url": URLS[domain].format(i), "title": f"Hat {i} <script>bad()</script>",
             "content": f"Blue cotton hat with white stripe {i}"}
            for i in range(start, start + 8)
        ]})

    def openai(request):
        body = json.loads(request.content)
        assert request.url.host == "gateway.example.test"
        if mode == "chat":
            assert request.url.path == "/v1/chat/completions"
            assert body["response_format"]["type"] == "json_object"
            content = body["messages"][1]["content"]
            schema = json.loads(body["messages"][0]["content"].split("JSON 对象：")[1])["title"]
        else:
            assert request.url.path == "/v1/responses"
            content = body["input"][0]["content"]
            schema = body["text"]["format"]["name"]
        if schema == "Analysis":
            image = content[1]["image_url"]
            assert (image["url"] if mode == "chat" else image) == "data:image/png;base64," + PNG
            answer = {"product": "帽子", "visual_features": ["蓝色", "白色条纹"],
                      "search_queries": ["hat", "hat", "blue hat", "unused"]}
        elif schema == "Ratings":
            # The scoring model sees the upload followed by photos only, with no search metadata.
            assert all(value not in request.content.decode() for value in ("Hat ", "Blue cotton", "visual_features", "amazon.com"))
            images = [part["image_url"] for part in content[1:]]
            if mode == "chat":
                images = [image["url"] for image in images]
            assert images[0] == "data:image/png;base64," + PNG
            batch = []
            for photo in images[1:]:
                assert photo.startswith("data:image/jpeg;base64,")
                with Image.open(BytesIO(base64.b64decode(photo.split(",")[1]))) as image:
                    batch.append(image.getpixel((0, 0))[0])
            batches.append(batch)
            answer = {"items": [
                {"id": i, "same_product": True, "match_score": 85 + shade}
                for i, shade in enumerate(batch, 1)
            ]}
        else:
            assert schema == "Listing"
            synthesis.extend(json.loads(content[0]["text"])["candidates"])
            answer = {
                "title": "蓝色条纹棉帽", "description": "白色条纹点缀蓝色帽身。",
                "highlights": [{"text": "蓝白配色", "sources": [1, 50]}],
                "specifications": [{"text": "棉质 <script>bad()</script>", "sources": [2]}],
                "checks": ["请核对头围。"],
            }
        if mode == "chat":
            return httpx.Response(200, json={"choices": [{
                "index": 0, "message": {"role": "assistant", "content": json.dumps(answer)},
            }]})
        return httpx.Response(200, json={"output": [{
            "type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": json.dumps(answer)}],
        }]})

    async_client = httpx.AsyncClient
    def offline_sdk(**kwargs):
        kwargs["http_client"] = async_client(transport=httpx.MockTransport(openai))
        return AsyncOpenAI(**kwargs, max_retries=0)

    monkeypatch.setattr(main, "AsyncOpenAI", offline_sdk)
    async def offline_search(self, request):
        if request.url.host == "api.tavily.com":
            return tavily(request)
        assert "authorization" not in request.headers
        if request.url.path.startswith("/photos/"):
            shade = int(request.url.path.split("/")[-1])
            photo = BytesIO()
            Image.new("L", (128, 128), shade).save(photo, "PNG")
            return httpx.Response(200, content=photo.getvalue())
        number = int(re.search(r"(\d+)(?:\.html)?$", request.url.path)[1])
        return httpx.Response(200, text=f'<meta property="og:image" content="/photos/{number}">')

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline_search)
    async with async_client(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
        result = await client.post(
            "/api/search", files={"file": ("item.png", base64.b64decode(PNG), "image/png")},
            data={"include_image": "true"} if include_image else {},
        )
        assert result.status_code == 200, result.text
        payload = result.json()
        assert payload["queries"] == ["hat", "blue hat"]
        assert sorted(searches) == sorted((d, q) for d in URLS for q in payload["queries"])
        assert sum(map(len, batches)) == 60 and max(map(len, batches)) <= main.IMAGE_BATCH_SIZE
        matches = payload["results"]
        assert len({item["url"] for item in matches}) == len(matches) == 50
        assert matches[0]["match_score"] == 100
        assert all(item["match_score"] == 85 + int(item["title"].split()[1]) for item in matches)
        assert "data:image/jpeg" not in result.text
        assert [item["title"] for item in synthesis] == [item["title"] for item in matches]
        page = payload["page"]
        assert page["url"].startswith("/products/") and page["url"].endswith(".html")
        saved = main.PRODUCT_DIR / Path(page["url"]).name
        preview = await client.get(page["url"])
        download = await client.get(page["download_url"])
        assert preview.status_code == download.status_code == 200
        assert "attachment" in download.headers["Content-Disposition"]
        assert saved.read_bytes() == preview.content == download.content
        assert ("data:image/png;base64," + PNG in preview.text) is include_image
        assert page["title"] in preview.text and "白色条纹点缀" in preview.text
        assert "请核对头围" in preview.text
        assert '<a href="#source-50"' in preview.text
        assert "<script>" not in preview.text and "&lt;script&gt;" in preview.text
        assert preview.text.count('id="source-') == 50
        for item in matches:
            assert f'href="{item["url"]}"' in preview.text
        assert (await client.get("/products/" + "0" * 32 + ".html")).status_code == 404
        assert (await client.get("/products/invalid.html")).status_code in (404, 422)
