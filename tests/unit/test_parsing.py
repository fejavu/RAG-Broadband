"""Fast tests for parsing helpers that do not need the source HTML."""

from __future__ import annotations

from ragbot.ingest.products import parse_date, parse_int, parse_speed_mbps, parse_yuan


def test_parse_date_variants() -> None:
    assert parse_date("2026年7月29日") == "2026-07-29"
    assert parse_date("2024-11-21") == "2024-11-21"
    assert parse_date("2026/5/15") == "2026-05-15"
    assert parse_date("/") is None


def test_parse_yuan_ignores_annotations() -> None:
    assert parse_yuan("399注：20260515起加装超清权益加收安装调测费200元") == 399
    assert parse_yuan("100元") == 100
    assert parse_yuan("/") is None


def test_parse_speed_prefers_downstream() -> None:
    assert parse_speed_mbps("上行1000M下行10000M") == 10000
    assert parse_speed_mbps("1000M") == 1000
    assert parse_speed_mbps("/") is None


def test_parse_int_from_units() -> None:
    assert parse_int("100") == 100
    assert parse_int("20G国内") == 20
