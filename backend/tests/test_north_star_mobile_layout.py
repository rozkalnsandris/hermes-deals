"""#1316: mobile layout fixes from the phone audit (defects D1-D10).

The audit measured the live overview at 360/390px: the winner panel sat
4+ screens deep, the offers panel hid its discount/savings columns, the
offer grid collapsed to one column at 360px (~29 screens), the store
scroller gave no hint of more cards, the bottom-bar list label wrapped
and clipped, touch targets under 44px were systemic, the sync warning
lived only inside the drawer, the hero repeated the date three times,
meal pills repeated the coverage text, and north-star.css kept trap
rules (22px check target, 8px store small print) for the next component
to inherit. These tests pin the fixes; the panel order and the badge
pill are Andris's approved decisions of 2026-12-25.
"""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "backend" / "app" / "north_star" / "static"
TEMPLATES = ROOT / "backend" / "app" / "north_star" / "templates"
MODERN = (STATIC / "modern.css").read_text(encoding="utf-8")
NORTH_STAR = (STATIC / "north-star.css").read_text(encoding="utf-8")
DARK = (STATIC / "dark.css").read_text(encoding="utf-8")
INDEX = (TEMPLATES / "index.html").read_text(encoding="utf-8")
COMPONENTS = (TEMPLATES / "components.html").read_text(encoding="utf-8")


def _mobile_block(css: str) -> str:
    start = css.index("@media (max-width:760px) {")
    return css[start:css.index("@media (max-width:380px) {", start)]


MOBILE = _mobile_block(MODERN)


def test_mobile_overview_order_puts_the_winner_first() -> None:
    # D1: winner -> offers -> list -> meals -> comparison -> week ->
    # history, only at <=760px; desktop placement stays as it was.
    for selector, order in (
        (".store-panel", 1), (".offers-panel", 2), (".shopping-panel", 3),
        (".meals-panel", 4), (".comparison-panel", 5), (".weekly-panel", 6),
        (".history-panel", 7),
    ):
        assert f".dashboard-grid {selector} {{ order: {order}; }}" in MODERN
    assert ".dashboard-grid .store-panel { grid-column: 1 / -1; order: 0; }" in MODERN


def test_mobile_hero_is_compact() -> None:
    # D8: no week-brief card (its basket total duplicates the shopping
    # panel footer), no third copy of the selected date, smaller H1.
    assert ".week-brief { display: none; }" in MOBILE
    assert ".selected-date-summary { display: none; }" in MOBILE
    assert ".page-heading h1 { font-size: 1.375rem; line-height: 1.18; }" in MOBILE


def test_offer_grid_keeps_two_columns_at_360px() -> None:
    # D3: the <=380px block no longer collapses the grid to one column
    # and no longer inflates the visual to 170px.
    narrow = MODERN[MODERN.index("@media (max-width:380px) {"):]
    narrow = narrow[:narrow.index("@media (prefers-reduced-motion: reduce)")]
    assert "grid-template-columns: repeat(2,minmax(0,1fr))" in narrow
    assert ".offer-visual { height: 170px; }" not in MODERN


def test_offers_panel_badge_rides_in_the_price_cell_on_mobile() -> None:
    # D2: the columns stay hidden at <=760px, so the same gated numbers
    # (discount % and savings, or the source-printed discount) render as
    # a pill inside the price cell; desktop keeps the columns.
    assert 'class="mobile-deal-badge"' in COMPONENTS
    assert '<span class="discount">−{{ p.discount }}%</span>' in COMPONENTS
    assert "ietaupi {{ p.savings_label }}" in COMPONENTS
    assert '<span class="discount discount-source">−{{ p.source_discount }}%</span>' in COMPONENTS
    assert ".mobile-deal-badge{display:none}" in NORTH_STAR
    assert ".mobile-deal-badge { display: flex;" in MOBILE
    assert ".discount-column{display:none}" in NORTH_STAR
    assert ".savings-column{display:none}" in NORTH_STAR


def test_store_scroller_hints_at_more_cards() -> None:
    # D4: narrower cards peek the next one by >=24px, snapping is on,
    # the right edge fades, cards size to content, headings may wrap.
    assert "grid-template-columns: repeat(5,minmax(128px,1fr))" in MOBILE
    assert "scroll-snap-type: x proximity" in MOBILE
    assert "mask-image: linear-gradient(to right,#000 calc(100% - 26px),transparent)" in MOBILE
    assert ".store-score { padding: 13px; scroll-snap-align: start; }" in MOBILE
    assert "align-items: start" in MOBILE
    assert ".store-score-heading { font-size: .75rem; white-space: normal; }" in MOBILE


def test_bottom_bar_uses_the_short_list_label() -> None:
    # D5: Material navigation labels never wrap or truncate; the bar
    # says "Saraksts" while the sidebar keeps the full name + badge.
    assert "('list','Iepirkumu saraksts','Saraksts')" in INDEX
    assert "{{ icon(id,21) }}<span>{{ short_label }}</span>" in INDEX
    assert "('list','Iepirkumu saraksts')" in INDEX  # sidebar tuple
    assert ".mobile-bottom a span, .mobile-bottom button span { white-space: nowrap; }" in MOBILE


def test_touch_targets_package() -> None:
    # D6: standalone actions reach 44px on mobile; links keep at least
    # the 24px WCAG 2.5.8 floor everywhere.
    assert ".text-link { font-size: .8125rem; min-height: 44px; }" in MOBILE
    assert "small .text-link { min-height: 24px; }" in MOBILE
    assert "min-height:24px" in NORTH_STAR  # base .text-link floor
    assert ".deal-table .row-actions .icon-button { min-width: 44px; min-height: 44px; }" in MOBILE
    assert ".dialog-header .icon-button, .mobile-close { min-width: 44px; min-height: 44px; }" in MOBILE
    assert ".avatar { width: 44px; height: 44px; }" in MOBILE
    assert ".offer-title { display: flex; align-items: center; min-height: 44px; }" in MOBILE
    assert '.settings-form input[type="number"] { min-width: 110px; }' in MOBILE


def test_sync_warning_is_visible_without_opening_the_drawer() -> None:
    # D7: a warning-only strip under the top bar opens the same drawer
    # as every other menu opener; the green state renders nothing.
    assert "sync_status.state == 'warning'" in INDEX
    assert 'class="sync-alert" data-menu-open' in INDEX
    assert ".sync-alert { display: none;" in MODERN
    assert ".sync-alert { display: flex; }" in MOBILE
    assert ".sync-alert { background: #2a2110;" in DARK


def test_north_star_trap_rules_are_gone() -> None:
    # D10: no 22px check target and no 8px store-card small print left
    # in the <=760px layer for a future component to inherit.
    assert ".check-button{width:22px;height:22px}" not in NORTH_STAR
    assert ".store-saving,.partial-label,.store-score small{font-size:11px}" in NORTH_STAR


def test_asset_versions_bumped_for_changed_layers() -> None:
    assert "north-star.css?v=mobile-layout-v2" in INDEX
    assert "modern.css?v=mobile-layout-v16" in INDEX
    assert "dark.css?v=dark-shell-v7" in INDEX
