import time

from fastapi.testclient import TestClient

from ict_signal.config import Settings
from ict_signal.dashboard import create_app


class ReadOnlyGate:
    def __init__(self):
        self.online = True
        self.calls = 0
        self.stamp = int(time.time()) - 10

    async def get_account(self):
        self.calls += 1
        if not self.online:
            raise ConnectionError("private response body")
        return {"user": 123}

    async def get_personal_trades(self, start, end, *, offset, limit):
        self.calls += 1
        if not start <= self.stamp < end or offset:
            return []
        return [{"id": i, "create_time": self.stamp, "size": 1, "price": "25",
                 "contract": "ETH_USDT", "fee": "0.12", "order_id": i} for i in [51, 52]]

    async def get_account_book(self, *args, **kwargs):
        self.calls += 1
        return []


def test_history_routes_stay_local_while_exchange_down_and_can_rebuild(tmp_path):
    settings = Settings(database_path=tmp_path / "offline.db")
    app = create_app(settings, tmp_path)
    gate = ReadOnlyGate()
    with TestClient(app) as api:
        data = app.state.dashboard
        data.trade_client = gate
        base = "/api/trade/history"
        assert api.post(base+"/sync").json()["status"] == "complete"
        gate.online = False
        failure = api.post(base+"/sync").json()
        assert failure["status"] == "failed"
        assert "private" not in str(failure)
        calls = gate.calls
        page = api.get(base+"?page=2&page_size=1").json()
        assert page["total"] == 2 and len(page["items"]) == 1
        assert page["summary"]["sync"]["complete"] is False
        assert api.get(base+"/detail/51").json()["exchange_data"]["id"] == 51
        assert api.get(base+"/status").json()["sync"]["status"] == "failed"
        assert api.get(base+"?channel_only=true").json()["total"] == 0
        assert "ETH_USDT" in api.get(base+"/export").text
        assert api.post(base+"/clear", json={"confirm": False}).status_code == 409
        assert api.post(base+"/clear", json={"confirm": True}).status_code == 200
        assert api.get(base).json()["total"] == 0
        assert gate.calls == calls
        gate.online = True
        assert api.post(base+"/sync").json()["executions"] == 2
        assert api.get(base).json()["total"] == 2
