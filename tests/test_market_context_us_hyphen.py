from src.market_context import detect_market


def test_detect_market_us_hyphen_class_and_preferred_shares() -> None:
    for code in ("BRK-B", "BF-B", "BAC-PL"):
        assert detect_market(code) == "us"
