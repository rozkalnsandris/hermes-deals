from __future__ import annotations

from app.current_deals_sql_loader import _PG_RESCUE_IDS_SQL, _PG_WINNER_SQL
from app.weekly_overview_service import _PG_LATEST_SQL


def test_pg_winner_sql_keeps_state_semantics_without_payload_parsing():
    sql = _PG_WINNER_SQL
    assert "DISTINCT ON (state, source_chain, source_store_external_id" in sql
    assert "collected_at DESC, id DESC" in sql
    for state in ("'current'", "'upcoming'", "'expired'", "'unknown'"):
        assert state in sql
    # The classified input stays the full identified history.
    assert "WHERE source_offer_id IS NOT NULL" in sql
    # The hot query must not parse raw_payload per winner row.
    assert "raw_payload" not in sql


def test_pg_rescue_ids_sql_is_token_gated():
    sql = _PG_RESCUE_IDS_SQL
    # Only payload texts containing the marker token are parsed.
    assert "raw_payload::text LIKE '%completeness_rescue_review%'" in sql
    assert "->> 'price_basis'" in sql
    assert "->> 'candidate_key'" in sql


def test_pg_latest_sql_matches_window_ordering():
    sql = _PG_LATEST_SQL
    assert "DISTINCT ON (source_chain, source_store_external_id, source_offer_id)" in sql
    assert "collected_at DESC, id ASC" in sql
    assert "collected_at >= :since" in sql
