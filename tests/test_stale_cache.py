"""The cache behind the site's analysis queries (eugene_bus_reliability/stale_cache.py)."""

from __future__ import annotations

from eugene_bus_reliability.stale_cache import StaleCache


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(**kwargs) -> tuple[StaleCache, Clock]:
    clock = Clock()
    return StaleCache(clock=clock, **kwargs), clock


def test_miss_then_hit():
    cache, _ = make()
    assert cache.get("q", "build 1") is None
    cache.put("q", "build 1", [1, 2], extra=("sql", ()))
    assert cache.get("q", "build 1") == ([1, 2], True)


def test_an_earlier_builds_value_is_served_and_listed_for_refresh():
    cache, clock = make(max_stale_s=600)
    cache.put("q", "build 1", "old", extra="how")
    clock.now += 300
    assert cache.get("q", "build 2") == ("old", False)
    assert cache.outdated("build 2") == [("q", "how")]
    cache.put("q", "build 2", "new")
    assert cache.get("q", "build 2") == ("new", True)
    assert cache.outdated("build 2") == []


def test_a_value_too_far_behind_is_not_served():
    cache, clock = make(max_stale_s=600)
    cache.put("q", "build 1", "old")
    clock.now += 601
    assert cache.get("q", "build 2") is None
    # but while no newer build has landed it is still the latest there is
    assert cache.get("q", "build 1") == ("old", True)


def test_refresh_order_is_most_recently_used_first_and_capped():
    cache, clock = make()
    for name in ("a", "b", "c"):
        cache.put(name, "build 1", name, extra=name)
        clock.now += 1
    cache.get("a", "build 2")  # a visitor asks for a again
    assert [k for k, _ in cache.outdated("build 2")] == ["a", "c", "b"]
    assert [k for k, _ in cache.outdated("build 2", limit=2)] == ["a", "c"]


def test_a_refresh_does_not_count_as_a_use():
    cache, clock = make(max_unused_s=100)
    cache.put("q", "build 1", "v")
    clock.now += 60
    cache.put("q", "build 2", "v2")  # the refresher
    clock.now += 60
    assert cache.outdated("build 3") == []  # unused for 120 s: dropped, not refreshed for ever
    assert len(cache) == 0


def test_a_failed_refresh_is_not_retried_until_the_next_build():
    cache, _ = make()
    cache.put("q", "build 1", "v", extra="how")
    cache.failed("q", "build 2")
    assert cache.outdated("build 2") == []
    assert cache.get("q", "build 2") == ("v", False)  # the old value is still served
    assert cache.outdated("build 3") == [("q", "how")]


def test_remembered_keys_are_computed_before_anyone_asks():
    cache, clock = make()
    cache.remember("q", "how", used_at=clock.now - 50)
    assert cache.get("q", "build 1") is None
    assert cache.outdated("build 1") == [("q", "how")]
    assert cache.used() == [("q", "how", clock.now - 50)]


def test_the_least_recently_used_goes_when_full():
    cache, clock = make(max_entries=2)
    for name in ("a", "b", "c"):
        cache.put(name, "build 1", name)
        clock.now += 1
    assert cache.get("a", "build 1") is None
    assert cache.get("c", "build 1") == ("c", True)


def test_one_lock_per_key():
    cache, _ = make()
    assert cache.computing("q") is cache.computing("q")
    assert cache.computing("q") is not cache.computing("other")


def test_total_size_is_bounded_least_recently_used_first():
    cache, clock = make(max_entries=100, max_size=10, size_of=len)
    cache.put("a", 1, "aaaa")
    clock.now += 1
    cache.put("b", 1, "bbbb")
    clock.now += 1
    assert cache.get("a", 1) is not None  # a is now the more recently used
    clock.now += 1
    cache.put("c", 1, "cccc")  # 12 in all: over 10, so the least recently used goes
    assert cache.get("b", 1) is None
    assert cache.get("a", 1) is not None and cache.get("c", 1) is not None
    assert cache.size() == 8
    cache.put("a", 2, "a")  # replacing a value counts its new size
    assert cache.size() == 5


def test_outdated_can_list_only_what_was_asked_for_since():
    cache, clock = make()
    cache.put("old", 1, "x", extra="old")
    clock.now += 100
    landed = clock.now  # version 2 arrives; nobody has asked for "old" since
    cache.put("asked", 1, "y", extra="asked")
    clock.now += 1
    assert cache.get("asked", 2) == ("y", False)
    assert cache.outdated(2, used_since=landed) == [("asked", "asked")]
    assert [k for k, _ in cache.outdated(2)] == ["asked", "old"]
