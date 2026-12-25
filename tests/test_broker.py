import asyncio
import json

import httpx
import pytest
import websockets
from kiwoom_client import AsyncKiwoomAPI, KiwoomAPIError
from kiwoom_client.config import SERVERS

from top_traders import broker as broker_module
from top_traders.broker import Broker, Listener, OrderRejected, OrderUnknown, number, stock_code
from top_traders.runner import Runner
from top_traders.settings import Settings


def listener(events):
    return Listener(
        on_capture=lambda code: events.append(("in", code)),
        on_release=lambda code: events.append(("out", code)),
        on_price=lambda code, price: events.append(("price", code, price)),
        on_order_event=lambda: events.append(("order",)),
        on_connection=lambda up: events.append(("connected", up)),
    )


async def wait_for(check, timeout=10.0):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.02)


def test_parsing():
    assert number("-0071500") == -71500
    assert number("") == number(None) == 0
    assert stock_code("A005930") == stock_code("005930_AL") == stock_code("005930") == "005930"
    assert stock_code("0001A0") == "0001A0"


def test_only_mock_server_is_used():
    broker = Broker.mock("key", "secret", listener([]))
    assert SERVERS.mock_host in broker._api._base_client.base_url


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (KiwoomAPIError(20, "증거금 부족"), OrderRejected),
        (KiwoomAPIError(-1, "JSON 객체가 아닌 응답"), OrderUnknown),
        (httpx.ConnectError("x"), OrderRejected),
        (httpx.ReadTimeout("x"), OrderUnknown),
        (httpx.RemoteProtocolError("x"), OrderUnknown),
        (ValueError("not json"), OrderUnknown),
    ],
)
def test_order_errors_separate_refusal_from_doubt(error, expected):
    async def fail(**_body):
        raise error

    async def run():
        broker = Broker.demo(listener([]))
        broker._api.order.buy_order = fail
        with pytest.raises(expected):
            await broker.order("buy", "005930", 1, 0)
        await broker.close()

    asyncio.run(run())


class FakeServer:
    """키움 WebSocket 서버 흉내. 받은 요청을 기록하고 명세대로 답한다."""

    def __init__(self):
        self.received, self.sockets = [], []

    async def handle(self, socket):
        self.sockets.append(socket)
        async for raw in socket:
            message = json.loads(raw)
            self.received.append(message)
            reply = {"trnm": message["trnm"], "return_code": 0, "return_msg": ""}
            if message["trnm"] == "CNSRLST":
                reply["data"] = [["7", "돌파"]]
            elif message["trnm"] == "CNSRREQ":
                reply |= {"seq": message["seq"], "data": [{"jmcode": "A000660"}]}
            await socket.send(json.dumps(reply))

    async def push(self, kind, item, values):
        frame = {"trnm": "REAL", "data": [{"type": kind, "item": item, "values": values}]}
        await self.sockets[-1].send(json.dumps(frame))

    def count(self, trnm):
        return sum(m["trnm"] == trnm for m in self.received)


def test_condition_events_and_reconnect(monkeypatch):
    async def run():
        server, events = FakeServer(), []
        async with websockets.serve(server.handle, "127.0.0.1", 0) as listening:
            port = listening.sockets[0].getsockname()[1]
            api = AsyncKiwoomAPI("key", "secret", is_mock=True)

            async def token(*_args, **_kwargs):
                return "token"

            monkeypatch.setattr(api._auth, "get_valid_token", token)
            create = api.create_websocket

            async def local_socket():
                ws = await create()
                ws.ws_url, ws.reconnect_delay = f"ws://127.0.0.1:{port}", 0.01
                return ws

            api.create_websocket = local_socket
            broker = Broker(api, listener(events))
            await broker.open()
            assert await broker.conditions() == [("7", "돌파")]
            assert await broker.watch_condition("7") == 1
            await broker.watch_prices({"005930"})
            entry = {"841": "7", "9001": "A005930", "843": "I"}
            await server.push("02", "005930", entry)
            await server.push("02", "005930", entry | {"843": "D"})
            await server.push("02", "005930", entry | {"841": "3"})  # 다른 조건식
            await server.push("0B", "005930", {"10": "-71500"})
            await wait_for(lambda: ("price", "005930", 71500) in events)
            assert events == [
                ("connected", True),
                ("in", "005930"),
                ("out", "005930"),
                ("price", "005930", 71500),
            ]

            await server.sockets[-1].close()
            await wait_for(lambda: ("connected", False) in events)
            await wait_for(
                lambda: len(server.sockets) == 2 and server.received[-1]["trnm"] == "REG"
            )
            before = server.count("CNSRREQ")
            await broker.maintain()
            assert broker.connected
            assert server.count("CNSRREQ") == before + 1
            await server.push("02", "000660", entry | {"9001": "A000660"})
            await wait_for(lambda: events[-1] == ("in", "000660"))
            await broker.close()

    asyncio.run(run())


def test_demo_buys_and_sells_end_to_end(monkeypatch):
    monkeypatch.setattr(broker_module, "DEMO_CAPTURE_INTERVAL", 0.05)

    async def run():
        logs = []
        runner = Runner(Broker.demo, Settings(max_positions=2), None, lambda: None, logs.append)
        await runner.open()
        before = await runner.broker.holdings()
        await runner.start(runner.conditions[0][0])
        engine = runner.engine
        await wait_for(lambda: len(engine.state.positions) == 2)
        await wait_for(
            lambda: any(c.status == "보유 종목 수 초과" for c in engine.candidates.values())
        )
        assert not engine.active_orders
        await runner.sell_all()
        await wait_for(lambda: not engine.state.positions)
        # 원래 있던 주식은 그대로다.
        assert await runner.broker.holdings() == before
        assert not engine.buying
        assert not [line for line in logs if "오류" in line]
        await runner.close()

    asyncio.run(run())
