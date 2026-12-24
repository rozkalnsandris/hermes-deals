import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import fitz

from app.parsers.lidl_flyer import LidlFlyerContext, parse_lidl_flyer_pdf

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def _pdf(tiles) -> bytes:
    """Build a one-page flyer with the given (x, y, size, text) spans."""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    for x, y, size, text in tiles:
        page.insert_text((x, y), text, fontsize=size)
    return doc.tobytes()


def _context():
    return LidlFlyerContext(
        snapshot_id=uuid4(),
        source_url="https://endpoints.leaflets.schwarz/v4/flyer?x=1",
        collected_at=NOW,
        flyer_id="testflyer",
        flyer_from=date(2026, 12, 21),
        flyer_until=date(2026, 12, 26),
    )


class LidlFlyerParserTest(unittest.TestCase):
    def test_plain_tile(self):
        pdf = _pdf([
            (14, 30, 23, "Ab Mo. 21.12. bis Do. 24.12."),
            (14, 120, 10, "MÖVENPICK Eis"),
            (14, 140, 8, "Versch. Sorten."),
            (14, 160, 8, "Je 500 ml; 1 l = 2.98"),
            (14, 180, 8, "Normalpreis: 3.99"),
            (14, 220, 20, "-63%"),
            (14, 260, 40, "1.49*"),
        ])
        offers = parse_lidl_flyer_pdf(pdf, _context())
        self.assertEqual(len(offers), 1)
        offer = offers[0]
        self.assertEqual(offer.product_name_raw, "MÖVENPICK Eis")
        self.assertEqual(offer.price_eur, Decimal("1.49"))
        self.assertEqual(offer.regular_price_eur, Decimal("3.99"))
        self.assertEqual(offer.unit_price_eur, Decimal("2.98"))
        self.assertEqual(offer.unit_label, "1 l")
        self.assertEqual(offer.package_text_raw, "500 ml")
        self.assertEqual(offer.discount_percent, 63)
        self.assertEqual(str(offer.valid_from), "2026-12-21")
        self.assertEqual(str(offer.valid_until), "2026-12-24")
        self.assertEqual(offer.parser_version, "lidl-flyer-text-v1")

    def test_editorial_blurb_is_not_a_product(self):
        pdf = _pdf([
            (14, 30, 23, "Ab Mo. 21.12. bis Do. 24.12."),
            (14, 120, 10, "& Ein gemeinsames Projekt mit Lidl"),
            (14, 140, 10, "für die Leseförderung."),
            (14, 260, 40, "9.99*"),
        ])
        offers = parse_lidl_flyer_pdf(pdf, _context())
        self.assertEqual(offers, [])

    def test_plus_tile_with_public_price(self):
        pdf = _pdf([
            (14, 120, 10, "Weihnachtsstrauß"),
            (14, 140, 8, "Versch. Varianten."),
            (14, 160, 8, "Je Strauß"),
            (14, 190, 20, "9.99*"),
            (14, 210, 7, "Mit Lidl Plus"),
            (14, 230, 20, "-10%"),
            (14, 280, 40, "8.99*"),
        ])
        offers = parse_lidl_flyer_pdf(pdf, _context())
        self.assertEqual(len(offers), 1)
        offer = offers[0]
        self.assertEqual(offer.price_eur, Decimal("9.99"))
        self.assertEqual(offer.app_price_eur, Decimal("8.99"))
        self.assertTrue(offer.requires_app)

    def test_plus_tile_without_public_price_uses_normalpreis(self):
        pdf = _pdf([
            (14, 120, 10, "Feldsalat"),
            (14, 140, 8, "Klasse I"),
            (14, 160, 8, "Je 150 g; 1 kg = 6.33"),
            (14, 180, 8, "Normalpreis: 1.19"),
            (14, 200, 7, "Mit Lidl Plus"),
            (14, 220, 20, "-20%"),
            (14, 260, 40, "0.95*"),
        ])
        offers = parse_lidl_flyer_pdf(pdf, _context())
        self.assertEqual(len(offers), 1)
        offer = offers[0]
        self.assertEqual(offer.price_eur, Decimal("1.19"))
        self.assertEqual(offer.app_price_eur, Decimal("0.95"))
        self.assertIsNone(offer.regular_price_eur)


if __name__ == "__main__":
    unittest.main()
