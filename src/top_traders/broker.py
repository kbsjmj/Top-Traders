"""키움 REST API 연결. 모의투자 서버와 내장 데모만 지원하며 실전 서버로는 연결하지 않는다."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from kiwoom_client import AsyncKiwoomAPI, KiwoomAPIError, KiwoomAuthError

TRADE = "0B"
ORDER_EVENT = "00"
REPLY_TIMEOUT = 15.0
DEMO_CAPTURE_INTERVAL = 3.0


class OrderRejected(Exception):
    """서버가 주문을 받지 않았다고 명확히 답했다."""


class OrderUnknown(Exception):
    """응답을 받지 못해 주문이 접수됐는지 알 수 없다."""


@dataclass
class Quote:
    code: str
    name: str
    price: int


@dataclass
class Listener:
    """브로커가 알려 주는 사건."""

    on_capture: Callable[[str], None]
    on_release: Callable[[str], None]
    on_price: Callable[[str, int], None]
    on_order_event: Callable[[], None]
    on_connection: Callable[[bool], None]


def number(value: Any) -> int:
    """'-0071500', '+3' 같은 값을 정수로. 가격의 부호는 등락 방향이라 호출한 쪽에서 뗀다."""
    text = str(value or "0").strip().replace(",", "")
    return int(float(text)) if text else 0


def stock_code(value: Any) -> str:
    """'A005930', '005930_AL'을 '005930'으로."""
    text = str(value or "").strip().split("_")[0]
    return text[1:] if len(text) == 7 and text[0].isalpha() else text


class Broker:
    def __init__(self, api: AsyncKiwoomAPI, listener: Listener) -> None:
        self._api = api
        self._listener = listener
        self._ws: Any = None
        self._listen_task: asyncio.Task[None] | None = None
        self._demo_task: asyncio.Task[None] | None = None
        self._ask_lock = asyncio.Lock()
        self._replies: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._condition = ""
        self._needs_condition = False
        self._codes: set[str] = set()
        self._opened = False
        self.connected = False

    @classmethod
    def mock(cls, app_key: str, app_secret: str, listener: Listener) -> Broker:
        return cls(AsyncKiwoomAPI(app_key, app_secret, is_mock=True), listener)

    @classmethod
    def demo(cls, listener: Listener) -> Broker:
        return cls(AsyncKiwoomAPI.demo(), listener)

    @property
    def is_demo(self) -> bool:
        return self._api.is_demo

    # --- 연결 ---

    async def open(self) -> None:
        ws = await self._api.create_websocket()
        provider = ws.token_provider
        self._opened = False
        if provider is not None:
            # 라이브러리는 재연결할 때마다 토큰을 다시 얻는다. 시세 구독은 라이브러리가
            # 복원하지만 조건검색 등록은 사라지므로 이 시점에 다시 등록하도록 표시한다.
            async def token() -> str:
                if self._opened:
                    self._set_connected(False)
                    self._needs_condition = bool(self._condition)
                return await provider()

            ws.token_provider = token
        for trnm in ("CNSRLST", "CNSRREQ"):
            ws.on_trnm(trnm, lambda frame, trnm=trnm: self._resolve(trnm, frame))
        ws.on_message(self._on_frame)
        ws.on(TRADE, self._on_trade)
        ws.on(ORDER_EVENT, lambda _item: self._listener.on_order_event())
        await ws.connect()
        self._ws, self._opened = ws, True
        self._listen_task = asyncio.create_task(ws.listen())
        await ws.subscribe(ORDER_EVENT, "", grp_no="2")
        self._set_connected(True)

    async def maintain(self) -> None:
        """주기적으로 부른다: 끊긴 소켓을 다시 열고 구독과 조건검색을 되살린다."""
        if self._listen_task is not None and self._listen_task.done():
            self._set_connected(False)
            with contextlib.suppress(Exception):
                await self._ws.disconnect()
            await self.open()
            if self._codes:
                await self._ws.subscribe(TRADE, sorted(self._codes))
            self._needs_condition = bool(self._condition)
        if self._needs_condition:
            await self.conditions()
            await self._request_condition(self._condition)
            self._set_connected(True)
        elif not self.connected:
            # 조건검색을 쓰지 않을 때는 목록 응답이 오면 다시 연결된 것이다.
            await self.conditions()
            self._set_connected(True)

    async def close(self) -> None:
        for task in (self._demo_task, self._listen_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.disconnect()
        await self._api.close()

    def _set_connected(self, connected: bool) -> None:
        if connected != self.connected:
            self.connected = connected
            self._listener.on_connection(connected)

    # --- 조건검색 ---

    async def conditions(self) -> list[tuple[str, str]]:
        reply = await self._ask(self._api.condition_search.condition_list())
        rows = reply.get("data") or []
        return [
            (str(r["seq"]), str(r["name"])) if isinstance(r, dict) else (str(r[0]), str(r[1]))
            for r in rows
        ]

    async def watch_condition(self, seq: str) -> int:
        """조건식을 실시간으로 감시한다. 이미 조건을 만족한 종목 수를 돌려준다."""
        await self.unwatch_condition()
        codes = await self._request_condition(seq)
        self._condition = seq
        if self.is_demo:
            self._demo_task = asyncio.create_task(self._demo_captures(codes))
        return len(codes)

    async def unwatch_condition(self) -> None:
        if self._demo_task is not None:
            self._demo_task.cancel()
            self._demo_task = None
        if self._condition:
            seq, self._condition, self._needs_condition = self._condition, "", False
            await self._ws.send(self._api.condition_search.condition_search_cancel(seq))

    async def _request_condition(self, seq: str) -> list[str]:
        reply = await self._ask(self._api.condition_search.condition_search_realtime(seq))
        self._needs_condition = False
        return [stock_code(r.get("jmcode") or r.get("9001")) for r in reply.get("data") or []]

    async def _demo_captures(self, codes: list[str]) -> None:
        # 데모 서버는 실시간 편입을 보내지 않아 검색 결과를 하나씩 포착된 것처럼 흘려보낸다.
        for code in codes:
            await asyncio.sleep(DEMO_CAPTURE_INTERVAL)
            self._listener.on_capture(code)

    async def _ask(self, payload: dict[str, Any]) -> dict[str, Any]:
        trnm = payload["trnm"]
        async with self._ask_lock:
            future = asyncio.get_running_loop().create_future()
            self._replies[trnm] = future
            await self._ws.send(payload)
            try:
                reply = await asyncio.wait_for(future, REPLY_TIMEOUT)
            except TimeoutError:
                raise ConnectionError("조건검색 응답이 없습니다.") from None
        if number(reply.get("return_code")) != 0:
            raise ConnectionError(f"조건검색 오류: {reply.get('return_msg')}")
        return reply

    def _resolve(self, trnm: str, frame: dict[str, Any]) -> None:
        future = self._replies.pop(trnm, None)
        if future is not None and not future.done():
            future.set_result(frame)

    # --- 실시간 ---

    async def watch_prices(self, codes: set[str]) -> None:
        added, removed = codes - self._codes, self._codes - codes
        if added:
            await self._ws.subscribe(TRADE, sorted(added))
            self._codes |= added
        if removed:
            await self._ws.unsubscribe(TRADE, sorted(removed))
            self._codes -= removed

    def _on_frame(self, frame: dict[str, Any]) -> None:
        if frame.get("trnm") != "REAL":
            return
        for item in frame.get("data") or []:
            values = item.get("values") if isinstance(item, dict) else None
            if not isinstance(values, dict) or "843" not in values:
                continue
            if str(values.get("841", "")).strip() != self._condition:
                continue
            code = stock_code(values.get("9001"))
            if values["843"] == "I":
                self._listener.on_capture(code)
            elif values["843"] == "D":
                self._listener.on_release(code)

    def _on_trade(self, item: dict[str, Any]) -> None:
        price = abs(number(item["values"].get("10")))
        self._listener.on_price(stock_code(item.get("item")), price)

    # --- 조회 ---

    async def quote(self, code: str) -> Quote:
        info = await self._api.stock_info.basic_stock_info(stk_cd=code)
        return Quote(code, str(info.get("stk_nm") or code), abs(number(info.get("cur_prc"))))

    async def holdings(self) -> dict[str, int]:
        rows = await self._pages(
            self._api.account.evaluation_balance_detail,
            "acnt_evlt_remn_indv_tot",
            qry_tp="1",
            dmst_stex_tp="KRX",
        )
        held: dict[str, int] = {}
        for row in rows:
            code = stock_code(row["stk_cd"])
            held[code] = held.get(code, 0) + number(row["rmnd_qty"])
        return held

    async def order_status(self) -> tuple[dict[str, tuple[int, float]], set[str]]:
        """오늘의 누적 체결과 미체결 주문번호."""
        # 미체결을 먼저 읽는다. 두 조회 사이에 체결되어도 체결 쪽에서 반드시 보인다.
        open_rows = await self._pages(
            self._api.account.unfilled_orders,
            "oso",
            all_stk_tp="0",
            trde_tp="0",
            stk_cd="",
            stex_tp="1",
        )
        fill_rows = await self._pages(
            self._api.account.filled_orders,
            "cntr",
            stk_cd="",
            qry_tp="0",
            sell_tp="0",
            ord_no="",
            stex_tp="1",
        )
        fills: dict[str, tuple[int, float]] = {}
        for row in fill_rows:
            qty, price = number(row["cntr_qty"]), abs(number(row["cntr_pric"]))
            old_qty, old_amount = fills.get(row["ord_no"], (0, 0.0))
            fills[row["ord_no"]] = (old_qty + qty, old_amount + qty * price)
        return fills, {row["ord_no"] for row in open_rows if number(row["oso_qty"]) > 0}

    async def _pages(
        self, method: Callable[..., Awaitable[dict[str, Any]]], key: str, **params: str
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        page: dict[str, str] = {}
        while True:
            reply = await method(**page, **params)
            rows += reply.get(key) or []
            if reply.get("cont-yn") != "Y":
                return rows
            page = {"cont_yn": "Y", "next_key": reply["next-key"]}

    # --- 주문 ---

    async def order(self, side: str, code: str, qty: int, price: int) -> str:
        method = self._api.order.buy_order if side == "buy" else self._api.order.sell_order
        reply = await self._send_order(
            method,
            dmst_stex_tp="KRX",
            stk_cd=code,
            ord_qty=str(qty),
            ord_uv=str(price) if price else "",
            trde_tp="0" if price else "3",
        )
        order_no = str(reply.get("ord_no") or "")
        if not order_no:
            raise OrderUnknown("응답에 주문번호가 없습니다")
        return order_no

    async def cancel(self, code: str, order_no: str) -> None:
        await self._send_order(
            self._api.order.cancel_order,
            dmst_stex_tp="KRX",
            orig_ord_no=order_no,
            stk_cd=code,
            cncl_qty="0",
        )

    @staticmethod
    async def _send_order(method: Callable[..., Awaitable[dict[str, Any]]], **body: str) -> Any:
        try:
            return await method(**body)
        except KiwoomAuthError as exc:
            raise OrderRejected(str(exc)) from exc
        except KiwoomAPIError as exc:
            if exc.code in (None, -1):
                raise OrderUnknown(str(exc)) from exc
            raise OrderRejected(str(exc)) from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:
                raise OrderRejected(f"HTTP {exc.response.status_code}") from exc
            raise OrderUnknown(f"HTTP {exc.response.status_code}") from exc
        except httpx.ConnectError as exc:
            raise OrderRejected("서버에 연결하지 못했습니다") from exc
        except Exception as exc:
            raise OrderUnknown(type(exc).__name__) from exc
