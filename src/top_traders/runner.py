"""엔진과 브로커를 잇는 비동기 루프."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any

from .broker import Broker, Listener, OrderRejected, OrderUnknown
from .engine import KST, Action, Cancel, Engine
from .settings import Settings
from .store import StateFile

# 보유 종목의 실시간 시세가 이 시간 동안 없으면 REST로 현재가를 확인한다.
STALE_SECONDS = 10.0
RETRY_SECONDS = 3.0


class Runner:
    """모든 메서드는 같은 이벤트 루프에서 불러야 한다."""

    def __init__(
        self,
        make_broker: Callable[[Listener], Broker],
        settings: Settings,
        store: StateFile | None,
        on_change: Callable[[], None],
        on_log: Callable[[str], None],
    ) -> None:
        self._store = store
        self._on_change, self._on_log = on_change, on_log
        self.broker = make_broker(
            Listener(
                on_capture=lambda code: self._spawn(self._capture(code)),
                on_release=self._release,
                on_price=self._price,
                on_order_event=lambda: self._sync_now.set(),
                on_connection=self._connection,
            )
        )
        state = store.load() if store else None
        self.engine = Engine(settings, state, ignore_hours=self.broker.is_demo)
        self.conditions: list[tuple[str, str]] = []
        self._sync_now = asyncio.Event()
        self._last_price: dict[str, float] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._loops: list[asyncio.Task[None]] = []

    # --- 시작과 종료 ---

    async def open(self) -> None:
        await self.broker.open()
        self.conditions = await self.broker.conditions()
        self.engine.timer(self._now())  # 날짜가 바뀌었으면 어제 주문을 비운다
        if self.engine.active_orders:
            self.engine.reconcile(*await self.broker.order_status())
        self.engine.match_holdings(await self.broker.holdings())
        self._loops = [
            asyncio.create_task(self._forever(self._timer, 1.0)),
            asyncio.create_task(self._forever(self._sync, 0.0)),
            asyncio.create_task(self._forever(self._maintain, 1.0)),
        ]
        self._changed()

    async def close(self) -> None:
        for task in self._loops:
            task.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)
        if self._tasks:
            # 보내는 중인 주문은 결과를 받아 둔다.
            _done, pending = await asyncio.wait(self._tasks, timeout=5)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        await self.broker.close()
        self._changed()

    # --- 사용자 조작 ---

    async def start(self, condition: str) -> None:
        self.engine.start(self._now())
        try:
            count = await self.broker.watch_condition(condition)
        except Exception:
            self.engine.stop()
            raise
        self._on_log(f"감시 시작. 이미 조건을 만족한 {count}종목은 빼고 새 편입부터 봅니다.")
        self._changed()

    async def stop(self) -> None:
        """새 매수를 멈춘다. 보유 종목의 자동매도는 계속한다."""
        self.engine.stop()
        self._changed()
        await self.broker.unwatch_condition()

    async def buy(self, code: str) -> None:
        self._dispatch(self.engine.buy_now(code, self._now()))

    async def sell(self, code: str) -> None:
        self._dispatch(self.engine.sell_now(code, self._now()))

    async def sell_all(self) -> None:
        self._dispatch(self.engine.sell_all(self._now()))
        await self.broker.unwatch_condition()

    async def clear_checks(self) -> None:
        self.engine.clear_checks(await self.broker.holdings())
        self._changed()

    async def update_settings(self, settings: Settings) -> None:
        self.engine.update_settings(settings)
        self._changed()

    # --- 브로커 사건 ---

    async def _capture(self, code: str) -> None:
        quote = await self.broker.quote(code)
        self._dispatch(self.engine.captured(code, quote.name, quote.price, self._now()))

    def _release(self, code: str) -> None:
        self.engine.released(code)
        self._changed()

    def _price(self, code: str, price: int) -> None:
        self._last_price[code] = asyncio.get_running_loop().time()
        actions = self.engine.tick(code, price, self._now())
        if actions:
            self._dispatch(actions)

    def _connection(self, connected: bool) -> None:
        self._on_log("키움 서버에 연결됐습니다." if connected else "연결이 끊겨 다시 연결합니다.")
        self._on_change()

    # --- 반복 작업 ---

    async def _timer(self) -> None:
        self._dispatch(self.engine.timer(self._now()))

    async def _sync(self) -> None:
        """진행 중인 주문이 있을 때 체결을 조회한다. 호출 한도(초당 1회)는 라이브러리가 지킨다."""
        try:
            await asyncio.wait_for(self._sync_now.wait(), 1.0)
        except TimeoutError:
            pass
        self._sync_now.clear()
        if any(o.order_no for o in self.engine.active_orders):
            self.engine.reconcile(*await self.broker.order_status())
            self._changed()

    async def _maintain(self) -> None:
        await self.broker.maintain()
        await self.broker.watch_prices(self.engine.watched_codes)
        now = asyncio.get_running_loop().time()
        for code in list(self.engine.state.positions):
            if now - self._last_price.get(code, 0.0) > STALE_SECONDS:
                self._price(code, (await self.broker.quote(code)).price)

    async def _forever(self, step: Callable[[], Coroutine[Any, Any, None]], delay: float) -> None:
        last_error = ""
        while True:
            try:
                await step()
                last_error = ""
            except Exception as exc:
                text = f"{type(exc).__name__}: {exc}"
                if text != last_error:
                    self._on_log(f"오류, 다시 시도합니다: {text}")
                last_error = text
                await asyncio.sleep(RETRY_SECONDS)
            await asyncio.sleep(delay)

    # --- 주문 전송 ---

    def _dispatch(self, actions: list[Action]) -> None:
        # 전송 전에 저장해야 그 사이 앱이 꺼져도 중복 주문을 내지 않는다.
        self._changed()
        for action in actions:
            self._spawn(self._send(action))

    async def _send(self, action: Action) -> None:
        order = action.order
        if isinstance(action, Cancel):
            try:
                await self.broker.cancel(order.code, order.order_no)
            except (OrderRejected, OrderUnknown) as exc:
                self.engine.cancel_failed(order.key, self._now(), str(exc))
        else:
            try:
                number = await self.broker.order(order.side, order.code, order.qty, order.price)
            except OrderRejected as exc:
                self.engine.rejected(order.key, str(exc), self._now())
            except OrderUnknown as exc:
                self.engine.unknown(order.key, str(exc))
            else:
                self.engine.accepted(order.key, number)
        self._sync_now.set()
        self._changed()

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()):
            self._on_log(f"오류: {type(exc).__name__}: {exc}")

    def _changed(self) -> None:
        if self._store:
            self._store.save(self.engine.state)
        for message in self.engine.messages:
            self._on_log(message)
        self.engine.messages.clear()
        self._on_change()

    @staticmethod
    def _now() -> datetime:
        return datetime.now(KST)
