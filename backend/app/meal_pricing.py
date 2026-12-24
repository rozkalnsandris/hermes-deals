"""Household-selected ingredient offers; quantities reuse the package normalizer."""
from decimal import Decimal, ROUND_CEILING
import re

from app.meal_service import RECIPES
from app.product_normalizer import parse_package_text

INGREDIENTS = {key: {"id": key, "name": name, "unit": unit}
               for recipe in RECIPES for key, name, amount, unit in recipe["ingredients"]}
# Reject ranges, alternative sizes and combined bases rather than choosing the
# first number from an ambiguous label. Existing normalizer owns conversion.
# A single metric amount may carry one packaging noun, in the hyphenated
# retail form ("600-g-Packung", "1-kg-Schale") or spaced ("500 g Schale",
# "2,5 kg Netz"); ranges still fail because they contain two amounts.
_PACKAGING_NOUN = r"(?:packung|packg\.?|schale|netz|beutel|glas|dose|becher|flasche|box|tüte|tute|korb|eimer)"
SIMPLE_PACKAGE = re.compile(
    r"(?:(?:\d+\s*[x×]\s*)?\d+(?:[.,]\d+)?\s*-?\s*(?:kg|g|mg|l|ml|cl)"
    r"(?:\s*-?\s*" + _PACKAGING_NOUN + r")?"
    r"|\d+\s*(?:stück|stueck|stk\.?|er\s*[-–—]?\s*packung)|stück|stueck)",
    re.I,
)


# Household decision (2026-12-24): for cream only, a package printed
# in grams counts as the same amount in millilitres. Whipping cream's
# density is ~1 g/ml and retailers print it both ways ("200 g" at
# Lidl); every other ingredient keeps the strict unit match.
_GRAM_VOLUME_INGREDIENTS = frozenset({"cream"})


def package_amount(row, unit, ingredient_key=None):
    if row.pricing_mode not in {None, "fixed_package"}:
        return None
    text = (row.package_text_raw or "").strip()
    if not SIMPLE_PACKAGE.fullmatch(text):
        return None
    parsed = parse_package_text(text)
    expected = {"g": "g", "ml": "ml", "gab.": "piece"}.get(unit)
    if parsed.item_quantity_unit != expected:
        if not (
            expected == "ml"
            and parsed.item_quantity_unit == "g"
            and ingredient_key in _GRAM_VOLUME_INGREDIENTS
        ):
            return None
    count = parsed.pack_count or 1
    return Decimal(count) if expected == "piece" else parsed.item_quantity_value * count if parsed.item_quantity_value else None


def requirement_price(row, amount, unit, pack_price, ingredient_key=None):
    size = package_amount(row, unit, ingredient_key)
    if not size or pack_price is None:
        return None
    ratio = Decimal(amount) / size
    packs = int(ratio.to_integral_value(rounding=ROUND_CEILING))
    return {"packs": packs, "used_cost": ratio * pack_price, "purchase_cost": packs * pack_price}


def _fold_name(value):
    return (
        (value or "")
        .casefold()
        .replace("ä", "a")
        .replace("ö", "o")
        .replace("ü", "u")
    )


# Conservative concept rules for automatic ingredient pricing:
# (include substrings, exclude substrings, require-any substrings).
# A product prices an ingredient automatically only when its
# normalized name clearly names that ingredient and none of the
# look-alike products (desserts, spices, prepared dishes, deli
# slices) match. No match is always preferred over a wrong match;
# the chosen product name is shown on the recipe card.
AUTO_CONCEPT_RULES = {
    "chicken": (("hahnchenbrust", "brustfilet"), ("hauchfein", "aufschnitt", "wurst"), ("hahnchen",)),
    "tortilla": (("tortilla",), ("chips", "sauce", "sosse", "dip"), ()),
    "pepper": (
        ("paprika",),
        ("pulver", "gewurz", "chips", "paste", "gefullt", "sauce", "sosse", "mark", "essig"),
        (),
    ),
    "salad": (
        ("feldsalat", "kopfsalat", "eisbergsalat", "rucola", "blattsalat", "salatherzen"),
        ("dressing", "sauce", "sosse", "gurke", "rohkost", "antipasti", "herzhafte"),
        (),
    ),
    "pasta": (
        ("nudeln", "spaghetti", "penne", "fusilli", "makkaroni", "pasta"),
        ("instant", "salat", "suppe", "gericht", "zahnpasta", "sauce", "sosse"),
        (),
    ),
    "tomato": (
        ("tomaten", "tomate"),
        ("mark", "sauce", "sosse", "ketchup", "passiert", "suppe", "saft", "getrocknet"),
        (),
    ),
    "potato": (
        ("kartoffel",),
        ("suss", "chips", "puree", "knodel", "gratin", "herzogin", "salat", "puffer", "kroketten", "pommes", "frites"),
        (),
    ),
    "beans": (
        ("bohnen",),
        ("kaffee", "grune", "stangen", "schnitt", "salat", "soja"),
        ("kidney", "weiss", "dose", "konserve"),
    ),
    "oil": (
        ("olivenol", "sonnenblumenol", "rapsol", "speiseol", "kokosol"),
        ("kapseln", "zusatz", "schwarzkuemmel"),
        (),
    ),
    "eggs": (
        ("eier",),
        ("likor", "nudeln", "stich", "salat", "mayonnaise", "konfekt", "oster", "schokolade"),
        (),
    ),
    "milk": (
        ("milch",),
        ("reis", "schnitte", "kaffee", "pulver", "shake", "drink", "schokolade", "dessert", "pingu", "likor", "brotchen", "brot", "zucker"),
        (),
    ),
    "cheese": (
        ("kase",),
        ("frischkase", "huttenkase", "kuchen", "weichkase", "streichkase", "quark"),
        (),
    ),
    "salmon": (
        ("lachs",),
        ("forelle", "lamm", "rollchen", "flamm", "ersatz", "lachsol", "hering", "schinken", "creme", "aufstrich", "salat", "topping", "mariniert", "kruste"),
        (),
    ),
    "rice": (
        ("reis",),
        ("milchreis", "waffel", "drink", "nudeln", "essig", "salat", "pfanne", "fertig", "preisel"),
        (),
    ),
    "cream": (
        ("sahne",),
        ("hering", "torte", "platte", "bonbon", "steif", "kuchen", "dessert", "likor"),
        (),
    ),
}


def match_auto_concept(normalized_name):
    """Return the recipe ingredient key a product clearly is, or None."""
    name = _fold_name(normalized_name)
    for key, (includes, excludes, requires) in AUTO_CONCEPT_RULES.items():
        if not any(part in name for part in includes):
            continue
        if any(part in name for part in excludes):
            continue
        if requires and not any(part in name for part in requires):
            continue
        return key
    return None
