import base64
import json
import sys
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

# IDE 直接运行时，先让 pytest 加载 pytest.ini 中的项目路径。
if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, *sys.argv[1:]]))

from openai import APIConnectionError, APITimeoutError

from main import IMAGE_BATCH_SIZE, app, marketplace_for_url, normalize_candidates
from product_ai import Analysis


def test_marketplace_url_filter_and_labels():
    assert marketplace_for_url("https://www.lazada.com.ph/products/example") == ("lazada", "Lazada 菲律宾")
    assert marketplace_for_url("https://seller-ph.tiktok.com/product/1") == ("tiktok", "TikTok Shop 菲律宾")
    assert marketplace_for_url("https://www.amazon.com/dp/example") == ("amazon", "Amazon")
    assert marketplace_for_url("https://seller.shopee.ph/portal") == ("shopee", "Shopee 菲律宾")
    assert marketplace_for_url("https://notamazon.com/item") is None
    assert marketplace_for_url("https://example.org") is None


@pytest.mark.parametrize("url", [
    "ftp://amazon.com/item",
    "//amazon.com/item",
    "https://user@amazon.com/item",
    "https://amazon.com.example.org/item",
    "https://[broken",
])
def test_marketplace_rejects_invalid_links(url):
    assert marketplace_for_url(url) is None


def amazon(i):
    return f"https://www.amazon.com/dp/B{i:09d}"


def score(match=90, same=True):
    return {"match_score": match, "same_product": same}


def test_normalize_deduplicates_and_limits_to_fifty():
    urls = [amazon(i) for i in range(55)]
    results = [{"url": url} for url in urls]
    results.insert(1, {"url": f" {urls[0]} "})
    results.insert(2, {"url": urls[0] + "?ref=foo"})
    scores = {item["url"]: score() for item in results}
    scores[urls[-1]] = score(99)

    normalized = normalize_candidates(results, scores)
    assert [item["url"] for item in normalized] == [urls[-1], *urls[:49]]
    assert all(item["marketplace"] == "Amazon" for item in normalized)


def test_normalize_sort_priority_and_reject_uncertain():
    urls = [amazon(i) for i in range(6)]
    scores = {
        urls[0]: score(99),
        urls[1]: score(85),
        urls[2]: score(85),
        urls[3]: score(84),
        urls[4]: score(99, False),
    }
    normalized = normalize_candidates([{"url": url} for url in urls], scores)
    assert [item["url"] for item in normalized] == urls[:3]


def test_normalize_rejects_unknown_urls_and_clamps_scores():
    urls = ["https://example.org/item", "https://www.lazada.com.ph/products/phone-i123-s456.html",
            "https://www.tiktok.com/@store/video/1234", "https://shopee.ph/search?keyword=pen",
            "https://www.amazon.com/s?k=pen", "https://lazada.com.ph/products/"]
    normalized = normalize_candidates([{"url": url} for url in urls], {url: score(120) for url in urls})
    assert len(normalized) == 1
    assert normalized[0]["url"] == urls[1]
    assert normalized[0]["match_score"] == 100
    assert "completeness_score" not in normalized[0]


@pytest.mark.parametrize("first,second", [
    (amazon(1), "https://amazon.com/shoes/dp/B000000001/ref=123"),
    ("https://shopee.ph/blue-bag-i.123.456", "https://shopee.ph/product/123/456?x=1"),
    ("https://www.tiktok.com/view/product/123", "https://www.tiktok.com/shop/ph/pdp/bag/123"),
    ("https://lazada.com.ph/products/i123.html", "https://www.lazada.com.ph/products/bag-i123-s456.html"),
])
def test_same_product_id_across_paths(first, second):
    for urls in ([first, second], [second, first]):
        normalized = normalize_candidates([{"url": url} for url in urls], {url: score() for url in urls})
        assert [item["url"] for item in normalized] == urls[:1]


def test_shopee_browser_notice_uses_name_from_link():
    url = ("https://shopee.ph/Dr.Flash-Portable-Turbo-Fan-Mini-Fan-Rechargable-120-Level-"
           "Rechargeable-4000mAh-Handheld-Fan-i.1452894126.28387552922")
    notice = "Sorry, this browser is no longer supported"
    results = [{"url": url, "title": notice, "content": notice + ". Please update your browser."}]
    [item] = normalize_candidates(results, {url: score()})
    assert item["title"] == ("（来自链接）Dr.Flash Portable Turbo Fan Mini Fan Rechargable 120 Level "
                             "Rechargeable 4000mAh Handheld Fan")
    assert item["description"] == ""
    assert item["url"] == url


def test_shopee_browser_notice_without_name_does_not_hide_valid_result():
    url = "https://shopee.ph/product/123/456"
    results = [
        {"url": url, "title": "Sorry, this browser is no longer supported"},
        {"url": url, "title": "Mini Fan", "content": "Blue fan"},
    ]
    [item] = normalize_candidates(results, {url: score()})
    assert item["title"] == "Mini Fan"
    assert item["description"] == "Blue fan"


@pytest.fixture
def search_services(monkeypatch, tmp_path):
    monkeypatch.setattr("main.PRODUCT_DIR", tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("TAVILY_API_KEY", "test")
    client = Mock(close=AsyncMock())
    client.responses.create = AsyncMock()
    monkeypatch.setattr("main.AsyncOpenAI", Mock(return_value=client))
    monkeypatch.setattr("main.analyze_image", AsyncMock(return_value=Analysis(product="shoes", visual_features=[], search_queries=[])))
    search = AsyncMock()
    monkeypatch.setattr("main.search_marketplaces", search)
    monkeypatch.setattr("main.fetch_main_image", AsyncMock(return_value="data:image/jpeg;base64,AAAA"))
    return search, client.responses.create


async def post_image_request(stream=False):
    # 1 × 1 白色 PNG
    image = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGP4DwABAQEAsTj2FAAAAABJRU5ErkJggg=="
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {"Accept": "application/x-ndjson"} if stream else {}
        return await client.post("/api/search", headers=headers, files={"file": ("item.png", image, "image/png")})


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["empty", "filtered", "rejected", "success", "error"])
async def test_progress_and_final_result(search_services, outcome, caplog):
    caplog.set_level("INFO", logger="main")
    search, generate = search_services
    candidate = {"url": amazon(1), "title": "Shoe"}
    if outcome == "error":
        search.side_effect = httpx.ReadTimeout("timeout")
    elif outcome == "empty":
        search.return_value = ([], [])
    elif outcome == "filtered":
        search.return_value = ([{"url": "https://amazon.com/s?k=shoe"}], [])
    else:
        search.return_value = ([candidate, candidate], [])
        generate.side_effect = [
            Mock(output_text=json.dumps({"items": [{"id": 1, **score(same=outcome == "success")}]})),
            Mock(output_text=json.dumps({
                "title": "运动鞋", "description": "低帮运动鞋。", "highlights": [],
                "specifications": [], "checks": [],
            })),
        ]
    response = await post_image_request(stream=True)
    assert response.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in response.text.splitlines()]
    assert all(e["type"] == "progress" for e in events[:-1])
    assert "正在识别" in events[0]["message"]
    assert "第 1/1 轮" in events[1]["message"]
    if outcome == "error":
        assert events[-1]["type"] == "error" and events[-1]["status"] == 504
        assert "超时" in events[-1]["detail"]
        return
    assert events[-1]["type"] == "result"
    data = events[-1]["data"]
    assert data["stats"]["elapsed_seconds"] >= 0
    assert data["stats"]["raw"] == {"empty": 0, "filtered": 1}.get(outcome, 2)
    assert data["stats"]["candidates"] == int(outcome in ("success", "rejected"))
    logged = [message for message in caplog.messages if "候选商品" in message]
    assert len(logged) == data["stats"]["candidates"]
    if logged:
        assert all(value in logged[0] for value in ("第 1/1 轮", "Amazon", "Shoe", amazon(1)))
    if outcome == "success":
        assert data["page"] and len(data["results"]) == 1
    else:
        assert data["page"] is None and data["results"] == []
        assert {"empty": "未收到", "filtered": "详情链接", "rejected": "85 分"}[outcome] in data["notice"]


async def post_image():
    response = await post_image_request()
    assert response.status_code == 200
    return response.json()["results"]


@pytest.mark.anyio
async def test_image_connect_timeout_stops_before_search(search_services, monkeypatch):
    search, rank = search_services
    error = APITimeoutError(request=httpx.Request("POST", "https://api.openai.com/v1/responses"))
    error.__cause__ = httpx.ConnectTimeout("timeout")
    monkeypatch.setattr("main.analyze_image", AsyncMock(side_effect=error))

    response = await post_image_request()

    assert response.status_code == 504
    assert "OpenAI 图片分析连接超时" in response.json()["detail"]
    search.assert_not_awaited()
    rank.assert_not_awaited()


@pytest.mark.anyio
async def test_search_read_timeout(search_services):
    search, rank = search_services
    search.side_effect = httpx.ReadTimeout("timeout")
    response = await post_image_request()
    assert response.status_code == 504
    assert "Tavily 公开搜索请求超时" in response.json()["detail"]
    rank.assert_not_awaited()


@pytest.mark.anyio
async def test_ranking_connection_error(search_services):
    search, rank = search_services
    search.return_value = ([{"url": amazon(1)}], [])
    rank.side_effect = APIConnectionError(request=httpx.Request("POST", "https://api.openai.com/v1/responses"))
    response = await post_image_request()
    assert response.status_code == 502
    assert "OpenAI 商品评分连接失败" in response.json()["detail"]


@pytest.mark.anyio
async def test_search_skips_ranking_without_supported_results(search_services):
    search, rank = search_services
    search.return_value = ([{"url": "https://example.org/item"}], [])
    assert await post_image() == []
    rank.assert_not_awaited()


@pytest.mark.anyio
async def test_no_verified_products_means_no_page(search_services, tmp_path):
    search, rank = search_services
    search.return_value = ([{"url": amazon(i)} for i in range(3)], [])
    rank.return_value = Mock(output_text=json.dumps({"items": [
        {"id": 0, **score()}, {"id": 1, **score(55)}, {"id": 2, **score(same=False)}, {"id": 4, **score()},
    ]}))
    response = await post_image_request()
    assert response.status_code == 200
    assert response.json()["results"] == []
    assert response.json()["page"] is None
    assert not list(tmp_path.iterdir())
    rank.assert_awaited_once()


@pytest.mark.anyio
async def test_invalid_generation_preserves_results(search_services, tmp_path):
    search, generate = search_services
    search.return_value = ([{"url": amazon(1), "title": "Original"}], ["Shopee 菲律宾"])
    invalid = Mock(output_text=json.dumps({
        "title": "Original", "description": "Description",
        "highlights": [{"text": "fact", "sources": [2]}], "specifications": [], "checks": [],
    }))
    generate.side_effect = [Mock(output_text=json.dumps({"items": [{"id": 1, **score()}]})), invalid, invalid]
    response = await post_image_request()
    assert response.status_code == 200
    result = response.json()
    assert len(result["results"]) == 1
    assert result["page"] is None
    assert "Shopee" in result["notice"] and "文案生成失败" in result["notice"]
    assert not list(tmp_path.iterdir())


@pytest.mark.anyio
async def test_partial_ranking_failure_only_uses_verified_batch(search_services, tmp_path):
    search, generate = search_services
    search.return_value = ([{"url": amazon(i), "title": f"Shoe {i}"} for i in range(IMAGE_BATCH_SIZE + 1)], [])
    generate.side_effect = [
        APITimeoutError(request=httpx.Request("POST", "https://api.openai.com/v1/responses")),
        Mock(output_text=json.dumps({"items": [{"id": 1, **score()}]})),
        Mock(output_text=json.dumps({
            "title": "低帮鞋", "description": "低帮剪裁，鞋身带条纹。",
            "highlights": [{"text": "条纹鞋面", "sources": [1]}], "specifications": [], "checks": [],
        })),
    ]
    response = await post_image_request()
    assert response.status_code == 200
    result = response.json()
    assert [match["url"] for match in result["results"]] == [amazon(IMAGE_BATCH_SIZE)]
    assert "未能完成评分" in result["notice"]
    assert result["page"] and len(list(tmp_path.glob("*.html"))) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("all_failed", [False, True])
async def test_tavily_request_failures(monkeypatch, all_failed):
    from main import search_marketplaces

    def respond(request):
        domains = json.loads(request.content)["include_domains"]
        if all_failed or "amazon.com" in domains:
            return httpx.Response(503)
        return httpx.Response(200, json={"results": [{"url": domains[0]}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    if all_failed:
        with pytest.raises(httpx.HTTPStatusError):
            await search_marketplaces("offline", "shoes")
    else:
        results, failures = await search_marketplaces("offline", "shoes")
        assert len(results) == 3
        assert failures == ["Amazon"]


@pytest.mark.anyio
async def test_openai_network_error_explains_cause_without_credentials(search_services):
    import errno

    search, _ = search_services
    from unittest.mock import patch
    exc = APIConnectionError(request=httpx.Request("POST", "https://gateway.example.test/v1/responses"))
    exc.__cause__ = httpx.ConnectError("proxy-user:secret")
    exc.__cause__.__cause__ = ConnectionRefusedError(errno.ECONNREFUSED, "proxy-user:secret")
    with patch("main.analyze_image", side_effect=exc):
        response = await post_image_request()
    assert response.status_code == 502
    assert "连接被拒绝" in response.json()["detail"]
    assert "OPENAI_BASE_URL" in response.json()["detail"]
    assert "secret" not in response.text
    search.assert_not_awaited()


@pytest.mark.anyio
async def test_gateway_auth_failure(search_services, monkeypatch):
    from openai import AuthenticationError

    search, _ = search_services
    exc = AuthenticationError(
        "secret error", body=None, response=httpx.Response(
            401, request=httpx.Request("POST", "https://gateway.example.test/v1/responses"),
        ),
    )
    monkeypatch.setattr("main.analyze_image", AsyncMock(side_effect=exc))
    response = await post_image_request()
    assert response.status_code == 502
    assert "401" in response.text and "密钥" in response.text
    assert "secret" not in response.text
    search.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("name,value", [
    ("OPENAI_BASE_URL", "https://gateway.example.test/v1/chat/completions"),
    ("OPENAI_BASE_URL", "https://gateway.example.test/v1/responses"),
    ("OPENAI_BASE_URL", "gateway.example.test/v1"),
    ("OPENAI_API_MODE", "invalid"),
    ("OPENAI_PROXY", "https://gateway.example.test/v1"),
])
async def test_gateway_config_error(search_services, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    response = await post_image_request()
    assert response.status_code == 503
    assert name in response.json()["detail"]


@pytest.mark.anyio
async def test_empty_gateway_uses_default_host(monkeypatch):
    from main import create_openai_client

    monkeypatch.setenv("OPENAI_BASE_URL", "")
    async with create_openai_client() as client:
        assert str(client.base_url) == "https://api.openai.com/v1/"


@pytest.mark.anyio
@pytest.mark.parametrize("status,error,expected", [
    (403, "认证失败: 无效的API Key", "OPENAI_API_KEY"),
    (403, {"code": "invalid_api_key", "message": "unknown key"}, "OPENAI_API_KEY"),
    (403, {"code": "model_not_found"}, "OPENAI_MODEL"),
    (403, "Forbidden", "接口权限"),
    (404, "获取AI模型失败", "网关未找到当前模型"),
    (404, "Not Found", "OPENAI_BASE_URL"),
])
async def test_gateway_error_explains_reason_without_exposing_body(
    monkeypatch, caplog, status, error, expected,
):
    monkeypatch.setenv("TAVILY_API_KEY", "offline")
    search = AsyncMock()
    monkeypatch.setattr("main.search_marketplaces", search)

    async def denied(self, request):
        assert request.url.path == "/v1/responses"
        return httpx.Response(status, json={"error": error, "debug": "sensitive-test-string"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", denied)
    response = await post_image_request()
    assert response.status_code == 502
    assert str(status) in response.text and expected in response.text
    assert "sensitive-test-string" not in response.text + caplog.text
    search.assert_not_awaited()


@pytest.mark.anyio
async def test_home_refreshes_asset_urls_after_changes(monkeypatch, tmp_path):
    import os
    import re
    import main

    static = tmp_path / "static"
    static.mkdir()
    for name in ("index.html", "app.js", "shopee.js", "styles.css"):
        (static / name).write_bytes((main.BASE_DIR / "static" / name).read_bytes())
    monkeypatch.setattr(main, "BASE_DIR", tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        first = await client.get("/")
        assert first.headers["cache-control"] == "no-cache"
        for name in ("app.js", "shopee.js", "styles.css"):
            path = static / name
            timestamp = path.stat().st_mtime_ns + 2_000_000_000
            os.utime(path, ns=(timestamp, timestamp))
        second = await client.get("/")
        for name in ("app.js", "shopee.js", "styles.css"):
            pattern = rf'/static/{re.escape(name)}\?v=\d+'
            old = re.findall(pattern, first.text)
            new = re.findall(pattern, second.text)
            assert len(old) == len(new) == 1
            assert old != new

@pytest.mark.anyio
async def test_no_main_image_never_scores_title(search_services, monkeypatch):
    search, rank = search_services
    search.return_value = ([{"url": amazon(1), "title": "shoes", "content": "shoes"}], [])
    monkeypatch.setattr("main.fetch_main_image", AsyncMock(return_value=None))
    response = await post_image_request()
    result = response.json()
    assert result["results"] == [] and result["stats"]["missing_images"] == 1
    assert "没有可比对的商品主图" in result["notice"]
    rank.assert_not_awaited()


@pytest.mark.anyio
async def test_missing_image_does_not_shift_rating_ids(search_services, monkeypatch):
    search, generate = search_services
    search.return_value = ([{"url": amazon(i), "title": "Same title"} for i in range(3)], [])
    monkeypatch.setattr("main.fetch_main_image", AsyncMock(side_effect=["image-a", None, "image-b"]))
    generate.side_effect = [
        Mock(output_text=json.dumps({"items": [{"id": 2, **score()}, {"id": 1, **score(5)}]})),
        ValueError("no listing"),
    ]
    result = (await post_image_request()).json()
    assert [item["url"] for item in result["results"]] == [amazon(2)]
    assert result["stats"]["missing_images"] == 1
    parts = generate.await_args_list[0].kwargs["input"][0]["content"]
    assert [part["image_url"] for part in parts[2:]] == ["image-a", "image-b"]


def test_indexed_image_stays_with_its_product():
    from main import _prepare_candidates
    url = "https://shop.tiktok.com/ph/pdp/table-fan/123"
    image = "https://p16-oec-ph.ttcdn.com/hero.webp"
    indexed = {}
    rows = [{"url": url}, {"url": "https://www.tiktok.com/product/123",
                           "raw_content": f"![Image 2: Fan]({image})"},
            {"url": "https://www.tiktok.com/product/456"}]
    candidates = _prepare_candidates(rows, indexed=indexed)
    assert len(candidates) == 2 and indexed == {url: image}
    assert image not in str(candidates)


@pytest.mark.anyio
async def test_review_and_draft_only_use_image_analysis(search_services, tmp_path, caplog):
    caplog.set_level("INFO", logger="main")
    search, generate = search_services
    search.return_value = ([{"url": amazon(i), "title": "NOT-FOR-DRAFT"} for i in range(7)], [])
    generate.return_value = Mock(output_text=json.dumps({"items": [
        {"id": i, **score(50 + i, same=False)} for i in range(1, 7)
    ]}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/search", data={"image_draft": "true"},
                                     files={"file": ("item.jpg", b"test", "image/jpeg")})
    result = response.json()
    assert result["results"] == []
    assert result["stats"]["scored"] == 6 and result["stats"]["best_score"] == 56
    assert [r["match_score"] for r in result["review"]] == [56, 55, 54, 53, 52]
    assert "未能完成评分" in result["notice"]
    assert "可用主图 7 张，完成评分 6 张，最高分 56" in caplog.text
    assert result["page"]["draft"]
    document = next(tmp_path.glob("*.html")).read_text()
    assert "原图草稿" in document and "shoes" in document
    assert "NOT-FOR-DRAFT" not in document and "参考商品" not in document
    assert "data:image/" not in document
    generate.assert_awaited_once()
