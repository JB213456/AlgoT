from backfill_engine.groups.seed_universe import (
    BENCHMARK_ETFS,
    CROSS_ASSET_ETFS,
    CRYPTO,
    EQUITIES,
    INDICATORS,
    LSE_SPOT_SEED,
    LSE_YIELD_SEED,
    SECTOR_ETFS,
    STANDARD_ASSET_CLASS,
)


def test_no_symbol_appears_in_more_than_one_asset_class_bucket():
    # STANDARD_ASSET_CLASS is built by merging dicts built from these lists in
    # order -- a symbol listed in two buckets would silently take whichever
    # bucket merged last, not raise, so this has to be checked explicitly.
    buckets = [EQUITIES, BENCHMARK_ETFS, SECTOR_ETFS, CROSS_ASSET_ETFS, CRYPTO, INDICATORS]
    seen: dict[str, str] = {}
    duplicates = []
    for bucket in buckets:
        for symbol in bucket:
            if symbol in seen:
                duplicates.append(symbol)
            seen[symbol] = "seen"
    assert duplicates == []


def test_standard_asset_class_covers_every_listed_symbol():
    all_symbols = set(EQUITIES) | set(BENCHMARK_ETFS) | set(SECTOR_ETFS) | set(CROSS_ASSET_ETFS) \
        | set(CRYPTO) | set(INDICATORS)
    assert set(STANDARD_ASSET_CLASS) == all_symbols


def test_standard_asset_class_values_are_one_of_the_known_classes():
    assert set(STANDARD_ASSET_CLASS.values()) <= {"equity", "etf", "crypto"}


def test_lse_spot_seed_has_no_overlap_with_standard_asset_class():
    # lse_spot exists specifically for symbols the standard path can't serve
    # -- if one leaked into both, it would get backfilled (and quota-spent)
    # twice under two different groups.
    assert set(LSE_SPOT_SEED) & set(STANDARD_ASSET_CLASS) == set()


def test_lse_yield_seed_has_no_overlap_with_other_groups():
    assert set(LSE_YIELD_SEED) & set(STANDARD_ASSET_CLASS) == set()
    assert set(LSE_YIELD_SEED) & set(LSE_SPOT_SEED) == set()
