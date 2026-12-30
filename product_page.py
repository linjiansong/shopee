from __future__ import annotations

from html import escape
from pathlib import Path
from string import Template
from tempfile import NamedTemporaryFile
from uuid import uuid4

from product_ai import Fact, Listing, image_data_url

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
        photo=photo, highlights=_facts("商品亮点", listing.highlights),
        specs=_facts("规格与细节", listing.specifications),
        checks=f'<aside><h2>待核实事项</h2><ul>{checks}</ul></aside>' if checks else "",
        count=len(matches), sources=sources,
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
