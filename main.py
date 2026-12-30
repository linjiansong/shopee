from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import re
import socket
import ssl
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import UUID

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, DefaultAsyncHttpxClient, OpenAIError

from product_ai import Rating, analyze_image, draft_shopee_copy, image_data_url, rank_candidates, synthesize_listing
from product_images import fetch_main_image, indexed_main_image
from product_page import image_draft_listing, save_product
from shopee_publish import router as shopee_router

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="商品图找同款", version="2.0.0")
app.include_router(shopee_router)
BASE_DIR = Path(__file__).resolve().parent
PRODUCT_DIR = BASE_DIR / "products"
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

MARKETPLACES = {
    "lazada": {"label": "Lazada 菲律宾", "domains": ("lazada.com.ph",)},
    "tiktok": {"label": "TikTok Shop 菲律宾", "domains": ("seller-ph.tiktok.com", "tiktok.com")},
    "amazon": {"label": "Amazon", "domains": ("amazon.com",)},
    "shopee": {"label": "Shopee 菲律宾", "domains": ("seller.shopee.ph", "shopee.ph")},
}
ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_MB", "10")) * 1024 * 1024
TAVILY_URL = "https://api.tavily.com/search"
RESULT_LIMIT = 50
MIN_MATCH = 85
MAX_QUERIES = 4
BATCH_SIZE = 20
IMAGE_BATCH_SIZE = 8
SHOPEE_BROWSER_NOTICE = re.compile(r"this browser is no longer supported", re.IGNORECASE)

# Product IDs are stable across alternate slugs, referral links and tracking parameters.
PRODUCT_PATHS = {
    "amazon": r"/(?:[^/]+/)?(?:dp|gp/product|gp/aw/d|exec/obidos/ASIN)/([a-z0-9]{10})(?:/.*)?",
    "lazada": r"/products/(?:[^/]+-)?i(\d+)(?:-s\d+)?(?:\.html)?/?",
    "tiktok": r"/(?:(?:[a-z]{2}/)?shop/(?:[a-z]{2}/)?(?:pdp|product)|(?:[a-z]{2}/)?pdp|view/product|product)/(?:[^/]+/)?(\d+)/?",
    "shopee": r"/(?:product/(\d+)/(\d+)|[^/]*i\.(\d+)\.(\d+))/?",
}


def create_openai_client() -> AsyncOpenAI:
    base_url = os.getenv("OPENAI_BASE_URL", "").strip() or "https://api.openai.com/v1"
    if os.getenv("OPENAI_API_MODE", "responses").strip().lower() not in ("responses", "chat"):
        raise HTTPException(status_code=503, detail="OPENAI_API_MODE 请填写 responses 或 chat。")
    proxy = os.getenv("OPENAI_PROXY", "").strip()
    try:
        gateway = urlsplit(base_url)
        if (gateway.scheme not in ("http", "https") or not gateway.hostname or gateway.username is not None
                or gateway.query or gateway.fragment or gateway.path.rstrip("/").endswith(("/responses", "/chat/completions"))):
            raise HTTPException(status_code=503, detail="OPENAI_BASE_URL 应填写 API 根地址，通常以 /v1 结尾。")
        if proxy:
            parsed = urlsplit(proxy)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or not parsed.port:
                raise ValueError("invalid proxy")
            if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
                raise ValueError("invalid proxy")
        return AsyncOpenAI(
            api_key=os.environ["OPENAI_API_KEY"],
            base_url=base_url,
            http_client=DefaultAsyncHttpxClient(proxy=proxy) if proxy else None,
        )
    except (httpx.InvalidURL, ValueError, ImportError) as exc:
        raise HTTPException(status_code=503, detail="请检查 OPENAI_PROXY、OPENAI_BASE_URL 和系统代理配置。") from exc


def _connection_detail(stage: str, exc: Exception) -> str:
    # Only return known error descriptions. Exception text may contain proxy credentials.
    reason = "无法建立连接"
    cause = exc
    while cause is not None:
        if isinstance(cause, socket.gaierror):
            reason = "域名解析失败，请检查 DNS"
            break
        if isinstance(cause, ssl.SSLCertVerificationError):
            reason = "TLS 证书验证失败，请检查证书和系统时间"
            break
        if isinstance(cause, httpx.ProxyError):
            reason = "代理连接失败"
            break
        if isinstance(cause, OSError):
            reason = {
                errno.ENETUNREACH: "网络不可达",
                errno.EHOSTUNREACH: "目标主机不可达",
                errno.ECONNREFUSED: "连接被拒绝",
                errno.ECONNRESET: "连接被重置",
            }.get(cause.errno, reason)
        cause = cause.__cause__
    if stage.startswith("OpenAI"):
        hint = "请检查服务器网络和 .env 中的 OPENAI_BASE_URL 或 OPENAI_PROXY 配置。"
    else:
        hint = "请检查服务器到 Tavily 的网络连接和系统代理。"
    return f"{stage}连接失败（{reason}）。{hint}"


def _status_hint(stage: str, response: httpx.Response) -> str:
    code = response.status_code
    if stage.startswith("OpenAI") and code in (400, 401, 403, 404, 405, 422, 501):
        # Gateways use both {"error": "..."} and {"error": {"code": ..., "message": ...}}.
        # Match known errors locally. Never echo an upstream body containing credentials.
        error = re.sub(r"[\s_-]+", "", response.text[:4096].casefold())
        if code == 401 or any(msg in error for msg in (
            "无效的apikey", "apikey无效", "invalidapikey", "incorrectapikey", "认证失败",
        )):
            return "网关认证失败。请核对 .env 中的 OPENAI_API_KEY 是否为此网关签发的有效密钥，修改后重启服务。"
        if any(msg in error for msg in (
            "modelnotfound", "invalidmodel", "模型不存在", "不支持该模型", "获取ai模型失败",
        )):
            return "网关未找到当前模型。请核对 .env 中的 OPENAI_MODEL，选择网关提供且支持图片输入的模型，修改后重启服务。"
        if code == 403:
            return "网关拒绝访问。请核对密钥的接口权限、模型权限和来源 IP 限制。"
        return "请检查 OPENAI_BASE_URL、OPENAI_MODEL 和 OPENAI_API_MODE 是否与网关支持的接口一致。"
    return {
        401: "请检查对应服务的 API 密钥。",
        403: "请检查服务访问权限。",
        429: "请检查调用额度和频率限制。",
    }.get(code, "请检查上游服务状态及请求配置。")


def marketplace_for_url(url: str) -> tuple[str, str] | None:
    """Return marketplace key and label for explicitly supported public domains."""
    if re.search(r"[\s\\\x00-\x1f]", url):
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or parsed.username is not None or parsed.port is not None:
            return None
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    for key, info in MARKETPLACES.items():
        if any(host == domain or host.endswith("." + domain) for domain in info["domains"]):
            return key, info["label"]
    return None


def _prepare_candidates(results: list[dict], seen: set[tuple] | None = None,
                        indexed: dict[str, str] | None = None) -> list[dict]:
    if seen is None:
        seen = set()
    candidates = {}
    for result in results:
        url = str(result.get("url") or "").strip()
        market = marketplace_for_url(url)
        if not market:
            continue
        key, label = market
        path = unquote(urlsplit(url).path)
        match = re.fullmatch(PRODUCT_PATHS[key], path, re.IGNORECASE)
        if not match or ".." in path.split("/"):
            continue
        if key == "tiktok":
            region = re.match(r"/([a-z]{2})/pdp/", path, re.IGNORECASE)
            if region and region[1].lower() != "ph":
                label = f"TikTok Shop {region[1].upper()}"
        identity = (key, *(part.lower() for part in match.groups() if part))
        if identity in seen and identity not in candidates:
            continue
        if indexed is not None:
            source = indexed_main_image(key, result.get("raw_content"))
            if source:
                indexed.setdefault(candidates[identity]["url"] if identity in candidates else url, source)
        title = str(result.get("title") or "").strip()
        description = str(result.get("content") or result.get("snippet") or "").strip()
        if key == "shopee":
            if SHOPEE_BROWSER_NOTICE.search(description):
                description = ""
            if SHOPEE_BROWSER_NOTICE.search(title):
                slug = re.fullmatch(r"/(.+)-i\.\d+\.\d+/?", path, re.IGNORECASE)
                name = " ".join(slug[1].replace("-", " ").split()) if slug else ""
                title = f"（来自链接）{name}" if name else ""
        if identity in candidates:
            previous = candidates[identity]
            if previous["title"] == "商品页面" and title:
                previous["title"] = title[:300]
            if not previous["description"]:
                previous["description"] = description[:900]
            continue
        seen.add(identity)
        candidates[identity] = {
            "url": url,
            "title": title[:300] or "商品页面",
            "description": description[:900],
            "marketplace": label,
        }
    return list(candidates.values())


def _score_candidates(candidates: list[dict], scores: dict[str, Rating]) -> list[dict]:
    matches = []
    for candidate in candidates:
        rating = scores.get(candidate["url"])
        if not rating or not rating.same_product or rating.match_score < MIN_MATCH:
            continue
        matches.append({
            **candidate,
            "match_score": min(100, rating.match_score),
        })
    return matches


def _top_matches(matches: list[dict]) -> list[dict]:
    return sorted(matches, key=lambda item: item["match_score"], reverse=True)[:RESULT_LIMIT]


def normalize_candidates(results: list[dict], scores: dict[str, dict] | None = None) -> list[dict]:
    """Filter out unconfirmed matches and return up to 50 distinct products."""
    ratings = {}
    for url, score in (scores or {}).items():
        if isinstance(score, dict) and score.get("same_product") is True:
            ratings[url] = Rating.model_validate({"id": 0, **score})
    return _top_matches(_score_candidates(_prepare_candidates(results), ratings))


async def _load_main_images(candidates: list[dict], indexed: dict[str, str]) -> list[tuple[dict, str]]:
    slots = asyncio.Semaphore(6)
    async with httpx.AsyncClient(timeout=8, headers={"Accept-Language": "en-US,en;q=0.9"}) as client:
        async def load(candidate):
            url = candidate["url"]
            key, _ = marketplace_for_url(url)
            async with slots:
                try:
                    fetch = fetch_main_image(client, url, MARKETPLACES[key]["domains"], indexed.get(url, ""))
                    return await asyncio.wait_for(fetch, 16)
                except asyncio.TimeoutError:
                    logger.info("获取主图超时 %s", url)
                    return None

        images = await asyncio.gather(*(load(candidate) for candidate in candidates))
    return [(candidate, image) for candidate, image in zip(candidates, images) if image]


async def _score_batches(client: AsyncOpenAI, reference: str, pairs: list[tuple[dict, str]]) -> dict[str, Rating]:
    batches = [pairs[i:i + IMAGE_BATCH_SIZE] for i in range(0, len(pairs), IMAGE_BATCH_SIZE)]
    slots = asyncio.Semaphore(3)

    async def compare(batch):
        async with slots:
            return await rank_candidates(client, reference, [image for _, image in batch])

    ratings = await asyncio.gather(*(compare(batch) for batch in batches), return_exceptions=True)
    by_url, errors = {}, []
    for batch, scores in zip(batches, ratings):
        if isinstance(scores, (OpenAIError, ValueError)):
            errors.append(scores)
        elif isinstance(scores, BaseException):
            raise scores
        else:
            # Model IDs refer only to this batch of successfully loaded images.
            by_url.update({batch[r.id - 1][0]["url"]: r for r in scores
                           if 1 <= r.id <= len(batch) and 0 <= r.match_score <= 100})
    if errors and len(errors) == len(batches):
        raise errors[0]
    return by_url


async def search_marketplaces(api_key: str, query: str) -> tuple[list[dict], list[str]]:
    """Search each marketplace independently so one domain can't consume the whole quota."""
    async with httpx.AsyncClient(timeout=35) as client:
        async def fetch(info: dict) -> list[dict]:
            response = await client.post(TAVILY_URL, headers={"Authorization": f"Bearer {api_key}"}, json={
                "query": query,
                "search_depth": os.getenv("TAVILY_SEARCH_DEPTH", "advanced"),
                "max_results": BATCH_SIZE,
                "include_domains": list(info["domains"]),
                "include_answer": False,
                "include_raw_content": "markdown",
            })
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
                raise ValueError("搜索结果格式错误")
            return [item for item in payload["results"][:BATCH_SIZE] if isinstance(item, dict)]

        responses = await asyncio.gather(*(fetch(info) for info in MARKETPLACES.values()), return_exceptions=True)

    results, failures = [], []
    last_error = None
    for info, response in zip(MARKETPLACES.values(), responses):
        if isinstance(response, (httpx.HTTPError, ValueError)):
            failures.append(info["label"])
            last_error = response
            logger.warning("%s 搜索失败 (%s)", info["label"], type(response).__name__)
        elif isinstance(response, BaseException):
            raise response
        else:
            results.extend(response)
    if last_error and len(failures) == len(MARKETPLACES):
        raise last_error
    return results, failures


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    static = BASE_DIR / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    html = html.replace("{{MAX_UPLOAD_MB}}", str(MAX_UPLOAD_BYTES // (1024 * 1024)))
    # Firefox can reuse unversioned assets across server restarts without revalidation.
    for asset in ("app.js", "shopee.js", "styles.css"):
        path = f"/static/{asset}"
        html = html.replace(path, f"{path}?v={(static / asset).stat().st_mtime_ns}")
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/shopee/draft")
async def shopee_draft(source: str = Form(..., min_length=1, max_length=12000)):
    if not os.getenv("OPENAI_API_KEY"):
        raise HTTPException(503, "请先配置 OPENAI_API_KEY。")
    client = create_openai_client()
    try:
        return await draft_shopee_copy(client, source)
    except (OpenAIError, ValueError):
        raise HTTPException(502, "英文草稿生成失败，请重试或手动编辑。") from None
    finally:
        await client.close()


@app.get("/products/{product_id}.html", response_class=FileResponse)
async def product_page(product_id: UUID, download: bool = False) -> FileResponse:
    path = PRODUCT_DIR / f"{product_id.hex}.html"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="商品页不存在。")
    return FileResponse(
        path, media_type="text/html", filename=path.name if download else None,
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
                 "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:"},
    )


@app.post("/api/search", response_model=None)
async def search(request: Request, file: UploadFile = File(...),
                 include_image: bool = Form(False), image_draft: bool = Form(False)) -> dict[str, Any] | StreamingResponse:
    if not os.getenv("OPENAI_API_KEY") or not os.getenv("TAVILY_API_KEY"):
        raise HTTPException(status_code=503, detail="服务端尚未配置 OPENAI_API_KEY 和 TAVILY_API_KEY。请按 README 设置后重启。")
    content_type = (file.content_type or "").lower()
    if content_type not in ALLOWED_TYPES:
        raise HTTPException(status_code=415, detail="请上传 JPEG、PNG、WebP 或 GIF 图片。")
    try:
        data = await file.read(MAX_UPLOAD_BYTES + 1)
    finally:
        await file.close()
    if not data:
        raise HTTPException(status_code=400, detail="上传图片为空。")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"图片大小不能超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB。")

    events = _search_events(data, content_type, include_image, image_draft)
    accepts = {part.split(";", 1)[0].strip().lower() for part in request.headers.get("accept", "").split(",")}
    if "application/x-ndjson" in accepts:
        logger.info("搜索响应模式：实时进度")
        return StreamingResponse(
            _stream_search(events), media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Content-Type-Options": "nosniff"},
        )

    # Preserve the single JSON response and HTTP error codes for existing API clients.
    logger.info("搜索响应模式：一次性 JSON")
    async with aclosing(events):
        async for event in events:
            if event["type"] == "result":
                return event["data"]
    raise HTTPException(status_code=502, detail="搜索提前结束，未收到结果。")


async def _stream_search(events) -> AsyncIterator[str]:
    try:
        async with aclosing(events):
            async for event in events:
                yield json.dumps(event, ensure_ascii=False) + "\n"
    except HTTPException as exc:
        # HTTP headers have already been sent, so signal errors in the final line.
        yield json.dumps({"type": "error", "status": exc.status_code, "detail": exc.detail},
                         ensure_ascii=False) + "\n"


async def _search_events(data: bytes, content_type: str, include_image: bool,
                         image_draft: bool = False) -> AsyncIterator[dict]:
    started = monotonic()

    def progress(message: str) -> dict:
        logger.info("搜索用时 %.1f 秒，%s", monotonic() - started, message)
        return {"type": "progress", "message": message}

    client = create_openai_client()
    stage = "OpenAI 图片分析"
    try:
        yield progress("正在识别商品图片")
        analysis = await analyze_image(client, data, content_type)
        if not analysis.product:
            raise HTTPException(status_code=422, detail="未识别出商品，请使用主体清晰的图片。")
        queries = list(dict.fromkeys(q for q in analysis.search_queries if q)) or [analysis.product]
        used_queries, matches = [], []
        seen: set[tuple] = set()
        failed_markets: set[str] = set()
        scored = []
        raw_count = 0
        missing_images = 0
        reference = image_data_url(data, content_type)
        queries = queries[:MAX_QUERIES]
        for number, query in enumerate(queries, 1):
            current = f"第 {number}/{len(queries)} 轮"
            stage = "Tavily 公开搜索"
            yield progress(f"{current}，正在搜索四个平台，已入选 {len(matches)} 个")
            used_queries.append(query)
            try:
                results, failures = await search_marketplaces(os.environ["TAVILY_API_KEY"], query)
            except (httpx.HTTPError, ValueError):
                if not matches:
                    raise
                failed_markets.update(info["label"] for info in MARKETPLACES.values())
                break
            failed_markets.update(failures)
            raw_count += len(results)
            indexed = {}
            candidates = _prepare_candidates(results, seen, indexed)
            if not candidates:
                yield progress(f"{current}返回 {len(results)} 条，没有新增候选")
                continue
            yield progress(f"{current}返回 {len(results)} 条，新增 {len(candidates)} 个候选，正在读取商品主图")
            for index, candidate in enumerate(candidates, 1):
                logger.info(
                    "%s 候选商品 %d/%d | %s | %r | %s",
                    current, index, len(candidates), candidate["marketplace"], candidate["title"], candidate["url"],
                )
            pairs = await _load_main_images(candidates, indexed)
            totals = Counter(c["marketplace"] for c in candidates)
            available = Counter(c["marketplace"] for c, _ in pairs)
            for label, total in totals.items():
                logger.info("%s %s 可用主图 %d/%d", current, label, available[label], total)
            skipped = len(candidates) - len(pairs)
            missing_images += skipped
            if not pairs:
                yield progress(f"{current}没有可比对的主图，跳过 {skipped} 个候选")
                continue
            stage = "OpenAI 商品评分"
            yield progress(f"{current}正在比对 {len(pairs)} 张商品主图，跳过 {skipped} 个无可用主图的候选")
            try:
                ratings = await _score_batches(client, reference, pairs)
            except (OpenAIError, ValueError):
                if not matches:
                    raise
                break
            for item, _ in pairs:
                rating = ratings.get(item["url"])
                if rating:
                    scored.append({"url": item["url"], "marketplace": item["marketplace"],
                                   "title": item["title"], "match_score": rating.match_score,
                                   "same_product": rating.same_product})
                    logger.info("%s 主图相似度 %d 分，同款判定 %s | %s", current, rating.match_score,
                                "是" if rating.same_product else "否", item["url"])
            matches.extend(_score_candidates(candidates, ratings))
            yield progress(f"{current}完成 {len(ratings)}/{len(pairs)} 张主图评分，累计通过 {len(matches)} 个")
            if len(matches) >= RESULT_LIMIT:
                break

        matches = _top_matches(matches)
        scored.sort(key=lambda item: item["match_score"], reverse=True)
        best = scored[0]["match_score"] if scored else None
        usable_images = len(seen) - missing_images
        unscored = usable_images - len(scored)
        page = None
        listing = None
        notices = ["仅根据上传图片与商品页主图的视觉相似度判断同款。"]
        if missing_images:
            notices.append(f"{missing_images} 个候选未获取到可用主图，已跳过。")
        if failed_markets:
            notices.append("部分搜索请求失败，涉及" + "、".join(sorted(failed_markets)) + "。")
        if unscored:
            notices.append(f"{unscored} 个候选未能完成评分，已跳过。")
        if scored:
            notices.append(f"共完成 {len(scored)} 张主图评分，最高 {best} 分。")
        if not matches:
            if not raw_count:
                notices.append("未收到公开搜索结果。")
            elif not seen:
                notices.append("搜索结果中没有可识别的商品详情链接。")
            elif not usable_images:
                notices.append("没有可比对的商品主图。")
            elif not scored:
                notices.append("未收到有效的主图评分，请检查视觉模型的多图输入和返回格式。")
            else:
                notices.append(f"没有商品同时满足同款判断和主图相似度至少 {MIN_MATCH} 分的条件。")
            if not image_draft:
                notices.append("未生成商品页。")
        if matches or image_draft:
            try:
                if matches:
                    stage = "OpenAI 商品文案生成"
                    yield progress(f"已保留 {len(matches)} 个同款，正在生成商品页")
                    listing = await synthesize_listing(client, analysis, matches)
                else:
                    yield progress("正在使用原图识别结果生成草稿")
                    listing = image_draft_listing(analysis)
                stage = "HTML 商品页保存"
                filename = await run_in_threadpool(
                    save_product, PRODUCT_DIR, listing, matches, data if include_image else None, content_type,
                )
                page = {"title": listing.title, "url": f"/products/{filename}", "draft": not matches,
                        "download_url": f"/products/{filename}?download=1"}
                if not matches:
                    notices.append("已仅根据上传图片生成待核实草稿。")
            except (OpenAIError, ValueError, OSError) as exc:
                logger.error("%s失败 (%s)", stage, type(exc).__name__)
                notices.append(f"{stage}失败，请稍后重试。")
        elapsed = round(monotonic() - started, 1)
        logger.info("搜索结束，用时 %.1f 秒，返回 %d 条，去重后商品 %d 个，可用主图 %d 张，"
                    "完成评分 %d 张，最高分 %s，入选 %d 个，HTML %s",
                    elapsed, raw_count, len(seen), usable_images, len(scored), best if best is not None else "无",
                    len(matches), "已保存" if page else "未生成")
        yield {"type": "result", "data": {
            "product": analysis.product,
            "visual_features": analysis.visual_features,
            "queries": used_queries,
            "results": matches,
            "review": [] if matches else scored[:5],
            "listing": listing.model_dump() if listing else None,
            "page": page,
            "notice": "".join(notices),
            "stats": {"raw": raw_count, "candidates": len(seen), "missing_images": missing_images,
                      "scored": len(scored), "best_score": best, "elapsed_seconds": elapsed},
        }}
    except (APITimeoutError, httpx.TimeoutException) as exc:
        if isinstance(exc, httpx.ConnectTimeout) or isinstance(exc.__cause__, httpx.ConnectTimeout):
            detail = f"{stage}连接超时，请检查服务器网络和代理设置。"
        else:
            detail = f"{stage}请求超时，请稍后重试。"
        logger.warning("%s (%s)", detail, type(exc).__name__)
        raise HTTPException(status_code=504, detail=detail) from exc
    except (APIConnectionError, httpx.ConnectError, httpx.ProxyError) as exc:
        detail = _connection_detail(stage, exc)
        logger.warning("%s (%s)", detail, type(exc).__name__)
        raise HTTPException(status_code=502, detail=detail) from exc
    except (APIStatusError, httpx.HTTPStatusError) as exc:
        code = exc.response.status_code
        hint = _status_hint(stage, exc.response)
        detail = f"{stage}失败，上游返回 HTTP {code}。{hint}"
        logger.error("%s", detail)
        raise HTTPException(status_code=502, detail=detail) from exc
    except (httpx.HTTPError, OpenAIError, ValueError, KeyError) as exc:
        logger.error("%s失败 (%s)", stage, type(exc).__name__)
        raise HTTPException(status_code=502, detail=f"{stage}失败，请稍后重试。") from exc
    finally:
        await client.close()
