from ict_signal.storage import SignalStore
from ict_signal.trade_records import extract_signal_preview, record_channel_signal


def test_screenshot_signal_templates_extract_prices_and_directions():
    samples = {
        "BTC": ("⭐️1218-01\n# BTC 空 📉\n📍入场位:45500-46000\n❌止损位:47500\n"
                "🎯目标位:45000、44000、43000\n⚙️杠杆+仓位:100X+2%", "BTC_USDT", "short", 45750),
        "ETH": ("⭐️1218-02\n# ETH 空 📉\n📍入场位:1450-1460\n❌止损位:1500\n"
                "🎯目标位:1400、1350、1310\n⚙️杠杆+仓位:100X+2%", "ETH_USDT", "short", 1455),
        "ZEC": ("⭐️1218-03\n# zec 空 📉\n📍入场位:660-670\n❌止损位:660\n"
                "🎯目标位:640、620、600\n⚙️杠杆+仓位:50X+2%", "ZEC_USDT", "short", 665),
        "QQQ": ("⭐️1218-04\n# QQQ 多\n📍入场位:665-660\n❌止损位:650\n"
                "🎯目标位:685、695、720\n⚙️杠杆+仓位:20X+5%", "QQQ_USDT", "long", 662.5),
        "HYPE": ("⭐️1219-01\n# HYPE 多\n📍入场位:66.6-66\n❌止损位:64\n"
                 "🎯目标位:70、75、80、88\n⚙️杠杆+仓位:50X+3%", "HYPE_USDT", "long", 66.3),
    }
    for _, (text, contract, direction, price) in samples.items():
        preview = extract_signal_preview(text)
        assert preview is not None
        assert (preview["contract"], preview["direction"], preview["price"]) == (contract, direction, price)
        expected_issues = ["空单止损必须高于整个入场区间"] if contract == "ZEC_USDT" else []
        assert preview["preview_issues"] == expected_issues


def test_fields_before_signal_code_do_not_override_signal_card():
    text = (
        "Photo, #ZEC 止损移到690。\nZEC继续空\n"
        "⭐️1218-03\n# zec 空 📉\n📍入场位:660-670\n❌止损位:660\n"
        "🎯目标位:640、620、600\n⚙️杠杆+仓位:50X+2%"
    )
    preview = extract_signal_preview(text)
    assert preview is not None
    assert preview["sl"] == 660
    assert preview["preview_issues"] == ["空单止损必须高于整个入场区间"]


def test_zec_1221_symmetric_entry_range_is_valid():
    text = (
        "⭐️1221-01\n# ZEC 空 📉\n入场位:650±5\n止损位:670\n"
        "目标位:620、600、590\n杠杆+仓位：50X+2%"
    )
    preview = extract_signal_preview(text)
    assert preview is not None
    assert (preview["entry_min"], preview["entry_max"], preview["price"]) == (645, 655, 650)
    assert preview["preview_issues"] == []


def test_followup_without_explicit_signal_fields_is_not_an_opening_preview():
    assert extract_signal_preview("跟进 1218-01（BTC 空）TP1 已到，可以减仓并推保护") is None


def test_invalid_price_geometry_is_saved_for_manual_review(tmp_path):
    store = SignalStore(tmp_path / "review.sqlite3")
    message = {
        "chat_id": -10010,
        "message_id": 19,
        "sent_ts": 1_800_000_000_000,
        "text": "⭐️1218-03\n# ZEC 空\n入场位:660-670\n止损位:660\n目标位:640、620、600\n50X+2%",
    }
    assert record_channel_signal(store, "demo", message)
    record = store.channel_trade_records("demo")[0]
    assert record["recognition_status"] == "review"
    assert record["execution_status"] == "not_submitted"
    assert record["preview_issues"] == ["空单止损必须高于整个入场区间"]
    assert "空单止损必须高于整个入场区间" in record["reason"]
    store.close()


def test_historical_preview_is_labelled_and_does_not_overwrite_existing_record(tmp_path):
    store = SignalStore(tmp_path / "records.sqlite3")
    message = {
        "chat_id": -10010,
        "message_id": 18,
        "sent_ts": 1_800_000_000_000,
        "text": "⭐️1218-02\n# ETH 空\n入场位:1450-1460\n止损位:1500\n目标位:1400、1350\n100X+2%",
    }
    store.save_channel_trade_record("demo", message, {"contract": "ETH_USDT"},
                                    recognition_status="pending_model", execution_status="not_submitted")
    assert record_channel_signal(store, "demo", message, historical=True)
    record = store.channel_trade_records("demo")[0]
    assert record["recognition_status"] == "historical_preview"
    assert record["execution_status"] == "not_submitted"
    assert "未调用 Agent" in record["reason"]

    store.save_channel_trade_record("demo", message, {"contract": "ETH_USDT", "action": "open"},
                                    recognition_status="identified", execution_status="review")
    assert record_channel_signal(store, "demo", message, historical=True)
    record = store.channel_trade_records("demo")[0]
    assert record["recognition_status"] == "identified"
    assert record["execution_status"] == "review"
    store.close()
