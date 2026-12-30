"""Single-shop Shopee PH publishing. Run this module once to authorize the shop."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from getpass import getpass
from io import BytesIO
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError, model_validator
from shopee_sdk import (Environment, JSONFileTokenStore, ShopeeAPIError, ShopeeClient,
                        ShopeeError, ShopeeTokenError)

STATE_DIR = Path(__file__).parent / ".shopee"
# Shopee signs query strings containing the shop access token. Never log these URLs.
logging.getLogger("httpx").addFilter(lambda record: "access_token=" not in record.getMessage()
                                    and "sign=" not in record.getMessage())


@dataclass(frozen=True)
class Shop:
    environment: str
    partner_id: int
    shop_id: int

    @property
    def folder(self) -> Path:
        return STATE_DIR / self.environment / f"{self.partner_id}-{self.shop_id}"

    def client(self) -> ShopeeClient:
        return ShopeeClient(
            self.partner_id, os.environ["SHOPEE_PARTNER_KEY"].strip(),
            environment=Environment[self.environment.upper()], shop_id=self.shop_id,
            token_store=JSONFileTokenStore(self.folder / "tokens.json"), retries=0,
        )


def settings() -> Shop:
    environment = os.getenv("SHOPEE_ENV", "sandbox").strip().lower()
    if environment not in ("sandbox", "production"):
        raise HTTPException(503, "SHOPEE_ENV 只能填写 sandbox 或 production。")
    try:
        partner = int(os.environ["SHOPEE_PARTNER_ID"])
        shop = int(os.environ["SHOPEE_SHOP_ID"])
        if min(partner, shop) <= 0 or not os.environ["SHOPEE_PARTNER_KEY"].strip():
            raise ValueError
    except (KeyError, ValueError):
        raise HTTPException(503, "请在 .env 配置 Shopee 应用和店铺，并运行 python shopee_publish.py 授权。") from None
    return Shop(environment, partner, shop)


def require_operator(authorization: str = Header("")) -> Shop:
    password = os.getenv("SHOPEE_PUBLISH_KEY", "").strip()
    if not password:
        raise HTTPException(503, "尚未设置 SHOPEE_PUBLISH_KEY，请按 README 配置上架功能。")
    if not secrets.compare_digest(authorization.encode(), f"Bearer {password}".encode()):
        raise HTTPException(401, "上架口令错误。")
    return settings()


@contextmanager
def platform_errors():
    try:
        yield
    except ShopeeTokenError:
        raise HTTPException(503, "店铺未授权或授权失效，请运行 python shopee_publish.py 重新授权。") from None
    except ShopeeAPIError as exc:
        code = exc.error if re.fullmatch(r"[\w.\-]{1,80}", exc.error) else "API error"
        # Only report known field names. Upstream errors may quote signed request parameters.
        hints = {
            "token": "请重新授权店铺。", "permission": "请检查应用的接口权限。",
            "sign": "请检查应用密钥、环境和系统时间。", "brand": "请核对品牌 ID 和品牌名称。",
            "attribute": "请核对必填属性及属性值。", "category": "请核对商品类目。",
            "logistic": "请核对物流渠道及包裹尺寸。", "weight": "请核对包裹重量。",
            "stock": "请核对库存和仓库 ID。", "price": "请核对售价。",
            "image": "请核对商品图片。", "description": "请检查英文描述的长度和内容。",
            "item_name": "请检查商品标题的长度和内容。",
        }
        error = (exc.error + " " + exc.message).lower()
        hint = next((tip for name, tip in hints.items() if name in error), "请检查授权及商品资料。")
        raise HTTPException(502, f"Shopee 返回 {code}，{hint}") from None
    except (ShopeeError, OSError, ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(502, "Shopee 请求或响应异常，请检查连接和店铺授权。") from None


def verify_shop(client: ShopeeClient) -> str:
    info = client.shop.get_shop_info()
    if info.region != "PH":
        raise HTTPException(409, "该店铺不是菲律宾站，已停止操作。")
    return info.shop_name or "Shopee PH"


def authorize() -> None:
    load_dotenv()
    shop = settings()
    redirect = os.getenv("SHOPEE_REDIRECT_URI", "").strip()
    target = urlsplit(redirect)
    if target.scheme != "https" or not target.hostname or target.query or target.fragment:
        raise HTTPException(400, "请配置 SHOPEE_REDIRECT_URI，使用你控制的已登记 HTTPS 回调地址，不带参数。")
    state = secrets.token_urlsafe(32)
    with shop.client() as client:
        print(f"环境 {shop.environment}，店铺 {shop.shop_id}。请使用该店铺账号在浏览器中打开")
        print(client.authorization_url(redirect, state=state))
        callback = urlsplit(getpass("授权后粘贴浏览器地址栏中的完整回调链接（输入隐藏） "))
        args = parse_qs(callback.query)
        if (callback._replace(query="", fragment="") != target or args.get("state") != [state]
                or args.get("shop_id") != [str(shop.shop_id)] or len(args.get("code", [])) != 1):
            raise HTTPException(400, "回调地址、店铺或授权参数不匹配，未换取令牌。请使用单店铺账号重新授权。")
        client.get_access_token(args["code"][0], shop_id=shop.shop_id)
        print("授权成功", verify_shop(client))


class Fields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AttributeValue(Fields):
    value_id: int = Field(ge=0)
    original_value_name: str | None = Field(default=None, max_length=300)
    value_unit: str | None = Field(default=None, max_length=50)


class Attribute(Fields):
    attribute_id: PositiveInt
    attribute_value_list: list[AttributeValue] = Field(min_length=1, max_length=50)


class Product(Fields):
    title: str = Field(min_length=5, max_length=120)
    description: str = Field(min_length=20, max_length=3000)
    sku: str = Field(min_length=1, max_length=100)
    price: Decimal = Field(gt=0, decimal_places=2, max_digits=12)
    stock: int = Field(gt=0, le=999999)
    weight: Decimal = Field(gt=0, decimal_places=3, max_digits=8)
    length: PositiveInt
    width: PositiveInt
    height: PositiveInt
    category_id: PositiveInt
    logistic_id: PositiveInt
    size_id: PositiveInt | None = None
    shipping_fee: Decimal | None = Field(default=None, ge=0, decimal_places=2, max_digits=10)
    location_id: str = Field(default="", max_length=64)
    brand_id: int | None = Field(default=None, ge=0)
    brand_name: str = Field(default="", max_length=100)
    attributes: list[Attribute] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def check_brand(self):
        if (self.brand_id is None) != (not self.brand_name):
            raise ValueError("品牌 ID 与名称需要一起填写")
        return self

    def payload(self, image_id: str) -> dict:
        logistics = {"logistic_id": self.logistic_id, "enabled": True}
        if self.size_id:
            logistics["size_id"] = self.size_id
        if self.shipping_fee is not None:
            logistics["shipping_fee"] = float(self.shipping_fee)
        stock = {"stock": self.stock}
        if self.location_id:
            stock["location_id"] = self.location_id
        item = {
            "item_name": self.title, "description": self.description, "description_type": "normal",
            "item_sku": self.sku, "item_status": "NORMAL", "original_price": float(self.price),
            "seller_stock": [stock], "weight": float(self.weight), "category_id": self.category_id,
            "dimension": {"package_length": self.length, "package_width": self.width, "package_height": self.height},
            "image": {"image_id_list": [image_id]}, "logistic_info": [logistics],
            "attribute_list": [attr.model_dump(exclude_none=True) for attr in self.attributes],
        }
        if self.brand_id is not None:
            item["brand"] = {"brand_id": self.brand_id, "original_brand_name": self.brand_name}
        return item


def photo_bytes(file: UploadFile) -> bytes:
    limit = int(os.getenv("MAX_UPLOAD_MB", "10")) * 1024 * 1024
    data = file.file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, "图片超过上传限制。")
    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "GIF", "WEBP")) as image:
            if image.width * image.height > 25_000_000 or getattr(image, "is_animated", False):
                raise ValueError
            image.thumbnail((1600, 1600))
            photo = ImageOps.exif_transpose(image).convert("RGBA")
            canvas = Image.new("RGB", photo.size, "white")
            canvas.paste(photo, mask=photo.getchannel("A"))
            output = BytesIO()
            canvas.save(output, "JPEG", quality=92)
            return output.getvalue()
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError):
        raise HTTPException(422, "请使用有效的静态商品图片，最多 2500 万像素。") from None


router = APIRouter(prefix="/api/shopee")


def categories(rows: list[dict]) -> list[dict]:
    by_id = {row["category_id"]: row for row in rows}
    result = []
    for key, row in by_id.items():
        if row.get("has_children"):
            continue
        names = []
        while row and len(names) < 10:
            names.append(row.get("display_category_name") or row["original_category_name"])
            row = by_id.get(row.get("parent_category_id"))
        result.append({"id": key, "name": " / ".join(reversed(names))})
    return result


@router.post("/options")
def options(title: str = Form("", max_length=120), shop: Shop = Depends(require_operator)):
    with platform_errors(), shop.client() as client:
        name = verify_shop(client)
        leaves = categories(client.product.get_category("en")["category_list"])
        channels = client.logistics.get_channel_list()["logistics_channel_list"]
        recommended = []
        if title.strip():
            try:
                result = client.request("GET", "product/category_recommend", params={"item_name": title})
                recommended = result.get("category_id", result.get("category_id_list", []))
            except ShopeeError:
                pass  # Recommendation is optional, the seller can still choose a leaf.
        return {
            "environment": shop.environment, "shop_id": str(shop.shop_id), "name": name,
            "categories": leaves, "recommended": recommended,
            "channels": [{"id": c["logistics_channel_id"], "name": c["logistics_channel_name"],
                          "fee_type": c.get("fee_type"), "sizes": c.get("size_list", [])}
                         for c in channels if c.get("enabled")],
        }


@router.get("/attributes/{category_id}")
def attributes(category_id: PositiveInt, shop: Shop = Depends(require_operator)):
    with platform_errors(), shop.client() as client:
        data = client.request("GET", "product/get_attribute_tree",
                              params={"category_id_list": str(category_id), "language": "en"})
        for node in data["list"]:
            if int(node["category_id"]) == category_id and not node.get("warning"):
                return [a for a in node["attribute_tree"] if a.get("mandatory")]
        raise HTTPException(502, "未能读取该类目的必填属性。")


def submit(client: ShopeeClient, shop: Shop, product: Product, photo: bytes) -> dict:
    verify_shop(client)
    shop.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Exclusive create also protects against simultaneous requests from multiple workers.
    key = hashlib.sha256(product.sku.casefold().encode()).hexdigest()
    receipt = shop.folder / f"{key}.txt"
    try:
        with receipt.open("x", encoding="utf-8") as f:
            f.write(product.sku)
    except FileExistsError:
        raise HTTPException(409, "此 SKU 已提交或正在处理，请在卖家中心核对，避免重复发布。") from None
    try:
        uploaded = client.media_space.upload_image(("product.jpg", photo))
        if len(uploaded.image_ids) != 1 or not uploaded.image_ids[0]:
            raise HTTPException(502, "Shopee 未接受商品图片，请更换图片。")
        body = product.payload(uploaded.image_ids[0])
    except Exception:
        receipt.unlink(missing_ok=True)  # No item creation was attempted.
        raise
    try:
        response = client.product.add_item(body)
        item_id = int(response["item_id"])
        if item_id <= 0:
            raise ValueError
    except ShopeeAPIError as exc:
        if (exc.status_code and exc.status_code < 500
                and not any(s in exc.error.lower() for s in ("server", "timeout", "internal", "system"))):
            receipt.unlink(missing_ok=True)
            raise
        raise HTTPException(502, "发布结果未知，请在卖家中心按 SKU 核对，切勿重复发布。") from None
    except (ShopeeError, TypeError, KeyError, ValueError):
        raise HTTPException(502, "发布结果未知，请在卖家中心按 SKU 核对，切勿重复发布。") from None
    try:
        with receipt.open("a", encoding="utf-8") as f:
            f.write(f"\n{item_id}\n")
    except OSError:
        # The shop already created the item. Return its ID even if local storage is full.
        logging.getLogger(__name__).error("商品 %s 已创建，但编号未写入本地记录。", item_id)
    return {"item_id": str(item_id), "environment": shop.environment,
            "url": f"https://shopee.ph/product/{shop.shop_id}/{item_id}" if shop.environment == "production" else None}


@router.post("/publish")
def publish(file: UploadFile = File(...), product: str = Form(..., max_length=64000),
            confirmed: Literal["yes"] = Form(...), shop_id: str = Form(...),
            environment: Literal["sandbox", "production"] = Form(...), shop: Shop = Depends(require_operator)):
    if (environment, shop_id) != (shop.environment, str(shop.shop_id)):
        raise HTTPException(409, "店铺或发布环境已变更，请重新读取店铺并预览。")
    try:
        item = Product.model_validate_json(product)
    except ValidationError as exc:
        problem = exc.errors(include_input=False)[0]
        field = ".".join(map(str, problem["loc"])) or "商品"
        raise HTTPException(422, f"请检查 {field} 的格式、长度和数值。") from None
    photo = photo_bytes(file)
    with platform_errors(), shop.client() as client:
        return submit(client, shop, item, photo)


if __name__ == "__main__":
    try:
        with platform_errors():
            authorize()
    except HTTPException as exc:
        raise SystemExit(exc.detail) from None
