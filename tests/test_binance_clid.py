from web import binance_broker as B


def test_new_entry_client_ids_use_bntE_prefix_and_fit_exchange_limit():
    entry = B.BinanceExecutionBridge._clord_id("live_0001:entry:abc:SOLUSDT", "bntE")
    normal = B.BinanceExecutionBridge._clord_id("live_0001:close:SOLUSDT")
    assert entry.startswith("bntE")
    assert normal.startswith("bnt") and not normal.startswith("bntE")
    assert len(entry) <= 36 and len(normal) <= 36


def test_entry_clid_recognizes_legacy_hash_but_not_protection_orders():
    assert B._is_entry_clid("bntEtest123")
    assert B._is_entry_clid("bnta0f307b75fea016409a77770b48b")
    assert not B._is_entry_clid("bntsabc")
    assert not B._is_entry_clid("bnt1abc")
    assert not B._is_entry_clid("bnt2abc")
    assert not B._is_entry_clid("")
