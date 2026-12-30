from __future__ import annotations

from html import escape
from pathlib import Path
from string import Template
from tempfile import NamedTemporaryFile
from uuid import uuid4

from product_ai import Analysis, Fact, Listing, image_data_url

TEMPLATE = Path(__file__).parent / "templates" / "product.html"


def _facts(heading: str, facts: list[Fact]) -> str:
    if not facts:
        return ""
    rows = []
    for fact in facts:
        links = " ".join(f'<a href="#source-{i}" aria-label="来源 {i}">[{i}]</a>'
                         for i in dict.fromkeys(fact.sources))
        rows.append(f"<li>{escape(fact.text)} <small>{links}</small></li>")
    return f'<section><h2>{heading}</h2><ul>{"".join(rows)}</ul></section>'


def image_draft_listing(analysis: Analysis) -> Listing:
    return Listing(
        title=analysis.product, description="以下外观特征由上传图片识别得到，尚未通过同款商品资料核实。",
        highlights=[Fact(text=text, sources=[]) for text in analysis.visual_features if text],
        specifications=[], checks=["请核实图片识别结果、商品型号、尺寸、材质和包装清单后再发布。"],
    )


def save_product(directory: Path, listing: Listing, matches: list[dict],
                 image: bytes | None, content_type: str) -> str:
    """Render a self-contained document and publish it only after a complete write."""
    photo = ""
    if image:
        photo = f'<img src="{image_data_url(image, content_type)}" alt="{escape(listing.title)}">'
    checks = "".join(f"<li>{escape(text)}</li>" for text in listing.checks if text)
    sources = "".join(
        f'<li id="source-{i}"><span>{escape(item["marketplace"])}</span>'
        f'<a href="{escape(item["url"])}" target="_blank" rel="noopener noreferrer">'
        f'{escape(item["title"])} ↗</a><small>主图相似度 {item["match_score"]}</small></li>'
        for i, item in enumerate(matches, 1)
    )
    document = Template(TEMPLATE.read_text(encoding="utf-8")).substitute(
        title=escape(listing.title), description=escape(listing.description),
        kind="商品详情" if matches else "原图草稿 · 待核实",
        source_link=f'<a href="#sources">查看 {len(matches)} 个来源 ↓</a>' if matches else "",
        note="根据公开商品摘要整理，款式和规格请以实物为准。" if matches else "仅依据上传图片整理，未确认同款。",
        photo=photo, highlights=_facts("商品亮点" if matches else "可见外观", listing.highlights),
        specs=_facts("规格与细节", listing.specifications),
        checks=f'<aside><h2>待核实事项</h2><ul>{checks}</ul></aside>' if checks else "",
        references=(f'<section id="sources"><h2>参考商品 · {len(matches)}</h2><ol>{sources}</ol></section>'
                    if matches else ""),
    )
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"{uuid4().hex}.html"
    temp = NamedTemporaryFile(mode="w", dir=directory, encoding="utf-8", delete=False)
    path = Path(temp.name)
    try:
        with temp:
            temp.write(document)
        path.replace(destination)
    finally:
        path.unlink(missing_ok=True)
    return destination.name
