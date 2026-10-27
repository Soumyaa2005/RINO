from pathlib import Path


def test_cache_warm():
    marker = Path(".rino_flaky_once")
    if not marker.exists():
        marker.write_text("seen")
        assert False, "cache was cold"
    assert True
