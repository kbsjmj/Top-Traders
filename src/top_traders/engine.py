"""매매 규칙 엔진.

네트워크와 화면을 모르는 순수 로직이다. 사건(포착, 시세, 체결)을 받아 보낼 주문을
돌려준다. 포지션은 이 앱이 낸 주문의 체결분만 담으므로 계좌에 원래 있던 주식은 팔지 않는다.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from kiwoom_client.tick_size import add_ticks, round_to_tick

from .settings import Settings, parse_time

KST = ZoneInfo("Asia/Seoul")
MARKET_OPEN, MARKET_CLOSE = time(9), time(15, 30)
MAX_CANDIDATES = 50
MAX_SELL_REJECTS = 3
SELL_RETRY_DELAY = timedelta(seconds=5)
# 미체결 목록에서 이 횟수만큼 연속으로 빠지면 끝난 주문으로 본다.
MISSING_POLLS = 3

SENDING, OPEN, CANCELLING, DONE, REJECTED, UNKNOWN = (
    "전송 중",
    "접수",
    "취소 중",
    "완료",
    "거부",
    "확인 필요",
)
ACTIVE = (SENDING, OPEN, CANCELLING, UNKNOWN)


@dataclass
class Order:
    key: int
    side: Literal["buy", "sell"]
    code: str
    name: str
    qty: int
    price: int  # 0이면 시장가
    reason: str
    created: str
    status: str = SENDING
    order_no: str = ""
    filled: int = 0
    filled_amount: float = 0.0
    missing: int = 0

    @property
    def active(self) -> bool:
        return self.status in ACTIVE


@dataclass
class Position:
    code: str
    name: str
    qty: int
    avg_price: float
    last_price: int
    peak: int
    # 한 번 정해지면 다 팔 때까지 유지하는 매도 사유.
    exit_reason: str = ""
    rejects: int = 0
    retry_at: str = ""

    @property
    def profit(self) -> float:
        return (self.last_price - self.avg_price) * self.qty

    @property
    def profit_rate(self) -> float:
        return (self.last_price / self.avg_price - 1) * 100


@dataclass
class Candidate:
    code: str
    name: str
    price: int
    time: str
    status: str


@dataclass
class Submit:
    order: Order


@dataclass
class Cancel:
    order: Order


Action = Submit | Cancel


@dataclass
class State:
    date: str = ""
    next_key: int = 1
    buys: int = 0
    realized: float = 0.0
    bought: list[str] = field(default_factory=list)
    positions: dict[str, Position] = field(default_factory=dict)
    orders: dict[int, Order] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> State:
        data = dict(data)
        data["positions"] = {c: Position(**p) for c, p in data["positions"].items()}
        data["orders"] = {int(k): Order(**o) for k, o in data["orders"].items()}
        return cls(**data)


class Engine:
    def __init__(
        self, settings: Settings, state: State | None = None, *, ignore_hours: bool = False
    ) -> None:
        settings.validate()
        self.settings = settings
        self.state = state or State()
        self.ignore_hours = ignore_hours
        self.buying = False
        self.candidates: dict[str, Candidate] = {}
        self.messages: list[str] = []
        for order in self.state.orders.values():
            if order.status == SENDING:
                # 응답을 받기 전에 앱이 꺼졌다. 접수됐는지 알 수 없다.
                order.status = UNKNOWN

    # --- 조회 ---

    @property
    def active_orders(self) -> list[Order]:
        return [o for o in self.state.orders.values() if o.active]

    @property
    def needs_check(self) -> bool:
        return any(o.status == UNKNOWN for o in self.state.orders.values()) or any(
            p.rejects >= MAX_SELL_REJECTS for p in self.state.positions.values()
        )

    @property
    def total_profit(self) -> float:
        return self.state.realized + sum(p.profit for p in self.state.positions.values())

    @property
    def watched_codes(self) -> set[str]:
        """실시간 시세가 필요한 종목."""
        return (
            set(self.state.positions) | set(self.candidates) | {o.code for o in self.active_orders}
        )

    # --- 사용자 조작 ---

    def start(self, now: datetime) -> None:
        self._roll_day(now)
        if self.needs_check:
            raise ValueError("확인이 필요한 주문이 있습니다. 영웅문에서 확인한 뒤 해제하세요.")
        self.buying = True

    def stop(self) -> None:
        self.buying = False

    def update_settings(self, settings: Settings) -> None:
        settings.validate()
        self.settings = settings

    def clear_checks(self, held: dict[str, int]) -> None:
        """사용자가 영웅문에서 확인을 마쳤을 때 잠금을 풀고 실제 보유 수량에 맞춘다."""
        for order in self.state.orders.values():
            if order.status == UNKNOWN:
                order.status = DONE
        for pos in self.state.positions.values():
            pos.rejects, pos.retry_at = 0, ""
        self.match_holdings(held)

    def match_holdings(self, held: dict[str, int]) -> None:
        """계좌에 없는 수량을 포지션에서 뺀다. 늘리지는 않는다."""
        for code, pos in list(self.state.positions.items()):
            actual = held.get(code, 0)
            if actual < pos.qty:
                self._log(f"{pos.name}: 계좌 보유 수량에 맞춰 {pos.qty}주 → {actual}주")
                pos.qty = actual
            if pos.qty <= 0:
                del self.state.positions[code]

    def buy_now(self, code: str, now: datetime) -> list[Action]:
        cand = self.candidates.get(code)
        if cand is None:
            return []
        return self._try_buy(cand, now, manual=True)

    def sell_now(self, code: str, now: datetime, reason: str = "수동 매도") -> list[Action]:
        pos = self.state.positions.get(code)
        if pos is None:
            return []
        pos.exit_reason = reason
        pos.rejects, pos.retry_at = 0, ""
        return self._try_sell(pos, now)

    def sell_all(self, now: datetime, reason: str = "전량 매도") -> list[Action]:
        self.buying = False
        actions: list[Action] = [
            c for o in self.active_orders if o.side == "buy" for c in self._cancel(o)
        ]
        for code in list(self.state.positions):
            actions += self.sell_now(code, now, reason)
        return actions

    # --- 시장 사건 ---

    def captured(self, code: str, name: str, price: int, now: datetime) -> list[Action]:
        """종목이 조건을 새로 만족했다."""
        self._roll_day(now)
        if price <= 0:
            return []
        cand = Candidate(code, name, price, now.strftime("%H:%M:%S"), "포착")
        self.candidates.pop(code, None)
        self.candidates[code] = cand
        while len(self.candidates) > MAX_CANDIDATES:
            del self.candidates[next(iter(self.candidates))]
        self._log(f"포착: {name} {price:,}원")
        if not self.settings.auto_buy:
            return []
        return self._try_buy(cand, now)

    def released(self, code: str) -> None:
        """종목이 조건에서 벗어났다."""
        if code in self.candidates:
            self.candidates[code].status = "이탈"

    def tick(self, code: str, price: int, now: datetime) -> list[Action]:
        if price <= 0:
            return []
        if code in self.candidates:
            self.candidates[code].price = price
        pos = self.state.positions.get(code)
        if pos is None:
            return []
        pos.last_price = price
        pos.peak = max(pos.peak, price)
        if not self._market_open(now):
            return []
        actions = self._check_daily_loss(now)
        if code in self.state.positions and not pos.exit_reason and self.settings.auto_sell:
            reason, sticky = self._exit_signal(pos)
            if reason:
                if sticky:
                    pos.exit_reason = reason
                actions += self._try_sell(pos, now, reason)
        elif pos.exit_reason:
            actions += self._try_sell(pos, now)
        return actions

    def timer(self, now: datetime) -> list[Action]:
        """1초마다 부른다: 미체결 취소, 장 마감 매도, 매도 재시도."""
        self._roll_day(now)
        actions: list[Action] = []
        limit = timedelta(seconds=self.settings.cancel_after)
        for order in self.active_orders:
            if order.status == OPEN and now - datetime.fromisoformat(order.created) >= limit:
                actions += self._cancel(order)
        if not self._market_open(now):
            return actions
        closing = (
            self.settings.sell_at_close
            and self.settings.auto_sell
            and not self.ignore_hours
            and now.time() >= parse_time(self.settings.close_time)
        )
        if closing:
            for order in self.active_orders:
                if order.side == "buy" and order.status == OPEN:
                    actions += self._cancel(order)
        for pos in self.state.positions.values():
            if closing and not pos.exit_reason:
                pos.exit_reason = "장 마감 매도"
            if pos.exit_reason:
                actions += self._try_sell(pos, now)
        return actions

    # --- 주문 결과 ---

    def accepted(self, key: int, order_no: str) -> None:
        order = self.state.orders[key]
        order.order_no, order.status = order_no, OPEN

    def rejected(self, key: int, message: str, now: datetime) -> None:
        order = self.state.orders[key]
        order.status = REJECTED
        self._log(f"주문 거부: {order.name} {message}")
        if order.side == "buy":
            if order.code in self.candidates:
                self.candidates[order.code].status = "매수 거부"
            return
        pos = self.state.positions.get(order.code)
        if pos is not None:
            pos.rejects += 1
            pos.retry_at = (now + SELL_RETRY_DELAY).isoformat()
            if pos.rejects >= MAX_SELL_REJECTS:
                self.buying = False
                self._log(f"매도가 {pos.rejects}번 거부됐습니다. 영웅문에서 확인하세요: {pos.name}")

    def unknown(self, key: int, message: str) -> None:
        """접수 여부를 알 수 없다. 중복 주문을 막기 위해 다시 보내지 않는다."""
        order = self.state.orders[key]
        order.status = UNKNOWN
        self.buying = False
        self._log(f"주문 결과를 알 수 없습니다. 영웅문에서 확인하세요: {order.name} ({message})")

    def cancel_failed(self, key: int, now: datetime, message: str) -> None:
        order = self.state.orders[key]
        if order.status == CANCELLING:
            # 그 사이 체결됐을 수 있다. 다음 체결 조회로 판정하고, 남아 있으면 다시 취소한다.
            order.status = OPEN
            order.created = now.isoformat()
            self._log(f"취소 실패: {order.name} {message}")

    def reconcile(self, fills: dict[str, tuple[int, float]], open_orders: set[str]) -> None:
        """누적 체결(주문번호 → 수량, 금액)과 미체결 목록을 반영한다. 여러 번 불러도 같다."""
        for order in self.state.orders.values():
            if not order.order_no:
                continue
            qty, amount = fills.get(order.order_no, (0, 0.0))
            if qty > order.filled:
                self._apply_fill(order, min(qty, order.qty), amount)
            if not order.active:
                continue
            if order.filled >= order.qty:
                order.status = DONE
            elif order.order_no in open_orders:
                order.missing = 0
            else:
                order.missing += 1
                if order.missing >= MISSING_POLLS:
                    order.status = DONE
                    self._log(f"미체결 종료: {order.name} {order.filled}/{order.qty}주 체결")

    # --- 내부 ---

    def _apply_fill(self, order: Order, qty: int, amount: float) -> None:
        delta_qty, delta_amount = qty - order.filled, amount - order.filled_amount
        if delta_qty <= 0:
            return
        order.filled, order.filled_amount = qty, amount
        price = delta_amount / delta_qty
        pos = self.state.positions.get(order.code)
        if order.side == "buy":
            if delta_qty == qty:  # 이 주문의 첫 체결
                self.state.buys += 1
                if order.code not in self.state.bought:
                    self.state.bought.append(order.code)
            if pos is None:
                last = round(price)
                self.state.positions[order.code] = Position(
                    order.code, order.name, delta_qty, price, last, last
                )
            else:
                total = pos.avg_price * pos.qty + delta_amount
                pos.qty += delta_qty
                pos.avg_price = total / pos.qty
            if order.code in self.candidates:
                self.candidates[order.code].status = "매수 체결"
            self._log(f"매수 체결: {order.name} {delta_qty}주 × {price:,.0f}원")
            return
        if pos is not None:
            profit = (price - pos.avg_price) * min(delta_qty, pos.qty)
            self.state.realized += profit
            pos.qty -= delta_qty
            pos.rejects = 0
            if pos.qty <= 0:
                del self.state.positions[order.code]
            self._log(
                f"매도 체결: {order.name} {delta_qty}주 × {price:,.0f}원, "
                f"손익 {profit:+,.0f}원 ({order.reason})"
            )

    def _exit_signal(self, pos: Position) -> tuple[str, bool]:
        s, rate = self.settings, pos.profit_rate
        if s.stop_loss and rate <= -s.stop_loss:
            return "손실제한", True
        peak_rate = (pos.peak / pos.avg_price - 1) * 100
        if s.trailing_drop and peak_rate >= s.trailing_start:
            if pos.last_price <= pos.peak * (1 - s.trailing_drop / 100):
                return "트레일링스탑", True
        if s.take_profit and rate >= s.take_profit:
            return "이익실현", False
        return "", False

    def _check_daily_loss(self, now: datetime) -> list[Action]:
        limit = self.settings.daily_loss_limit
        if not limit or self.total_profit > -limit:
            return []
        if all(p.exit_reason for p in self.state.positions.values()) and not self.buying:
            return []
        self._log(f"당일 손실 한도에 도달했습니다: {self.total_profit:+,.0f}원")
        return self.sell_all(now, "당일 손실 한도")

    def _buy_block(self, code: str, now: datetime, manual: bool) -> str:
        s, st = self.settings, self.state
        if self.needs_check:
            return "확인 필요"
        if not manual and not self.buying:
            return "매수 중지"
        if not self._market_open(now):
            return "장 시간 아님"
        if not self.ignore_hours and not (
            parse_time(s.buy_start) <= now.time() <= parse_time(s.buy_end)
        ):
            return "매수 시간 아님"
        if s.sell_at_close and s.auto_sell and not self.ignore_hours:
            if now.time() >= parse_time(s.close_time):
                return "장 마감 매도 시간"
        if code in st.positions or any(o.code == code for o in self.active_orders):
            return "보유 또는 주문 중"
        if not s.allow_rebuy and code in st.bought:
            return "재매수 제한"
        waiting = [o for o in self.active_orders if o.side == "buy" and not o.filled]
        if st.buys + len(waiting) >= s.max_buys_per_day:
            return "하루 매수 횟수 초과"
        if s.daily_loss_limit and self.total_profit <= -s.daily_loss_limit:
            return "당일 손실 한도"
        used = set(st.positions) | {o.code for o in self.active_orders if o.side == "buy"}
        if len(used) >= s.max_positions:
            return "보유 종목 수 초과"
        return ""

    def _try_buy(self, cand: Candidate, now: datetime, manual: bool = False) -> list[Action]:
        blocked = self._buy_block(cand.code, now, manual)
        if blocked:
            cand.status = blocked
            return []
        price = int(round_to_tick(cand.price))
        if self.settings.buy_ticks:
            price = int(add_ticks(price, self.settings.buy_ticks))
        qty = self.settings.amount_per_stock // price
        if qty <= 0:
            cand.status = "금액 부족"
            return []
        cand.status = "매수 주문"
        order_price = price if self.settings.buy_type == "limit" else 0
        reason = "수동 매수" if manual else "조건 포착"
        return [self._new_order("buy", cand.code, cand.name, qty, order_price, reason, now)]

    def _try_sell(self, pos: Position, now: datetime, reason: str = "") -> list[Action]:
        if pos.rejects >= MAX_SELL_REJECTS or not self._market_open(now):
            return []
        if pos.retry_at and now < datetime.fromisoformat(pos.retry_at):
            return []
        pending = [o for o in self.active_orders if o.code == pos.code]
        if any(o.side == "sell" for o in pending):
            return []
        if pending:
            # 매수 잔량이 살아 있으면 먼저 취소한다. 끝난 뒤 timer나 tick이 다시 부른다.
            return [c for o in pending for c in self._cancel(o)]
        price = 0
        if self.settings.sell_type == "limit":
            price = int(round_to_tick(pos.last_price))
        return [
            self._new_order(
                "sell", pos.code, pos.name, pos.qty, price, reason or pos.exit_reason, now
            )
        ]

    def _new_order(
        self,
        side: Literal["buy", "sell"],
        code: str,
        name: str,
        qty: int,
        price: int,
        reason: str,
        now: datetime,
    ) -> Submit:
        key = self.state.next_key
        self.state.next_key += 1
        order = Order(key, side, code, name, qty, price, reason, now.isoformat())
        self.state.orders[key] = order
        label = "매수" if side == "buy" else "매도"
        shown = f"{price:,}원" if price else "시장가"
        self._log(f"{label} 주문: {name} {qty}주 {shown} ({reason})")
        return Submit(order)

    def _cancel(self, order: Order) -> list[Cancel]:
        if order.status != OPEN:
            return []
        order.status = CANCELLING
        return [Cancel(order)]

    def _market_open(self, now: datetime) -> bool:
        if self.ignore_hours:
            return True
        return now.weekday() < 5 and MARKET_OPEN <= now.time() < MARKET_CLOSE

    def _roll_day(self, now: datetime) -> None:
        today = now.date().isoformat()
        if self.state.date == today:
            return
        # 주문번호는 날마다 새로 시작하고 미체결 주문은 장이 끝나면 사라진다.
        self.state.date = today
        self.state.buys, self.state.realized = 0, 0.0
        self.state.bought.clear()
        self.state.orders.clear()
        self.candidates.clear()

    def _log(self, message: str) -> None:
        self.messages.append(message)
