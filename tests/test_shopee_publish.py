import json
import logging
import time
from io import BytesIO
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import HTTPException
from PIL import Image
from shopee_sdk import JSONFileTokenStore, Token

import main
import shopee_publish as ph


HEADERS = {"Authorization": "Bearer test-only"}
PRODUCT = {
    "title": "Handheld Mini Fan", "description": "Portable fan with a folding handle.",
    "price": "120.50", "stock": "5", "sku": "FAN-001", "weight": "0.25",
    "length": 15, "width": 11, "height": 6, "logistic_id": "6", "category_id": "7",
    "location_id": "PH1", "brand_id": 0, "brand_name": "No Brand",
    "attributes": [{"attribute_id": 10, "attribute_value_list": [{"value_id": 22}]}],
}


@pytest.fixture
def platform(monkeypatch, tmp_path):
    monkeypatch.setattr(ph, "STATE_DIR", tmp_path)
    for name, value in {"PARTNER_ID": "42", "PARTNER_KEY": "private-key", "SHOP_ID": "123",
                        "ENV": "sandbox", "PUBLISH_KEY": "test-only",
                        "REDIRECT_URI": "https://example.test/callback"}.items():
        monkeypatch.setenv("SHOPEE_" + name, value)
    calls = []
    response = {
        "auth/token/get": {"access_token": "token-1", "refresh_token": "secret-refresh"},
        "auth/access_token/get": {"access_token": "token-2", "refresh_token": "new-refresh"},
        "shop/get_shop_info": {"shop_name": "Test store", "region": "PH"},
        "product/get_category": {"category_list": [
            {"category_id": 1, "has_children": True, "display_category_name": "Appliances"},
            {"category_id": 7, "parent_category_id": 1, "has_children": False, "original_category_name": "Fans"},
        ]},
        "logistics/get_channel_list": {"logistics_channel_list": [
            {"enabled": True, "logistics_channel_id": 6, "logistics_channel_name": "Standard"},
            {"enabled": False, "logistics_channel_id": 8, "logistics_channel_name": "Other"},
        ]},
        "product/category_recommend": {"category_id": [7]},
        "product/get_attribute_tree": {"list": [{"category_id": 7, "attribute_tree": [
            {"mandatory": True, "attribute_id": 10}, {"mandatory": False, "attribute_id": 12}]}]},
        "media_space/upload_image": {"image_info_list": [{"image_info": {"image_id": "img1"}}]},
        "product/add_item": {"item_id": 888},
    }

    def serve(self, request):
        path = request.url.path.removeprefix("/api/v2/")
        calls.append((path, request))
        assert request.url.params["sign"]
        assert "authorization" not in request.headers
        if path.startswith(("auth/", "media_space/")):
            assert "access_token" not in request.url.params
        else:
            assert request.url.params["access_token"] in ("token-1", "token-2")
            assert request.url.params["shop_id"] == "123"
        data = response[path]
        if isinstance(data, Exception):
            raise data
        if "error" in data or path.startswith("auth/"):
            return httpx.Response(200, json=data)
        return httpx.Response(200, json={"response": data})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", serve)
    return calls, response


@pytest.fixture
async def browser(platform):
    JSONFileTokenStore(ph.settings().folder / "tokens.json").set(123, Token(
        access_token="token-1", refresh_token="secret-refresh", expires_at=time.time() + 600, shop_id=123))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
        yield client


async def publish(browser, headers=HEADERS, item=PRODUCT, **params):
    photo = BytesIO()
    Image.new("RGB", (600, 600), "yellow").save(photo, format="PNG")
    data = {"product": json.dumps(item), "confirmed": "yes", "shop_id": "123", "environment": "sandbox", **params}
    return await browser.post("/api/shopee/publish", headers=headers, data=data,
                        files={"file": ("test.png", photo.getvalue(), "image/png")})


def test_authorize_checks_redirect_and_shop(platform, monkeypatch, capsys):
    calls, _ = platform
    monkeypatch.setattr(ph.secrets, "token_urlsafe", lambda _: "safe-state")
    base = "https://example.test/callback?code=one-time-code&shop_id=123&state="
    monkeypatch.setattr(ph, "getpass", lambda _: base + "wrong")
    with pytest.raises(HTTPException):
        ph.authorize()
    assert not calls
    monkeypatch.setattr(ph, "getpass", lambda _: base + "safe-state")
    ph.authorize()
    assert [p for p, _ in calls] == ["auth/token/get", "shop/get_shop_info"]
    assert json.loads(calls[0][1].content)["code"] == "one-time-code"
    stdout = capsys.readouterr().out
    assert parse_qs(urlsplit(stdout.splitlines()[-2]).query)["state"] == ["safe-state"]
    assert "private-key" not in stdout and "token-1" not in stdout


@pytest.mark.anyio
async def test_options_and_refresh(platform, browser, caplog):
    caplog.set_level(logging.INFO)
    store = JSONFileTokenStore(ph.settings().folder / "tokens.json")
    token = store.get(123)
    token.expires_at = 0
    store.set(123, token)
    options = (await browser.post("/api/shopee/options", headers=HEADERS, data={"title": "Mini Fan"})).json()
    assert options["recommended"] == [7]
    assert options["categories"] == [{"id": 7, "name": "Appliances / Fans"}]
    assert [c["id"] for c in options["channels"]] == [6]
    assert store.get(123).refresh_token == "new-refresh"
    assert (await browser.get("/api/shopee/attributes/7", headers=HEADERS)).json() == [{"attribute_id": 10, "mandatory": True}]
    assert "token-2" not in caplog.text and "sign=" not in caplog.text


@pytest.mark.parametrize("env", ["sandbox", "production"])
@pytest.mark.anyio
async def test_upload_and_publish_once(platform, browser, monkeypatch, env):
    calls, _ = platform
    if env == "production":
        monkeypatch.setenv("SHOPEE_ENV", env)
        JSONFileTokenStore(ph.settings().folder / "tokens.json").set(123, Token(
            access_token="token-1", refresh_token="secret-refresh", expires_at=time.time() + 600))
    response = await publish(browser, environment=env)
    assert response.status_code == 200, response.text
    assert response.json() == {"environment": env, "item_id": "888",
                               "url": "https://shopee.ph/product/123/888" if env == "production" else None}
    assert [p for p, _ in calls] == ["shop/get_shop_info", "media_space/upload_image", "product/add_item"]
    assert ("sandbox" in calls[-1][1].url.host) == (env == "sandbox")
    assert b'filename="product.jpg"' in calls[1][1].read()
    body = json.loads(calls[-1][1].content)
    assert body["image"] == {"image_id_list": ["img1"]}
    assert body["original_price"] == 120.50 and body["weight"] == 0.25
    assert body["seller_stock"] == [{"location_id": "PH1", "stock": 5}]
    assert body["logistic_info"] == [{"logistic_id": 6, "enabled": True}]
    assert body["item_status"] == "NORMAL" and body["item_sku"] == "FAN-001"
    assert body["attribute_list"] == PRODUCT["attributes"]
    assert (await publish(browser, environment=env)).status_code == 409
    assert [p for p, _ in calls].count("product/add_item") == 1


@pytest.mark.anyio
async def test_protect_publication(platform, browser, monkeypatch):
    calls, data = platform
    assert (await publish(browser, headers={})).status_code == 401
    assert (await publish(browser, confirmed="no")).status_code == 422
    assert (await publish(browser, environment="production")).status_code == 409
    assert (await publish(browser, shop_id="777")).status_code == 409
    assert (await publish(browser, item={**PRODUCT, "price": "-1"})).status_code == 422
    assert not calls
    data["shop/get_shop_info"]["region"] = "SG"
    assert (await publish(browser)).status_code == 409
    monkeypatch.delenv("SHOPEE_PUBLISH_KEY")
    assert (await publish(browser)).status_code == 503
    assert [p for p, _ in calls] == ["shop/get_shop_info"]


@pytest.mark.anyio
async def test_failure_outcomes(platform, browser):
    calls, data = platform
    data["media_space/upload_image"] = {"image_info_list": []}
    assert (await publish(browser)).status_code == 502
    assert not any(path == "product/add_item" for path, _ in calls)
    data["media_space/upload_image"] = {"image_info": {"image_id": "img1"}}
    data["product/add_item"] = {"error": "product.error_param", "message": "sensitive-secret"}
    response = await publish(browser)
    assert response.status_code == 502 and "sensitive-secret" not in response.text
    data["product/add_item"] = httpx.ReadTimeout("sensitive-secret")
    result = await publish(browser)
    assert result.status_code == 502 and "结果未知" in result.text
    assert (await publish(browser)).status_code == 409
    assert [p for p, _ in calls].count("product/add_item") == 2


@pytest.mark.anyio
async def test_draft_without_shop(monkeypatch):
    monkeypatch.delenv("SHOPEE_PARTNER_KEY", raising=False)
    copy = {"title": "Blue hat", "description": "Blue cotton hat."}
    client = Mock(close=AsyncMock())
    client.responses.create = AsyncMock(return_value=Mock(output_text=json.dumps(copy)))
    monkeypatch.setattr(main, "create_openai_client", lambda: client)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as browser:
        result = await browser.post("/api/shopee/draft", data={"source": "蓝色棉帽"})
    assert result.json() == copy
    assert "英文" in client.responses.create.await_args.kwargs["instructions"]
    client.close.assert_awaited_once()
