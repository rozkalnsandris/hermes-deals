"""Fragment (anchor) navigation for the north-star UI.

Boosted htmx swaps never trigger the browser's native fragment
jump, so "Skatit recepti" links (...#recipe-<id>) and ingredient
return links (...#ingredient-<recipe>-<ingredient>) landed at the
top of the recipes list. north-star.js now scrolls to the URL
fragment after the initial load and after every content swap, and
the targets carry a scroll margin below the sticky topbar.
"""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "backend" / "app" / "north_star" / "static"
TEMPLATES = ROOT / "backend" / "app" / "north_star" / "templates"
JS = (STATIC / "north-star.js").read_text(encoding="utf-8")
CSS = (STATIC / "north-star.css").read_text(encoding="utf-8")
INDEX = (TEMPLATES / "index.html").read_text(encoding="utf-8")


def test_js_scrolls_to_url_fragment():
    assert "function scrollToUrlFragment()" in JS
    assert "location.hash" in JS
    assert "scrollIntoView" in JS
    # called from initialize(), which runs on load and after swaps
    init = JS[JS.index("function initialize("):]
    assert "scrollToUrlFragment();" in init[: init.index("document.addEventListener('error'")]


def test_fragment_targets_have_scroll_margin():
    assert "scroll-margin-top" in CSS


def test_asset_tokens_bumped():
    assert "north-star.css?v=anchor-scroll-v1" in INDEX
    assert "north-star.js?v=anchor-scroll-v2" in INDEX


def test_fragment_scroll_also_runs_after_settle():
    # htmx scrolls the swap target to the top during its settle
    # phase; the fragment scroll has to run after that to stick.
    assert "htmx:afterSettle" in JS
    assert "requestAnimationFrame" in JS
