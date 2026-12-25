import json
from datetime import datetime, timedelta

import pytest

from top_traders.engine import DONE, KST, OPEN, UNKNOWN, Cancel, Engine, State, Submit
from top_traders.settings import Settings

NOW = datetime(2026, 12, 28, 10, 0, tzinfo=KST)  # 월요일
CODE = "005930"


def make(**overrides) -> Engine:
    engine = Engine(Settings(**overrides))
    engine.start(NOW)
    return engine


def fill(engine, order, qty=None, price=None):
    qty = order.qty if qty is None else qty
    price = price or order.price
    still_open = {order.order_no} if qty < order.qty else set()
    engine.reconcile({order.order_no: (qty, qty * price)}, still_open)


def buy(engine, code=CODE, price=10_000, number="1"):
    [action] = engine.captured(code, "종목" + code, price, NOW)
    engine.accepted(action.order.key, number)
    fill(engine, action.order)
    return engine.state.positions[code]


def only_sell(actions):
    [action] = actions
    assert isinstance(action, Submit) and action.order.side == "sell"
    return action.order


def test_capture_buys_by_amount():
    engine = make(amount_per_stock=1_000_000)
    [action] = engine.captured(CODE, "삼성전자", 71_500, NOW)
    assert (action.order.qty, action.order.price) == (13, 71_500)


def test_buy_ticks_change_price():
    engine = make(buy_ticks=2)
    [action] = engine.captured(CODE, "삼성전자", 71_500, NOW)
    assert action.order.price == 71_700


@pytest.mark.parametrize(
    ("settings", "when", "status"),
    [
        ({}, NOW.replace(hour=8, minute=59), "장 시간 아님"),
        ({}, NOW - timedelta(days=1), "장 시간 아님"),
        ({"buy_start": "10:30"}, NOW, "매수 시간 아님"),
        ({"amount_per_stock": 10_000}, NOW, "금액 부족"),
        ({"close_time": "09:50"}, NOW, "장 마감 매도 시간"),
    ],
)
def test_buy_is_blocked(settings, when, status):
    engine = make(**settings)
    assert engine.captured(CODE, "삼성전자", 71_500, when) == []
    assert engine.candidates[CODE].status == status


def test_max_positions_counts_pending_orders():
    engine = make(max_positions=1)
    assert engine.captured("000001", "가", 10_000, NOW)
    assert engine.captured("000002", "나", 10_000, NOW) == []


def test_daily_buy_count_includes_pending_orders():
    engine = make(max_buys_per_day=1)
    assert engine.captured("000001", "가", 10_000, NOW)
    assert engine.captured("000002", "나", 10_000, NOW) == []


def test_rebuy_only_when_allowed():
    for allowed in (False, True):
        engine = make(allow_rebuy=allowed)
        buy(engine)
        order = only_sell(engine.sell_now(CODE, NOW))
        engine.accepted(order.key, "2")
        fill(engine, order, price=10_000)
        assert bool(engine.captured(CODE, "가", 10_000, NOW)) is allowed


def test_unfilled_buy_does_not_block_rebuy():
    engine = make()
    [action] = engine.captured(CODE, "가", 10_000, NOW)
    engine.rejected(action.order.key, "증거금 부족", NOW)
    assert engine.captured(CODE, "가", 10_000, NOW)


def test_manual_mode_lists_without_buying():
    engine = make(auto_buy=False)
    assert engine.captured(CODE, "가", 10_000, NOW) == []
    assert engine.buy_now(CODE, NOW)


def test_stop_loss_and_take_profit():
    engine = make(stop_loss=2, take_profit=3)
    buy(engine)
    assert engine.tick(CODE, 9_810, NOW) == []
    assert only_sell(engine.tick(CODE, 9_800, NOW)).reason == "손실제한"

    engine = make(stop_loss=2, take_profit=3)
    buy(engine)
    assert engine.tick(CODE, 10_290, NOW) == []
    assert only_sell(engine.tick(CODE, 10_300, NOW)).reason == "이익실현"


def test_trailing_stop_waits_for_start():
    engine = make(take_profit=0, stop_loss=5, trailing_start=3, trailing_drop=1)
    buy(engine)
    assert engine.tick(CODE, 10_200, NOW) == []
    assert engine.tick(CODE, 10_050, NOW) == []  # 고점 수익률이 3%에 못 미친다
    assert engine.tick(CODE, 10_500, NOW) == []
    assert engine.tick(CODE, 10_400, NOW) == []
    assert only_sell(engine.tick(CODE, 10_390, NOW)).reason == "트레일링스탑"


def test_one_sell_order_at_a_time():
    engine = make()
    buy(engine)
    assert engine.tick(CODE, 9_000, NOW)
    assert engine.tick(CODE, 8_900, NOW) == []


def test_exit_continues_after_buying_stops():
    engine = make()
    buy(engine)
    engine.stop()
    assert engine.captured("000001", "나", 10_000, NOW) == []
    assert only_sell(engine.tick(CODE, 9_000, NOW))


def test_manual_sell_mode_never_exits_by_itself():
    engine = make(auto_sell=False)
    buy(engine)
    assert engine.tick(CODE, 5_000, NOW) == []
    assert engine.timer(NOW.replace(hour=15, minute=16)) == []


def test_partial_fills_build_average_and_are_idempotent():
    engine = make(amount_per_stock=100_000)
    [action] = engine.captured(CODE, "가", 10_000, NOW)
    order = action.order
    engine.accepted(order.key, "1")
    engine.reconcile({"1": (4, 40_000)}, {"1"})
    engine.reconcile({"1": (4, 40_000)}, {"1"})
    assert engine.state.positions[CODE].qty == 4
    engine.reconcile({"1": (10, 98_800)}, set())
    pos = engine.state.positions[CODE]
    assert (pos.qty, pos.avg_price, order.status) == (10, 9_880, DONE)
    assert engine.state.buys == 1


def test_unfilled_order_is_cancelled_then_closed():
    engine = make(cancel_after=30)
    [action] = engine.captured(CODE, "가", 10_000, NOW)
    engine.accepted(action.order.key, "1")
    assert engine.timer(NOW + timedelta(seconds=29)) == []
    [cancel] = engine.timer(NOW + timedelta(seconds=30))
    assert isinstance(cancel, Cancel)
    for _ in range(3):
        engine.reconcile({}, set())
    assert action.order.status == DONE and not engine.state.positions


def test_missing_order_is_not_closed_at_once():
    engine = make()
    [action] = engine.captured(CODE, "가", 10_000, NOW)
    engine.accepted(action.order.key, "1")
    engine.reconcile({}, set())
    assert action.order.status == OPEN


def test_fill_arriving_after_close_still_counts():
    engine = make()
    [action] = engine.captured(CODE, "가", 10_000, NOW)
    engine.accepted(action.order.key, "1")
    for _ in range(3):
        engine.reconcile({}, set())
    engine.reconcile({"1": (5, 50_000)}, set())
    assert engine.state.positions[CODE].qty == 5


def test_stop_loss_cancels_remaining_buy_first():
    engine = make()
    [action] = engine.captured(CODE, "가", 10_000, NOW)
    engine.accepted(action.order.key, "1")
    engine.reconcile({"1": (40, 400_000)}, {"1"})
    [cancel] = engine.tick(CODE, 9_000, NOW)
    assert isinstance(cancel, Cancel)
    for _ in range(3):
        engine.reconcile({"1": (40, 400_000)}, set())
    assert only_sell(engine.timer(NOW)).qty == 40


def test_partly_filled_stop_loss_is_resent_even_if_price_recovers():
    engine = make(cancel_after=10)
    buy(engine)
    order = only_sell(engine.tick(CODE, 9_800, NOW))
    engine.accepted(order.key, "2")
    engine.reconcile({"2": (30, 294_000)}, {"2"})
    later = NOW + timedelta(seconds=10)
    engine.timer(later)
    for _ in range(3):
        engine.reconcile({"2": (30, 294_000)}, set())
    assert only_sell(engine.tick(CODE, 10_000, later)).qty == 70


def test_unknown_order_blocks_resend_until_checked():
    engine = make()
    buy(engine)
    order = only_sell(engine.tick(CODE, 9_000, NOW))
    engine.unknown(order.key, "ReadTimeout")
    assert engine.tick(CODE, 8_000, NOW) == []
    assert engine.captured("000001", "나", 10_000, NOW) == []
    with pytest.raises(ValueError):
        engine.start(NOW)
    engine.clear_checks({CODE: 100})
    assert only_sell(engine.tick(CODE, 8_000, NOW))


def test_repeated_sell_rejection_stops_retrying():
    engine = make()
    buy(engine)
    now = NOW
    for _ in range(3):
        order = only_sell(engine.tick(CODE, 9_000, now))
        engine.rejected(order.key, "거부", now)
        assert engine.tick(CODE, 9_000, now) == []
        now += timedelta(seconds=5)
    assert engine.tick(CODE, 9_000, now) == []
    assert engine.needs_check and not engine.buying


def test_daily_loss_limit_sells_everything():
    engine = make(stop_loss=30, daily_loss_limit=50_000)
    buy(engine, "000001", number="1")
    buy(engine, "000002", number="2")
    assert engine.tick("000001", 9_600, NOW) == []
    actions = engine.tick("000001", 9_500, NOW)
    assert {a.order.code for a in actions} == {"000001", "000002"}
    assert not engine.buying


def test_close_time_sells_everything():
    engine = make()
    buy(engine)
    assert engine.timer(NOW.replace(hour=15, minute=14)) == []
    assert only_sell(engine.timer(NOW.replace(hour=15, minute=15))).reason == "장 마감 매도"


def test_never_sells_more_than_it_bought():
    engine = make()
    pos = buy(engine)
    engine.match_holdings({CODE: 500})
    assert pos.qty == 100
    engine.match_holdings({CODE: 60})
    assert only_sell(engine.sell_now(CODE, NOW)).qty == 60


def test_state_survives_restart():
    engine = make()
    buy(engine)
    [pending] = engine.captured("000001", "나", 10_000, NOW)
    saved = json.loads(json.dumps(engine.state.to_dict()))
    restored = Engine(Settings(), State.from_dict(saved))
    assert restored.state.positions == engine.state.positions
    # 응답을 받기 전에 꺼진 주문은 다시 보내지 않고 확인을 요구한다.
    assert restored.state.orders[pending.order.key].status == UNKNOWN
    assert restored.needs_check


def test_new_day_keeps_positions_and_clears_orders():
    engine = make()
    buy(engine)
    engine.timer(NOW + timedelta(days=1))
    assert engine.state.positions and not engine.state.orders
    assert engine.state.buys == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"max_positions": 11},
        {"stop_loss": 0},
        {"trailing_start": 3},
        {"buy_start": "15:00", "buy_end": "10:00"},
        {"close_time": "15:25"},
        {"buy_start": "아침"},
    ],
)
def test_bad_settings_are_refused(bad):
    with pytest.raises(ValueError):
        Settings(**bad).validate()
