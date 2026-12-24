import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from app.parsers.kaufland import KauflandParserContext, parse_kaufland_snapshot

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def _offer(**overrides):
    base = {
        "offerId": "ART.1_KAV.1",
        "dateFrom": "2026-12-20",
        "dateTo": "2026-12-24",
        "salesFrom": "2026-12-21",
        "salesTo": "2026-12-24",
        "title": "Span. Clementinen ",
        "price": 2.99,
        "discount": 25,
        "unit": "je 1,5-kg-Packg.",
        "detailDescription": "Kl. I",
        "formattedBasePrice": "(1 kg = 2.00)",
        "formattedOldPrice": "3.99",
        "formattedPrice": "2.99",
        "listImage": "https://kaufland.media.schwarz/is/image/schwarz/1",
    }
    base.update(overrides)
    return base


def _page(offers):
    data = {"cycles": [{"categories": [{"offers": offers}]}]}
    return "<html><script>window.x = " + json.dumps({"offerData": data}) + ";</script></html>"


class KauflandParserTest(unittest.TestCase):
    def parse(self, offers):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "page.html"
            path.write_text(_page(offers), encoding="utf-8")
            context = KauflandParserContext(
                snapshot_id=uuid4(),
                source_url="https://filiale.kaufland.de/angebote/uebersicht.html",
                collected_at=NOW,
            )
            return parse_kaufland_snapshot(path, context)

    def test_maps_full_offer(self):
        offers = self.parse([_offer()])
        self.assertEqual(len(offers), 1)
        offer = offers[0]
        self.assertEqual(offer.source_chain, "kaufland")
        self.assertEqual(offer.source_store_external_id, "1503")
        self.assertEqual(offer.product_name_raw, "Span. Clementinen")
        self.assertEqual(offer.price_eur, Decimal("2.99"))
        self.assertEqual(offer.regular_price_eur, Decimal("3.99"))
        self.assertEqual(offer.unit_price_eur, Decimal("2.00"))
        self.assertEqual(offer.unit_label, "1 kg")
        self.assertEqual(offer.package_text_raw, "1,5-kg-Packg.")
        self.assertEqual(offer.discount_percent, 25)
        self.assertIsNone(offer.app_price_eur)
        self.assertEqual(str(offer.valid_from), "2026-12-21")
        self.assertEqual(str(offer.valid_until), "2026-12-24")
        self.assertEqual(offer.parser_version, "kaufland-web-v1")

    def test_card_footnote_title_falls_back_to_subtitle(self):
        offers = self.parse([_offer(
            title="",
            detailTitle="*Mit Kaufland Card",
            subtitle="Kinder-Pyjama \u00bbHarry Potter\u00ab ",
        )])
        self.assertEqual(len(offers), 1)
        self.assertEqual(
            offers[0].product_name_raw, "Kinder-Pyjama \u00bbHarry Potter\u00ab"
        )

    def test_loyalty_price_becomes_app_price(self):
        offers = self.parse([_offer(loyaltyFormattedPrice="2.49*", loyaltyDiscount=17)])
        self.assertEqual(offers[0].app_price_eur, Decimal("2.49"))
        self.assertTrue(offers[0].requires_app)

    def test_dedupes_and_drops_expired_and_priceless(self):
        offers = self.parse([
            _offer(),
            _offer(),
            _offer(offerId="ART.2_KAV.1", salesTo="2026-12-01", dateTo="2026-12-01"),
            _offer(offerId="ART.3_KAV.1", price=0),
            _offer(offerId="ART.4_KAV.1", title="  "),
        ])
        self.assertEqual(len(offers), 1)

    def test_missing_offer_data_raises(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "page.html"
            path.write_text("<html></html>", encoding="utf-8")
            context = KauflandParserContext(
                snapshot_id=uuid4(),
                source_url="https://filiale.kaufland.de/angebote/uebersicht.html",
                collected_at=NOW,
            )
            with self.assertRaises(ValueError):
                parse_kaufland_snapshot(path, context)


if __name__ == "__main__":
    unittest.main()
