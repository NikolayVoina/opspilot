from eval import compare


def test_questions_are_dev_ones_with_a_runbook_and_spread_out():
    items = compare.questions(20)
    assert len(items) == 20
    assert all(i["source"] and i["split"] == "dev" for i in items)
    assert len({i["source"] for i in items}) >= 8


def test_an_api_model_is_priced_per_token():
    result = {"seconds": [1.0] * 20, "spent": 0.02}
    assert round(compare.per_thousand("fast", result), 6) == 1.0


def test_our_own_model_is_priced_per_hour_of_its_server(monkeypatch):
    monkeypatch.setenv("SELFHOSTED_USD_PER_HOUR", "1.0")
    result = {"seconds": [36.0] * 20, "spent": 0.0}  # 100 answers an hour
    assert compare.per_thousand("selfhosted", result) == 10.0
