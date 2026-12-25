"""매매 설정: 값 검증과 JSON 변환."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from datetime import time
from typing import Any


@dataclass
class Settings:
    auto_buy: bool = True
    auto_sell: bool = True

    max_positions: int = 5
    amount_per_stock: int = 1_000_000
    max_buys_per_day: int = 20
    allow_rebuy: bool = False
    buy_start: str = "09:00"
    buy_end: str = "15:18"
    buy_type: str = "limit"
    buy_ticks: int = 0
    sell_type: str = "market"

    # 0이면 사용하지 않는다. 단위는 %.
    take_profit: float = 3.0
    stop_loss: float = 2.0
    trailing_start: float = 0.0
    trailing_drop: float = 0.0

    cancel_after: int = 30
    # 당일 손실이 이 금액에 닿으면 전량 매도하고 매수를 멈춘다. 0이면 사용하지 않는다.
    daily_loss_limit: int = 0
    sell_at_close: bool = True
    close_time: str = "15:15"

    def validate(self) -> None:
        def between(value: float, low: float, high: float, label: str) -> None:
            if not low <= value <= high:
                raise ValueError(f"{label}: {low:,}~{high:,} 사이로 입력하세요.")

        between(self.max_positions, 1, 10, "보유 종목 수")
        between(self.amount_per_stock, 10_000, 100_000_000, "종목당 금액")
        between(self.max_buys_per_day, 1, 1_000, "하루 매수 횟수")
        between(self.buy_ticks, -10, 10, "매수 호가 조정")
        between(self.take_profit, 0, 30, "이익실현")
        between(self.stop_loss, 0, 30, "손실제한")
        between(self.trailing_start, 0, 30, "트레일링 시작")
        between(self.trailing_drop, 0, 30, "트레일링 하락폭")
        between(self.cancel_after, 10, 600, "미체결 취소")
        between(self.daily_loss_limit, 0, 1_000_000_000, "당일 손실 한도")
        if self.buy_type not in ("limit", "market") or self.sell_type not in ("limit", "market"):
            raise ValueError("주문 유형은 지정가 또는 시장가입니다.")
        if self.trailing_start and not self.trailing_drop:
            raise ValueError("트레일링 시작을 쓰려면 하락폭도 입력하세요.")
        start, end, close = map(parse_time, (self.buy_start, self.buy_end, self.close_time))
        if not time(9) <= start < end <= time(15, 20):
            raise ValueError("매수 시간은 09:00~15:20 안에서 시작이 종료보다 빨라야 합니다.")
        if not time(9) < close <= time(15, 20):
            raise ValueError("장 마감 매도 시각은 15:20 이전이어야 합니다.")
        if self.auto_sell and not self.stop_loss:
            raise ValueError("자동매도에는 손실제한이 필요합니다.")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Settings:
        known = {f.name for f in fields(cls)}
        settings = cls(**{k: v for k, v in data.items() if k in known})
        settings.validate()
        return settings


def parse_time(text: str) -> time:
    try:
        return time.fromisoformat(text)
    except ValueError:
        raise ValueError(f"시각 형식이 잘못됐습니다: {text}") from None
