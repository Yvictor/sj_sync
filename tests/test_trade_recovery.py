"""Recovery of Trades and positions after missed reports (Shioaji 1.2/1.3)."""

import copy
import datetime
import random
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from sj_sync import PositionSync
from shioaji.contracts import Stock
from sj_sync import ledger as ledger_module
from sj_sync import position_sync as position_sync_module
from sj_sync import recovery as recovery_module
from sj_sync.ledger import TradeLedger
from sj_sync.models import StockPosition
from sj_sync.recovery import RecoveryResult, RecoveryScheduler, ReportSequenceTracker
from sj_sync.shioaji_compat import (
    AccountType,
    Action,
    Deal,
    OrderState,
    SjFuturePosition,
    SjStockPosition,
    Status,
    StockOrderCond,
    sj,
)

ACCOUNT = "91001234567"
live_sync_only = pytest.mark.skipif(
    tuple(int(part) for part in sj.__version__.split(".")[:2]) not in {(1, 2), (1, 3)},
    reason="Live Trade synchronization is supported on Shioaji 1.2/1.3",
)


@pytest.fixture(autouse=True)
def fast_timers(monkeypatch):
    monkeypatch.setattr(recovery_module, "FOLLOW_UP_SECONDS", 0.1)
    monkeypatch.setattr(recovery_module, "MIN_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(recovery_module, "RETRY_SECONDS", (0.03,))
    monkeypatch.setattr(recovery_module, "RECHECK_SECONDS", (0.1, 0.1, 0.1))
    monkeypatch.setattr(position_sync_module, "MAX_ATTEMPTS", 3)
    monkeypatch.setattr(recovery_module, "WAIT_SECONDS", (0.02,))
    monkeypatch.setattr(recovery_module, "SPACING_SECONDS", 0.0)
    monkeypatch.setattr(position_sync_module, "POSITION_SETTLE_SECONDS", 0.05)
    monkeypatch.setattr(position_sync_module, "UNRESOLVED_REPORT_SECONDS", 0.1)
    monkeypatch.setattr(position_sync_module, "POSITION_QUIET_SECONDS", 0.05)
    monkeypatch.setattr(position_sync_module, "RECHECK_SECONDS", 0.05)


def wait_until(condition, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return bool(condition())


class FakeSession:
    """The part of Shioaji 1.3's SolaceAPI that dispatches session events."""

    def __init__(self):
        self.on_event_callback = lambda *_args: None
        self.set_event_callback(self.on_event_callback)

    def on_event_wrap(self, resp_code, event_code, info, event):
        self.on_event_callback(resp_code, event_code, info, event)

    def set_event_callback(self, func):
        self.on_event_callback = func
        self.registered = self.on_event_wrap

    def emit(self, event_code):
        self.registered(0, event_code, "", "")


class Server:
    """A fake Native API whose update_status() replaces trade.status like 1.3."""

    def __init__(self, quantity=5):
        self.account = SimpleNamespace(
            broker_id="9100",
            account_id="1234567",
            account_type=AccountType.Stock,
            signed=True,
        )
        self.trade = SimpleNamespace(
            order=SimpleNamespace(
                id="order-1",
                account=self.account,
                quantity=quantity,
                price=100.0,
                order_cond=StockOrderCond.Cash,
                action=Action.Buy,
            ),
            contract=SimpleNamespace(code="2330"),
            status=self.status(Status.Submitted),
        )
        self.answer = self.status(Status.Submitted)
        self.held = 0
        self.during_query = lambda: None
        self.api = Mock()
        self.api.simulation = False
        self.api.quote = FakeSession()
        self.api.stock_account = self.account
        self.api.list_accounts.return_value = [self.account]
        self.api.list_trades.side_effect = lambda: [self.trade]
        self.api.update_status.side_effect = self.update_status
        self.api.list_positions.side_effect = lambda **_kwargs: self.positions()

    @staticmethod
    def status(status, deals=(), cancelled=0, order_quantity=5):
        return SimpleNamespace(
            id="order-1",
            status=status,
            status_code="00",
            msg="",
            web_id="",
            order_datetime=None,
            modified_time=None,
            modified_price=0,
            order_quantity=order_quantity,
            deal_quantity=sum(quantity for _seq, quantity in deals),
            cancel_quantity=cancelled,
            deals=[
                Deal(seq=seq, price=100.0, quantity=quantity, ts=1.0)
                for seq, quantity in deals
            ],
        )

    def update_status(self, *_args, **_kwargs):
        answer = SimpleNamespace(**vars(self.answer))
        answer.deals = list(answer.deals)
        self.during_query()
        self.trade.status = answer

    def positions(self):
        if not self.held:
            return []
        position = Mock(spec=SjStockPosition)
        position.code = "2330"
        position.direction = Action.Buy
        position.quantity = self.held
        position.yd_quantity = 0
        position.cond = StockOrderCond.Cash
        return [position]

    def report(self, state, data):
        self.api.set_order_callback.call_args.args[0](state, data)

    def deal(
        self,
        seq,
        quantity=1,
        event_seq=None,
        seqno="000001",
        ordno="A0001",
        code="2330",
    ):
        data = {
            "trade_id": "order-1",
            "seqno": seqno,
            "ordno": ordno,
            "exchange_seq": seq,
            "broker_id": "9100",
            "account_id": "1234567",
            "action": "Buy",
            "code": code,
            "order_cond": "Cash",
            "price": 100.0,
            "quantity": quantity,
            "ts": 1.0,
        }
        if event_seq is not None:
            data["event_id"] = f"v1:SD:x:r1:{event_seq}"
        self.report(OrderState.StockDeal, data)

    def cancel(self, quantity, op_type="Cancel", ts=2.0, order_quantity=5):
        self.report(
            OrderState.StockOrder,
            {
                "operation": {"op_type": op_type, "op_code": "00", "op_msg": ""},
                "order": {
                    "id": "order-1",
                    "account": {"broker_id": "9100", "account_id": "1234567"},
                },
                "status": {
                    "id": "order-1",
                    "exchange_ts": ts,
                    "cancel_quantity": quantity,
                    "order_quantity": order_quantity,
                },
                "contract": {"security_type": "STK", "code": "2330"},
            },
        )


def no_answer():
    """Shioaji's own TimeoutError, which is not the built-in one."""
    return sj.error.TimeoutError.__new__(sj.error.TimeoutError)


class Network:
    """Deliver session events in order on one thread and watch every query."""

    def __init__(self, server):
        self.server = server
        self.down = False
        self.sent_while_down = 0
        self.pause = 0.0  # Between two events.
        self._drop_next = False
        self._down_since = 0.0
        self._events = ThreadPoolExecutor(max_workers=1)
        api = server.api
        api.update_status.side_effect = self.guard(api.update_status.side_effect)
        api.list_positions.side_effect = self.guard(api.list_positions.side_effect)

    def guard(self, query):
        def guarded(*args, **kwargs):
            if self.down:
                # Event 12 needs a moment to arrive; no program can know before.
                if time.monotonic() - self._down_since > 0.05:
                    self.sent_while_down += 1  # Shioaji 1.3 would freeze here.
                raise no_answer()
            if self._drop_next:
                self._drop_next = False
                self.drop()
                time.sleep(0.1)
                raise no_answer()
            return query(*args, **kwargs)

        return guarded

    def emit(self, event_code):
        def deliver():
            self.server.api.quote.emit(event_code)
            time.sleep(self.pause)

        self._events.submit(deliver)

    def flush(self):
        self._events.submit(lambda: None).result(2)

    def drop(self):
        self._down_since = time.monotonic()
        self.down = True
        self.emit(12)

    def drop_during_query(self):
        self._drop_next = True

    def restore(self):
        self.down = False
        self.emit(13)


@pytest.fixture
def server():
    return Server()


@pytest.fixture
def sync(server):
    with PositionSync(server.api) as instance:
        server.api.update_status.reset_mock()
        server.api.list_positions.reset_mock()
        instance._unexplained_until.clear()  # As if created a while ago.
        yield instance


def held(sync):
    return sum(position.quantity for position in sync.list_positions())


def follow_up_planned(sync):
    """Whether the first query after reconnecting has finished."""
    request = sync._recovery._requests.get(ACCOUNT)
    return request is not None and request.confirm_at > 0


def idle(sync):
    return wait_until(lambda: not sync._recovery._requests)


@live_sync_only
class TestReconnect:
    def test_deal_missed_while_disconnected_is_recovered(self, server, sync):
        users_trade = server.trade
        server.api.quote.emit(12)
        server.answer = server.status(Status.PartFilled, [("000001", 2)])
        server.held = 2
        time.sleep(0.1)
        server.api.update_status.assert_not_called()

        server.api.quote.emit(13)

        assert wait_until(lambda: held(sync) == 2)
        assert users_trade.status.status == Status.PartFilled
        assert users_trade.status.deal_quantity == 2
        assert idle(sync)
        # Once, then a follow-up. A slow machine may also fit in a recheck.
        assert server.api.update_status.call_count in (2, 3)

    def test_follow_up_finds_what_the_first_query_could_not(self, server, sync):
        server.api.quote.emit(12)
        server.api.quote.emit(13)
        assert wait_until(lambda: server.api.list_positions.call_count == 1)
        server.answer = server.status(Status.Filled, [("1", 5)])
        server.held = 5

        assert wait_until(lambda: held(sync) == 5)
        assert server.trade.status.status == Status.Filled

    def test_other_queries_do_not_replace_the_follow_up(
        self, server, sync, monkeypatch
    ):
        monkeypatch.setattr(recovery_module, "FOLLOW_UP_SECONDS", 1.0)
        server.api.quote.emit(13)
        assert wait_until(lambda: follow_up_planned(sync))
        sync._recovery.request(ACCOUNT, 0.05, forced=True)
        assert wait_until(lambda: server.api.update_status.call_count == 2, 0.8)
        assert wait_until(lambda: server.api.update_status.call_count == 3)
        assert idle(sync)

    def test_follow_up_is_not_replaced_by_a_query_that_began_earlier(
        self, server, sync, monkeypatch
    ):
        monkeypatch.setattr(recovery_module, "FOLLOW_UP_SECONDS", 0.2)
        server.api.quote.emit(13)
        assert wait_until(lambda: follow_up_planned(sync))
        server.during_query = lambda: time.sleep(0.3)
        sync._recovery.request(ACCOUNT, 0.05, forced=True)
        assert wait_until(lambda: server.api.update_status.call_count == 3)

    def test_due_follow_up_comes_before_a_recheck(self, server, sync, monkeypatch):
        monkeypatch.setattr(recovery_module, "FOLLOW_UP_SECONDS", 0.2)
        monkeypatch.setattr(recovery_module, "RECHECK_SECONDS", (60, 60, 60))
        server.api.quote.emit(13)
        assert wait_until(lambda: follow_up_planned(sync))
        server.during_query = lambda: time.sleep(0.3)
        server.deal("1")  # The answer does not have this deal: RECHECK.
        sync._recovery.request(ACCOUNT, 0.05, forced=True)
        assert wait_until(lambda: server.api.update_status.call_count >= 3)

    def test_first_positions_without_a_deal_of_the_day(self, server):
        """Yesterday's 2 look like today's deal of 2, but the answer is behind."""
        server.trade.status = server.status(Status.PartFilled, [("1", 2)])
        server.answer = server.status(Status.PartFilled, [("1", 2)])
        server.held = 2
        with PositionSync(server.api) as sync:
            server.held = 4
            assert wait_until(lambda: held(sync) == 4)

    def test_positions_behind_the_trades_after_a_new_login(self, server, sync):
        server.api.quote.emit(1)
        server.api.quote.emit(0)
        server.answer = server.status(Status.PartFilled, [("1", 2)])
        sync.sync_from_api()
        assert (server.trade.status.deal_quantity, held(sync)) == (2, 0)
        calls = server.api.list_positions.call_count
        assert wait_until(lambda: server.api.list_positions.call_count > calls)
        server.held = 2
        assert wait_until(lambda: held(sync) == 2)
        assert idle(sync)

    def test_failed_query_is_retried(self, server, sync):
        server.answer = server.status(Status.Cancelled, cancelled=5)
        failures = [TimeoutError("query"), TimeoutError("query")]

        def flaky(*args, **kwargs):
            if failures:
                raise failures.pop()
            server.update_status()

        server.api.update_status.side_effect = flaky
        server.api.quote.emit(13)

        assert wait_until(lambda: server.trade.status.status == Status.Cancelled)

    def test_nothing_is_queried_after_shioaji_gives_up(self, server, sync):
        server.api.quote.emit(12)
        server.api.quote.emit(1)
        time.sleep(0.15)
        server.api.update_status.assert_not_called()

        # Syncing without a new login must not query either.
        sync.sync_from_api()
        server.api.update_status.assert_not_called()

        # A new login works again, and the user syncs as documented.
        server.api.quote.emit(0)
        server.answer = server.status(Status.Filled, [("1", 5)])
        sync.sync_from_api()
        assert server.trade.status.status == Status.Filled

    def test_unsigned_accounts_are_not_queried(self, server, sync):
        server.account.signed = False
        server.api.quote.emit(13)
        time.sleep(0.15)
        server.api.update_status.assert_not_called()

    def test_replaced_trade_object_updates_the_users_reference(self, server, sync):
        users_trade = server.trade
        users_trade.order.ordno = "A0001"
        server.trade = SimpleNamespace(**vars(users_trade))
        server.answer = server.status(Status.Filled, [("1", 5)])
        server.api.quote.emit(13)
        assert wait_until(lambda: users_trade.status.status == Status.Filled)

    def test_connection_lost_again_before_positions_are_queried(self, server, sync):
        server.answer = server.status(Status.Filled, [("1", 5)])
        server.held = 5
        server.during_query = lambda: server.api.quote.emit(12)
        server.api.quote.emit(13)
        assert wait_until(lambda: server.trade.status.status == Status.Filled)
        time.sleep(0.1)
        server.api.list_positions.assert_not_called()

        server.during_query = lambda: None
        server.api.quote.emit(13)
        assert wait_until(lambda: held(sync) == 5)

    def test_late_report_after_giving_up_does_not_query(self, server, sync):
        server.deal("1", event_seq=1)
        server.api.quote.emit(1)
        server.deal("3", event_seq=3)
        time.sleep(0.15)
        server.api.update_status.assert_not_called()

    def test_unknown_account_is_ignored(self, server, sync):
        sync._recovery.request("other", 0, forced=True)
        assert idle(sync)
        server.api.update_status.assert_not_called()


@live_sync_only
class TestEventCallback:
    @pytest.mark.parametrize("broken", ["missing", "failing"])
    def test_no_automatic_query_without_session_events(self, server, broken):
        session = server.api.quote
        original = session.on_event_wrap
        if broken == "missing":
            server.api.quote = None
        else:
            session.set_event_callback = Mock(side_effect=RuntimeError("closed"))
        with PositionSync(server.api) as sync:
            assert session.on_event_wrap == original
            server.api.update_status.reset_mock()
            server.deal("1", event_seq=1)
            server.deal("9", event_seq=3)
            time.sleep(0.1)
            server.api.update_status.assert_not_called()
            # The user can still sync, as before.
            server.held = 5
            sync.sync_from_api()
            assert held(sync) == 5

    def test_user_callback_still_runs_if_observing_fails(self, server, sync):
        seen = []
        server.api.quote.set_event_callback(lambda *args: seen.append(args[1]))
        sync._recovery.on_session_event = Mock(side_effect=RuntimeError("bug"))
        server.api.quote.emit(13)
        assert seen == [13]

    def test_malformed_report_still_reaches_the_user(self, server, sync):
        seen = []
        sync.set_order_callback(lambda state, data: seen.append(data))
        sync._observe_report(OrderState.StockOrder, {})
        server.deal("1", event_seq="not-a-number")
        assert len(seen) == 1

    def test_user_callback_works_before_and_after_sync_is_created(self, server):
        before, after = [], []
        server.api.quote.set_event_callback(lambda *args: before.append(args[1]))
        with PositionSync(server.api):
            server.api.quote.emit(12)
            server.api.quote.set_event_callback(lambda *args: after.append(args[1]))
            server.api.update_status.reset_mock()
            server.api.quote.emit(13)
            assert wait_until(lambda: server.api.update_status.called)
        assert (before, after) == ([12], [13])

    def test_close_restores_the_session_and_stops_recovery(self, server):
        seen = []
        sync = PositionSync(server.api)
        server.api.quote.set_event_callback(lambda *args: seen.append(args[1]))
        sync.close()
        server.api.update_status.reset_mock()
        server.api.quote.emit(13)
        time.sleep(0.1)
        server.api.update_status.assert_not_called()
        assert seen == [13]

    def test_two_syncs_can_close_in_any_order(self, server):
        seen = []
        first, second = PositionSync(server.api), PositionSync(server.api)
        server.api.quote.set_event_callback(lambda *args: seen.append(args[1]))
        first.close()
        server.api.quote.emit(12)
        second.close()
        server.api.quote.emit(13)
        assert seen == [12, 13]


@live_sync_only
class TestSequenceGap:
    def test_gap_recovers_the_skipped_deal(self, server, sync):
        server.deal("1", event_seq=1)
        server.answer = server.status(Status.PartFilled, [("1", 1), ("2", 1), ("3", 1)])
        server.held = 3
        server.deal("3", event_seq=3)

        assert wait_until(lambda: held(sync) == 3)
        assert server.trade.status.deal_quantity == 3

    def test_late_report_closes_the_gap_without_a_query(self, server, sync):
        for seq in (1, 3, 2):
            server.deal(str(seq), event_seq=seq)
        assert idle(sync)
        server.api.update_status.assert_not_called()
        assert server.trade.status.deal_quantity == 3
        assert held(sync) == 3

    def test_reports_without_event_id_do_not_query(self, server, sync):
        server.deal("1")
        server.deal("2")
        time.sleep(0.1)
        server.api.update_status.assert_not_called()

    def test_unresolved_report_is_recovered(self, server, sync):
        trade, server.trade = server.trade, None
        sync._trades.clear()
        server.api.list_trades.side_effect = lambda: [trade] if server.trade else []

        def appear(*_args, **_kwargs):
            server.trade = trade

        server.api.update_status.side_effect = appear
        server.cancel(5)
        assert wait_until(lambda: trade.status.status == Status.Cancelled)
        assert trade.status.cancel_quantity == 5


@live_sync_only
class TestNoDoubleCounting:
    def recover(self, server, sync):
        server.api.quote.emit(13)
        assert wait_until(lambda: server.api.update_status.called)
        assert idle(sync)

    def test_deal_report_after_the_query_counts_once(self, server, sync):
        server.answer = server.status(Status.PartFilled, [("000001", 1)])
        server.held = 1
        self.recover(server, sync)

        server.deal("1")

        assert server.trade.status.deal_quantity == 1
        assert len(server.trade.status.deals) == 1
        assert held(sync) == 1

    def test_new_deal_after_the_query_still_counts(self, server, sync):
        server.answer = server.status(Status.PartFilled, [("1", 1)])
        server.held = 1
        self.recover(server, sync)

        server.deal("2")

        assert server.trade.status.deal_quantity == 2
        assert held(sync) == 2

    def test_deal_without_matching_sequence_asks_the_server(self, server, sync):
        server.answer = server.status(Status.Filled, [("other", 5)])
        server.held = 5
        self.recover(server, sync)
        server.api.update_status.reset_mock()

        server.deal("1", quantity=5)

        assert server.trade.status.deal_quantity == 5
        assert wait_until(lambda: server.api.update_status.called)
        assert wait_until(lambda: held(sync) == 5)

    def test_cancel_report_after_the_query_counts_once(self, server, sync):
        server.answer = server.status(Status.Submitted, cancelled=2)
        self.recover(server, sync)

        server.cancel(2, op_type="UpdateQty")
        assert server.trade.status.cancel_quantity == 2

    def test_new_cancel_after_a_missed_one_is_corrected(self, server, sync):
        server.answer = server.status(Status.Submitted, cancelled=2)
        self.recover(server, sync)

        server.answer = server.status(Status.Cancelled, cancelled=5)
        server.cancel(3)
        assert wait_until(lambda: server.trade.status.cancel_quantity == 5)


@live_sync_only
class TestReportsDuringQuery:
    def test_older_answer_does_not_undo_reports(self, server, sync):
        server.deal("1", quantity=2)
        server.cancel(3)
        server.held = 2
        server.answer = server.status(Status.Submitted)
        server.api.quote.emit(13)
        assert wait_until(lambda: server.api.update_status.call_count == 2)
        assert idle(sync)

        status = server.trade.status
        assert (status.deal_quantity, status.cancel_quantity) == (2, 3)
        assert status.status == Status.Cancelled
        assert [deal.seq for deal in status.deals] == ["1"]

    def test_query_and_reports_each_missing_a_deal_converge(self, server, sync):
        server.deal("2", quantity=2)
        server.held = 5
        answers = [
            server.status(Status.PartFilled, [("1", 3)]),
            server.status(Status.Filled, [("1", 3), ("2", 2)]),
        ]
        quantities = []

        def update_status(*_args, **_kwargs):
            quantities.append(server.trade.status.deal_quantity)
            server.answer = answers[min(len(quantities), 2) - 1]
            server.update_status()

        server.api.update_status.side_effect = update_status
        server.api.quote.emit(13)
        assert wait_until(lambda: len(quantities) == 2)
        assert idle(sync)
        assert quantities[:2] == [2, 5]  # both deals are kept from the first answer
        assert server.trade.status.deal_quantity == 5

    def test_deal_arriving_while_querying_is_kept(self, server, sync):
        def deal_once():
            server.during_query = lambda: None
            server.deal("7", quantity=5)
            server.held = 5

        server.during_query = deal_once
        server.api.quote.emit(13)
        assert wait_until(lambda: server.trade.status.status == Status.Filled)
        assert idle(sync)
        assert server.trade.status.deal_quantity == 5
        assert held(sync) == 5

    def test_deal_during_position_query_discards_the_answer(self, server, sync):
        calls = []

        def positions(**_kwargs):
            calls.append(1)
            answer = server.positions()
            if len(calls) == 1:
                server.deal("1", quantity=2)
                server.held = 2
            return answer

        server.api.list_positions.side_effect = positions
        server.api.quote.emit(13)
        assert wait_until(lambda: len(calls) == 1)
        assert held(sync) == 2  # the stale empty answer was not applied
        assert idle(sync)
        assert held(sync) == 2

    def test_unconfirmed_local_failure_is_corrected(self, server, sync):
        server.trade.status.status = Status.Failed
        server.api.quote.emit(13)
        assert wait_until(lambda: server.trade.status.status == Status.Submitted)


@live_sync_only
class TestRepeatedDisconnection:
    """A real customer case: the connection drops again while a sync is running.

    Shioaji 1.3 delivers session events one at a time on their own thread, so a
    second disconnection stays invisible while the user's event callback runs. A
    query sent then freezes Python for up to 58 seconds.
    """

    @pytest.fixture
    def network(self, server):
        """The connection itself, which may be down before anyone is told."""
        return Network(server)

    def test_event_callback_that_syncs(self, server, network):
        """12, 13, a sync cut off by the next 12, then 13 again."""
        with PositionSync(server.api, timeout=60000) as sync:
            synced = []

            def on_event(_resp_code, event_code, _info, _event):
                if event_code == 13:
                    network.drop_during_query()
                    sync.sync_from_api()
                    synced.append(event_code)

            server.api.quote.set_event_callback(on_event)
            network.emit(12)
            server.answer = server.status(Status.PartFilled, [("1", 3)])
            server.held = 3
            network.emit(13)
            assert wait_until(lambda: network.down)
            assert synced == [13]  # The callback did not wait for any answer.

            server.answer = server.status(Status.Filled, [("1", 3), ("2", 2)])
            server.held = 5
            server.api.quote.set_event_callback(lambda *_args: None)
            network.restore()
            assert wait_until(lambda: held(sync) == 5)
            assert server.trade.status.status == Status.Filled
            assert idle(sync)
        assert network.sent_while_down == 0

    def test_sync_on_another_thread(self, server, network):
        second = SimpleNamespace(**{**vars(server.account), "account_id": "7654321"})
        server.api.list_accounts.return_value = [server.account, second]
        with PositionSync(server.api, timeout=60000) as sync:
            network.drop_during_query()
            worker = threading.Thread(target=sync.sync_from_api)
            worker.start()
            worker.join(2)
            assert not worker.is_alive()
            server.answer = server.status(Status.Filled, [("1", 5)])
            server.held = 5
            network.restore()
            assert wait_until(lambda: held(sync) == 5)
            assert idle(sync)
        assert network.sent_while_down == 0

    def test_slow_callback_hides_a_disconnection(self, server, network):
        """The user's callback does its own work and never touches sj_sync."""
        with PositionSync(server.api) as sync:
            server.api.update_status.reset_mock()
            release = threading.Event()
            server.api.quote.set_event_callback(lambda *_args: release.wait(2))
            network.emit(13)
            time.sleep(0.05)
            network.down = True
            network.emit(12)  # Not delivered while the callback is running.
            time.sleep(0.1)
            sync._recovery.request(ACCOUNT, 0, forced=True)
            time.sleep(0.1)
            server.api.update_status.assert_not_called()
            release.set()
            server.held = 5
            network.restore()
            assert wait_until(lambda: held(sync) == 5)
        assert network.sent_while_down == 0

    @pytest.mark.parametrize("gives_up", [False, True])
    def test_three_futures_buys_filled_while_disconnected(
        self, server, network, gives_up
    ):
        """14 lots were held and 17 after the next login; none may be missing."""
        server.account.account_type = AccountType.Future
        server.held = 14

        def positions(**_kwargs):
            position = Mock(spec=SjFuturePosition)
            position.code = "VFFA7"
            position.direction = Action.Buy
            position.quantity = server.held
            return [position]

        server.api.list_positions.side_effect = network.guard(positions)

        def lots():
            return sync.list_positions(account=server.account)[0].quantity

        sync = PositionSync(server.api, timeout=60000)
        assert lots() == 14
        network.drop()
        network.drop_during_query()
        network.restore()
        network.flush()
        sync.sync_from_api()
        assert wait_until(lambda: network.down)
        network.flush()
        server.held = 17
        server.answer = server.status(Status.PartFilled, [("1", 1), ("2", 2)])
        if gives_up:
            network.emit(1)
            network.flush()
            sync.close()
            network.down = False
            server.api.quote = FakeSession()
            sync = PositionSync(server.api, timeout=60000)
        else:
            network.restore()
        assert wait_until(lambda: lots() == 17)
        assert server.trade.status.deal_quantity == 3
        sync.close()
        assert network.sent_while_down == 0

    def test_event_waiting_behind_a_slow_callback(self, server, network):
        """The callback returns, but event 12 is delivered a little later."""
        with PositionSync(server.api) as sync:

            def on_event(_resp_code, event_code, _info, _event):
                if event_code == 13:
                    sync.sync_from_api()
                    network.drop()
                    time.sleep(0.1)

            server.api.quote.set_event_callback(on_event)
            network.pause = 0.02
            network.emit(13)
            network.flush()
            time.sleep(0.3)
            assert network.sent_while_down == 0
            server.api.quote.set_event_callback(lambda *_args: None)
            server.held = 5
            network.restore()
            assert wait_until(lambda: held(sync) == 5)

    def test_position_timeout_stops_a_manual_sync(self, server, sync):
        second = SimpleNamespace(**{**vars(server.account), "account_id": "7654321"})
        server.api.list_accounts.return_value = [server.account, second]
        server.api.list_positions.side_effect = no_answer()
        sync.sync_from_api()
        assert server.api.update_status.call_count == 1
        assert server.api.list_positions.call_count == 1

    def test_manual_sync_goes_on_without_a_background(self, server, sync):
        """Nothing else would ask for the other accounts."""
        first = SimpleNamespace(**{**vars(server.account), "account_id": "7654321"})
        server.api.list_accounts.return_value = [first, server.account]
        sync._disable_recovery("test")
        server.held = 5

        def query(account, **_kwargs):
            if account is first:
                raise no_answer()
            server.update_status()

        server.api.update_status.side_effect = query
        sync.sync_from_api()
        assert held(sync) == 5

    def test_syncing_one_account_in_a_callback_asks_only_for_it(self, server, sync):
        second = SimpleNamespace(**{**vars(server.account), "account_id": "7654321"})
        server.api.list_accounts.return_value = [server.account, second]
        server.api.quote.set_event_callback(
            lambda *_args: sync.sync_from_api(account=second)
        )
        server.api.quote.emit(0)
        assert wait_until(lambda: server.api.update_status.called)
        assert idle(sync)
        queried = [c.args[0] for c in server.api.update_status.call_args_list]
        assert all(account is second for account in queried)

    def test_syncing_one_account_after_logging_in_again(self, server, sync):
        """Both answers right after event 0 are still behind."""
        second = SimpleNamespace(**{**vars(server.account), "account_id": "7654321"})
        server.api.list_accounts.return_value = [server.account, second]
        server.api.quote.set_event_callback(
            lambda *_args: sync.sync_from_api(account=server.account)
        )
        server.api.quote.emit(12)
        server.api.quote.emit(1)
        server.api.quote.emit(0)
        assert wait_until(lambda: follow_up_planned(sync))
        server.held = 5
        assert wait_until(lambda: held(sync) == 5)
        queried = [c.args[0] for c in server.api.update_status.call_args_list]
        assert all(account is server.account for account in queried)

    @pytest.mark.parametrize("other", [None, "closed out", "not explained"])
    def test_margin_sell_unknown_at_creation(self, server, other):
        """2 margin lots yesterday, 1 sold today, but creation saw no Trades.

        Another stock must not decide whether this one is repaired.
        """
        order = server.trade.order
        order.order_cond, order.action = StockOrderCond.MarginTrading, Action.Sell
        order.quantity = 1
        server.answer = server.status(Status.Filled, [("1", 1)], order_quantity=1)

        def positions(**_kwargs):
            position = Mock(spec=SjStockPosition)
            position.code, position.direction = "2330", Action.Buy
            position.quantity, position.yd_quantity = 1, 2
            position.cond = StockOrderCond.MarginTrading
            if other != "not explained":
                return [position]
            wrong = Mock(spec=SjStockPosition)
            wrong.code, wrong.direction = "2317", Action.Buy
            wrong.quantity = wrong.yd_quantity = 3
            wrong.cond = StockOrderCond.Cash
            return [position, wrong]

        failures = [no_answer(), no_answer()]
        trades = [server.trade]
        server.api.list_trades.side_effect = lambda: list(trades)

        def query(*_args, **_kwargs):
            if failures:
                raise failures.pop()
            server.update_status()
            if other and len(trades) == 1:
                trade = copy.deepcopy(server.trade)
                trade.order.id = trade.status.id = "order-2"
                trade.order.ordno = "B0001"
                trade.order.order_cond = StockOrderCond.Cash
                trade.contract.code = "2317"
                trades.append(trade)

        server.api.list_positions.side_effect = positions
        server.api.update_status.side_effect = query
        with PositionSync(server.api) as sync:
            assert not failures

            def margin():
                rows = sync.list_positions()
                return next(row for row in rows if row.code == "2330")

            assert wait_until(lambda: margin().yd_remaining_quantity == 1)
            assert margin().quantity == 1

    def test_repairing_one_stock_leaves_the_others_alone(self, server, sync):
        """The answer may not know yet what another stock's report did."""
        account = server.account

        def held_lots(code, quantity, yesterday, offset, cond):
            return StockPosition(
                code=code,
                direction=Action.Buy,
                quantity=quantity,
                yd_quantity=yesterday,
                yd_offset_quantity=offset,
                cond=cond,
            )

        margin = ("2330", StockOrderCond.MarginTrading)
        cash = ("2317", StockOrderCond.Cash)
        sync._stock_positions[ACCOUNT] = {
            margin: held_lots("2330", 1, 2, 1, margin[1]),
            cash: held_lots("2317", 1, 2, 0, cash[1]),
        }
        answer = {
            margin: held_lots("2330", 1, 2, 0, margin[1]),
            cash: held_lots("2317", 1, 2, 1, cash[1]),
        }
        sold = SimpleNamespace(
            order=SimpleNamespace(
                action=Action.Sell, account=account, order_cond=StockOrderCond.Cash
            ),
            contract=SimpleNamespace(code="2317"),
            status=server.status(Status.Filled, [("9", 1)]),
        )
        sync._trades = {(ACCOUNT, "order-9"): sold}
        sync._ledgers = {}
        missed = {("2317", True): {("order-9", "9"): -1}}
        # Reported, but not in the list that the answer's offsets came from.
        server.api.list_trades.side_effect = lambda: []
        sync._sum_yd_offsets(server.account)
        assert sync._repair_offsets(account, missed, answer) == set()
        server.api.list_trades.side_effect = lambda: [sold]
        sync._sum_yd_offsets(server.account)
        assert sync._repair_offsets(account, missed, answer) == {("order-9", "9")}
        local = sync._stock_positions[ACCOUNT]
        assert local[margin].yd_offset_quantity == 1
        assert local[cash].yd_offset_quantity == 1
        # Opposite deals that the list lacks must not cancel each other out.
        extra = [copy.deepcopy(sold), copy.deepcopy(sold)]
        extra[0].order.action = Action.Buy
        extra[0].order.account = extra[1].order.account = account
        for number, trade in enumerate(extra):
            sync._trades[ACCOUNT, f"extra-{number}"] = trade
        sync._sum_yd_offsets(server.account)
        assert sync._repair_offsets(account, missed, answer) == set()
        # Without a row it was closed out, or the answer is behind.
        sync._trades = {(ACCOUNT, "order-9"): sold}
        sync._stock_positions[ACCOUNT] = {}
        sync._sum_yd_offsets(server.account)
        assert sync._repair_offsets(account, missed, {}) == set()
        sync._sum_yd_offsets(server.account)
        assert sync._repair_offsets(account, missed, {}, True) == {("order-9", "9")}

    def test_cash_and_margin_of_one_stock_are_repaired_apart(self, server, sync):
        """Cash that was closed out does not hold back the margin lots."""
        account = server.account

        def lots(offset):
            return StockPosition(
                code="2330",
                direction=Action.Buy,
                quantity=2,
                yd_quantity=2,
                yd_offset_quantity=offset,
                cond=StockOrderCond.MarginTrading,
            )

        def sold(number, action, cond):
            order = SimpleNamespace(action=action, account=account, order_cond=cond)
            return SimpleNamespace(
                order=order,
                contract=SimpleNamespace(code="2330"),
                status=server.status(Status.Filled, [(number, 1)]),
            )

        margin = StockOrderCond.MarginTrading
        trades = {
            "1": sold("1", Action.Sell, StockOrderCond.Cash),
            "2": sold("2", Action.Sell, margin),
            "3": sold("3", Action.Buy, margin),
        }
        sync._trades = {(ACCOUNT, number): t for number, t in trades.items()}
        sync._ledgers = {}
        sync._position_deals[ACCOUNT] = {("1", "1")}
        sync._stock_positions[ACCOUNT] = {("2330", margin): lots(0)}
        server.api.list_trades.side_effect = lambda: list(trades.values())
        missed = {("2330", False): {("2", "2"): -1, ("3", "3"): 1}}
        sync._sum_yd_offsets(server.account)
        covered = sync._repair_offsets(account, missed, {("2330", margin): lots(1)})
        assert covered == {("2", "2"), ("3", "3")}
        assert sync._stock_positions[ACCOUNT]["2330", margin].yd_offset_quantity == 1

    def test_missed_futures_deals_that_cancel_out_are_done(self, server, sync):
        """They change no position, so nothing is left to ask for."""
        account = SimpleNamespace(
            **{**vars(server.account), "account_type": AccountType.Future}
        )
        even = {("TXFA7", False): {("1", "1"): 2, ("2", "2"): -2}}
        sync._sum_yd_offsets(server.account)
        assert sync._repair_offsets(account, even, {}) == {("1", "1"), ("2", "2")}
        behind = {("TXFA7", False): {("3", "3"): 1}}
        sync._sum_yd_offsets(server.account)
        assert sync._repair_offsets(account, behind, {}) == set()

    @staticmethod
    def filled(server, number, action, cond):
        """Return the Trade of a filled one-lot order for 2330."""
        status = server.status(Status.Filled, [(number, 1)], order_quantity=1)
        status.id = f"order-{number}"
        status.deals[0].ts = float(number)
        order = SimpleNamespace(
            id=status.id,
            account=server.account,
            ordno=f"A000{number}",
            seqno=f"00000{number}",
            quantity=1,
            price=100.0,
            order_cond=cond,
            order_lot="Common",
            action=action,
        )
        contract = SimpleNamespace(code="2330")
        return SimpleNamespace(order=order, contract=contract, status=status)

    @staticmethod
    def row(quantity, yesterday, cond):
        position = Mock(spec=SjStockPosition)
        position.code, position.cond = "2330", cond
        position.direction = Action.Buy
        position.quantity, position.yd_quantity = quantity, yesterday
        return position

    @pytest.mark.parametrize("to_cash", [True, False])
    def test_changing_margin_to_cash_never_shows_a_wrong_total(self, server, to_cash):
        """The Trades may show only one of the two deals while positions show both."""
        cash, margin = StockOrderCond.Cash, StockOrderCond.MarginTrading
        before, after = (margin, cash) if to_cash else (cash, margin)
        first, second = (before, Action.Sell), (after, Action.Buy)
        if not to_cash:
            first, second = second, first
        trades, rows, totals = [], [self.row(1, 1, before)], []
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)

        def query(*_args, **_kwargs):
            if server.api.update_status.call_count == 2:
                trades.append(self.filled(server, "1", first[1], first[0]))
            if server.api.update_status.call_count == 3:
                trades.append(self.filled(server, "2", second[1], second[0]))

        server.api.update_status.side_effect = query
        with PositionSync(server.api) as sync:
            server.api.quote.emit(12)
            rows[:] = [self.row(1, 0, after)]
            server.api.quote.emit(13)

            def done():
                held = sync.list_positions()
                totals.append(sum(p.quantity for p in held))
                return [p.cond for p in held] == [after]

            assert wait_until(done)
            assert set(totals) == {1}

    @pytest.mark.parametrize(
        "yesterday, sold_first, buys, lagging, shown",
        [
            # Positions show one half of a change between margin and cash.
            ({"margin": 1}, False, "cash", "cash", {1}),
            ({"cash": 1}, False, "margin", "cash", {1}),
            # The cash lots were sold before, and are bought back while down.
            ({"cash": 1, "margin": 1}, True, "cash", "cash", {1}),
        ],
    )
    def test_positions_behind_the_trades(
        self, server, yesterday, sold_first, buys, lagging, shown
    ):
        conds = {
            "cash": StockOrderCond.Cash,
            "margin": StockOrderCond.MarginTrading,
        }
        sells = "margin" if buys == "cash" else "cash"
        rows = {name: self.row(1, 1, conds[name]) for name in yesterday}
        trades, totals = [], []
        if sold_first:
            trades.append(self.filled(server, "1", Action.Sell, conds["cash"]))
            del rows["cash"]
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows.values())
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api) as sync:
            server.api.quote.emit(12)
            trades.append(self.filled(server, "2", Action.Sell, conds[sells]))
            trades.append(self.filled(server, "3", Action.Buy, conds[buys]))
            done = {buys: self.row(1, 0, conds[buys])}
            half = dict(rows)
            if lagging == buys:
                half.pop(sells)  # Only the sell shows.
            else:
                half.update(done)  # Only the buy shows.
            rows.clear()
            rows.update(half)
            server.api.quote.emit(13)

            def total():
                totals.append(sum(p.quantity for p in sync.list_positions()))
                return server.api.list_positions.call_count

            assert wait_until(lambda: total() >= 2)
            rows.clear()
            rows.update(done)
            assert wait_until(
                lambda: total()
                and [p.cond for p in sync.list_positions()] == [conds[buys]]
            )
            assert set(totals) == shown

    def test_buys_of_the_same_stock_need_not_wait(self, server):
        cash, margin = StockOrderCond.Cash, StockOrderCond.MarginTrading
        trades, rows = [], []
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api) as sync:
            seen = []
            replace = sync._replace_positions

            def record(*args):
                replace(*args)
                seen.append([p.cond for p in args[1].values()])

            sync._replace_positions = record
            server.api.quote.emit(12)
            trades.append(self.filled(server, "1", Action.Buy, margin))
            rows += [self.row(1, 0, cash), self.row(1, 0, margin)]
            server.api.quote.emit(13)
            assert wait_until(lambda: seen)
            assert seen[0] == [margin]

    def test_margin_offset_is_right_together_with_missed_cash(self, server):
        cash, margin = StockOrderCond.Cash, StockOrderCond.MarginTrading
        trades, rows = [], [self.row(2, 2, margin)]
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api) as sync:
            server.api.quote.emit(12)
            trades += [
                self.filled(server, "1", Action.Sell, margin),
                self.filled(server, "2", Action.Buy, margin),
                self.filled(server, "3", Action.Buy, cash),
            ]
            rows.append(self.row(1, 0, cash))
            seen = []
            replace = sync._replace_positions

            def record(*args):
                replace(*args)
                seen.append({p.cond: p.yd_offset_quantity for p in args[1].values()})

            sync._replace_positions = record
            server.api.quote.emit(13)
            assert wait_until(lambda: len(seen) >= 2)
            assert server.api.list_positions.call_count == 2  # The first answer.
            assert seen[1] == {margin: 1, cash: 0}

    def test_futures_order_with_a_stock_condition(self, server):
        """Shioaji's generic Order says Cash for futures too."""
        server.account.account_type = AccountType.Future
        account = server.account
        with PositionSync(server.api) as sync:
            sync._trades = {
                (ACCOUNT, "order-1"): self.filled(
                    server, "1", Action.Buy, StockOrderCond.Cash
                )
            }
            sync._ledger((ACCOUNT, "order-1"), sync._trades[ACCOUNT, "order-1"])
            missed = sync._missed_deals(account, {("order-1", "1")})
            assert missed == {("2330", False): {("order-1", "1"): 1}}
            position = SimpleNamespace(code="2330", direction=Action.Buy, quantity=1)
            assert sync._explained(account, missed, {"2330": position}) == set(missed)

    @pytest.mark.parametrize("mixed", [False, True])
    @pytest.mark.parametrize("seed", [0, 1, 2, 3, 4, 125])
    def test_random_stocks_and_disconnections(self, server, network, seed, mixed):
        """Three stocks, every order condition, and reports lost at random.

        Deals also arrive while a query is running, so its answer lacks them. When
        mixed, every stock may be held in cash and on margin at once.
        """
        cash, margin, short = (
            StockOrderCond.Cash,
            StockOrderCond.MarginTrading,
            StockOrderCond.ShortSelling,
        )
        generator = random.Random(seed)
        codes = ("2330", "2317", "2303")
        kinds = [(cash, margin, short)] if mixed else [(cash,), (margin, short)]
        yesterday = {
            (code, cond): generator.randint(0, 3)
            for code in codes
            for cond in generator.choice(kinds)
        }
        new = dict.fromkeys(yesterday, 0)
        old = dict(yesterday)
        listed, answers = [], []
        slow = random.Random(seed)

        def positions(**_kwargs):
            result = []
            time.sleep(slow.choice([0, 0, 0.02]))
            for (code, cond), before in yesterday.items():
                quantity = old[code, cond] + new[code, cond]
                if quantity:
                    position = Mock(spec=SjStockPosition)
                    position.code, position.cond = code, cond
                    position.direction = Action.Sell if cond == short else Action.Buy
                    position.quantity, position.yd_quantity = quantity, before
                    result.append(position)
            return result

        def query(*_args, **_kwargs):
            snapshot = list(answers)
            time.sleep(slow.choice([0, 0, 0.02, 0.05]))
            listed.extend(t for t, _status in snapshot if t not in listed)
            for trade, status in snapshot:
                trade.status = SimpleNamespace(**vars(status))

        def deal(number):
            code, cond = generator.choice(list(new))
            key, quantity = (code, cond), generator.randint(1, 3)
            opens = generator.random() < 0.6
            if opens:
                other = (code, {margin: short, short: margin}.get(cond))
                offset = min(quantity, new.get(other, 0))
                if offset:
                    new[other] -= offset
                new[key] += quantity - offset
            else:
                if cond == cash:
                    quantity = min(quantity, old[key] + new[key])
                    today = min(quantity, new[key])
                    new[key] -= today
                    old[key] -= quantity - today
                else:
                    quantity = min(quantity, old[key])
                    old[key] -= quantity
            if not quantity:
                return
            action = Action.Buy if opens != (cond == short) else Action.Sell
            order_id = f"order-{number}"
            status = server.status(
                Status.Filled, [(f"{number}", quantity)], order_quantity=quantity
            )
            status.id = order_id
            status.deals[0].ts = float(number)
            trade = SimpleNamespace(
                order=SimpleNamespace(
                    id=order_id,
                    account=server.account,
                    ordno=f"A{number:04}",
                    quantity=quantity,
                    price=100.0,
                    order_cond=cond,
                    order_lot="Common",
                    action=action,
                ),
                contract=SimpleNamespace(code=code),
                status=server.status(Status.Submitted, order_quantity=quantity),
            )
            trade.status.id = order_id
            answers.append((trade, status))
            if generator.random() < 0.7:
                listed.append(trade)  # Placed by this program.
            if not network.down:
                server.report(
                    OrderState.StockDeal,
                    {
                        "trade_id": order_id,
                        "seqno": f"{number:06}",
                        "ordno": f"A{number:04}000",
                        "exchange_seq": f"{number}",
                        "broker_id": "9100",
                        "account_id": "1234567",
                        "action": action.value,
                        "code": code,
                        "order_cond": cond.value,
                        "order_lot": "Common",
                        "price": 100.0,
                        "quantity": quantity,
                        "ts": float(number),
                    },
                )

        def state(sync):
            return {
                (p.code, p.cond, p.direction, p.quantity, p.yd_remaining_quantity)
                for p in sync.list_positions()
                if p.quantity
            }

        failures = generator.choice([0, 0, 1, 2])

        def failing(*args, **kwargs):
            nonlocal failures
            if failures:
                failures -= 1
                raise no_answer()
            query(*args, **kwargs)

        server.api.update_status.side_effect = network.guard(failing)
        server.api.list_positions.side_effect = network.guard(positions)
        server.api.list_trades.side_effect = lambda: list(listed)
        for number in range(1, generator.randint(1, 5)):
            network.down = True  # Before this program started.
            deal(number)
        network.down = False
        number = 10
        with PositionSync(server.api) as sync:
            for _ in range(generator.randint(1, 4)):
                for _ in range(generator.randint(0, 3)):
                    deal(number := number + 1)
                    time.sleep(generator.choice([0, 0, 0.03]))
                network.drop()
                time.sleep(generator.choice([0, 0.03]))
                for _ in range(generator.randint(0, 4)):
                    deal(number := number + 1)
                network.restore()
                time.sleep(generator.choice([0, 0.03, 0.2]))
            network.flush()
            expected = {
                (code, cond, Action.Sell if cond == short else Action.Buy, held, left)
                for (code, cond), left in old.items()
                if (held := left + new[code, cond])
            }
            assert wait_until(lambda: state(sync) == expected, 4), (
                state(sync) ^ expected
            )
            assert idle(sync)
            assert state(sync) == expected
            for trade, status in answers:
                assert trade.status.deal_quantity == status.deal_quantity

    def test_many_short_disconnections(self, server, network):
        with PositionSync(server.api) as sync:
            for quantity in range(1, 21):
                network.drop()
                time.sleep(0.005)
                server.answer = server.status(
                    Status.PartFilled, [("1", quantity)], order_quantity=20
                )
                server.held = quantity
                network.restore()
                time.sleep(0.01 * (quantity % 3))
            assert wait_until(lambda: held(sync) == 20)
            assert server.trade.status.deal_quantity == 20
            assert idle(sync)
        assert network.sent_while_down == 0

    @pytest.mark.parametrize("new_api", [False, True])
    def test_giving_up_and_logging_in_again(self, server, network, new_api):
        sync = PositionSync(server.api)
        network.drop()
        network.emit(1)
        server.answer = server.status(Status.Filled, [("1", 5)])
        server.held = 5
        network.flush()
        sync.sync_from_api()
        assert held(sync) == 0
        network.down = False
        if new_api:
            sync.close()
            server.trade = SimpleNamespace(
                **{**vars(server.trade), "status": server.status(Status.Submitted)}
            )
            server.api.quote = FakeSession()
            sync = PositionSync(server.api)
        else:
            network.emit(0)
            network.flush()
            sync.sync_from_api()
        assert held(sync) == 5
        assert server.trade.status.status == Status.Filled
        sync.close()
        assert network.sent_while_down == 0

    def test_first_timeout_stops_a_manual_sync(self, server, sync):
        second = SimpleNamespace(**{**vars(server.account), "account_id": "7654321"})
        server.api.list_accounts.return_value = [server.account, second]
        server.deal("1", quantity=2)
        server.api.update_status.side_effect = no_answer()
        sync.sync_from_api()
        assert server.api.update_status.call_count == 1
        server.api.list_positions.assert_not_called()
        assert held(sync) == 2

        server.api.update_status.side_effect = server.update_status
        server.answer = server.status(Status.Filled, [("1", 2), ("2", 3)])
        server.held = 5
        assert wait_until(lambda: held(sync) == 5)  # Without another call.
        queried = [c.args[0] for c in server.api.update_status.call_args_list]
        assert second in queried

    def test_other_errors_do_not_stop_a_manual_sync(self, server, sync):
        second = SimpleNamespace(**{**vars(server.account), "account_id": "7654321"})
        server.api.list_accounts.return_value = [second, server.account]
        server.held = 5

        def refuse(account, **_kwargs):
            if account is second:
                raise RuntimeError("not permitted")
            server.update_status()

        server.api.update_status.side_effect = refuse
        sync.sync_from_api()
        assert held(sync) == 5

    def test_recovery_does_not_wait_out_a_long_timeout(self, server):
        with PositionSync(server.api, timeout=60000) as sync:
            server.api.update_status.reset_mock()
            failures = [no_answer()] * 5

            def flaky(*_args, **_kwargs):
                if failures:
                    raise failures.pop()
                server.update_status()

            server.api.update_status.side_effect = flaky
            server.api.quote.emit(13)
            assert wait_until(lambda: server.api.update_status.call_count >= 7)
            calls = server.api.update_status.call_args_list[:7]
            assert [call.kwargs["timeout"] for call in calls] == [
                *(5000, 10000, 20000, 40000, 60000, 60000),
                5000,
            ]
            assert idle(sync)

    def test_no_answer_while_sync_is_created(self, server):
        server.held = 5
        failures = [no_answer()]

        def positions(**_kwargs):
            if failures:
                raise failures.pop()
            return server.positions()

        server.api.list_positions.side_effect = positions
        with PositionSync(server.api) as sync:
            assert held(sync) == 0
            assert wait_until(lambda: held(sync) == 5)


@live_sync_only
class TestNeverQueriesWhileDisconnected:
    def test_connection_lost_right_before_the_position_query(self, server, sync):
        known_deals = sync._known_deals

        def lose_connection(account_key):
            server.api.quote.emit(12)
            return known_deals(account_key)

        sync._known_deals = lose_connection
        server.api.quote.emit(13)
        assert wait_until(lambda: server.api.update_status.called)
        time.sleep(0.1)
        server.api.list_positions.assert_not_called()

    def test_smart_sync_returns_local_positions(self, server):
        server.held = 2
        with PositionSync(server.api, sync_threshold=1) as sync:
            server.api.list_positions.reset_mock()
            server.api.quote.emit(12)
            assert held(sync) == 2
            server.api.list_positions.assert_not_called()

    def test_smart_sync_checks_right_before_the_request(self, server):
        with PositionSync(server.api, sync_threshold=1) as sync:
            server.api.list_positions.reset_mock()
            version = sync._position_version

            def lose_connection(account_key):
                server.api.quote.emit(12)
                return version(account_key)

            sync._position_version = lose_connection
            sync.list_positions()
            server.api.list_positions.assert_not_called()

    def test_connection_lost_between_two_accounts_at_creation(self, server):
        server.api.futopt_account = SimpleNamespace(
            **{**vars(server.account), "account_id": "7654321"}
        )
        server.during_query = lambda: server.api.quote.emit(12)
        with PositionSync(server.api):
            assert server.api.update_status.call_count == 1

    def test_manual_sync_waits_for_the_connection(self, server, sync):
        server.api.quote.emit(12)
        server.answer = server.status(Status.Filled, [("1", 5)])
        server.held = 5
        sync.sync_from_api()
        server.api.update_status.assert_not_called()
        server.api.list_positions.assert_not_called()
        server.api.quote.emit(13)
        assert wait_until(lambda: held(sync) == 5)

    def test_connection_lost_during_creation(self, server):
        server.during_query = lambda: server.api.quote.emit(12)
        server.held = 5
        with PositionSync(server.api) as sync:
            server.api.list_positions.assert_not_called()
            server.during_query = lambda: None
            server.api.quote.emit(13)
            assert wait_until(lambda: held(sync) == 5)

    def test_answer_from_a_lost_connection_is_not_applied(self, server, sync):
        server.deal("1", quantity=2)
        server.answer = server.status(Status.PartFilled, [("1", 2)])

        def positions(**_kwargs):
            server.api.quote.emit(12)
            return []

        server.api.list_positions.side_effect = positions
        server.api.quote.emit(13)
        assert wait_until(lambda: server.api.list_positions.called)
        time.sleep(0.05)
        assert held(sync) == 2


@live_sync_only
class TestLedger:
    def test_query_replacing_status_during_projection(self, server, sync):
        """The SDK swaps trade.status between the writes of one projection."""
        write = TradeLedger._write_status
        swapped = []

        def swap_midway(ledger, trade, status, reported):
            write(ledger, trade, status, reported)
            if not swapped:
                swapped.append(1)
                trade.status = server.status(Status.PartFilled, [("1", 1)])

        with patch.object(TradeLedger, "_write_status", swap_midway):
            server.deal("1")
        assert server.trade.status.deal_quantity == 1
        assert len(server.trade.status.deals) == 1

    def test_failed_merge_restores_reported_state(self, server, sync):
        server.deal("1", quantity=2)
        trades = server.api.list_trades.side_effect
        failures = [RuntimeError("list"), RuntimeError("list")]
        seen = []

        def flaky():
            if failures:
                raise failures.pop()
            seen.append(server.trade.status.deal_quantity)
            return trades()

        server.held = 2
        sync._query_trades(server.account)
        server.api.list_trades.side_effect = flaky
        assert sync._query_trades(server.account) is None
        assert server.trade.status.deal_quantity == 2

    def test_stale_answer_does_not_reopen_a_filled_order(self, server, sync):
        server.answer = server.status(Status.Filled, [("1", 5)])
        assert sync._query_trades(server.account) is False
        server.answer = server.status(Status.Submitted)
        assert sync._query_trades(server.account) is True
        assert server.trade.status.status == Status.Filled
        assert server.trade.status.deal_quantity == 5

    def test_stale_answer_keeps_a_modified_price(self, server, sync):
        self.change_price(server, 101)
        assert server.trade.status.modified_price == 101
        sync._query_trades(server.account)
        assert server.trade.status.modified_price == 101
        # A price changed while disconnected is newer than the last report.
        server.answer.modified_price = 102
        sync._query_trades(server.account)
        assert server.trade.status.modified_price == 102

    def test_old_answer_does_not_bring_back_an_earlier_price(
        self, server, sync, monkeypatch
    ):
        self.change_price(server, 101)
        self.change_price(server, 102, ts=4.0)
        server.answer.modified_price = 101
        assert sync._query_trades(server.account) is True
        assert server.trade.status.modified_price == 102
        # Later the same answer means that a change back was missed.
        monkeypatch.setattr(ledger_module, "PRICE_SETTLE_SECONDS", 0)
        sync._query_trades(server.account)
        assert server.trade.status.modified_price == 101

    def test_late_reduction_still_counts(self, server, sync):
        self.change_price(server, 101)
        server.cancel(2, op_type="UpdateQty", ts=2.5)
        status = server.trade.status
        assert (status.cancel_quantity, status.modified_price) == (2, 101)
        server.deal("1", quantity=3)
        assert server.trade.status.status == Status.Filled

    @staticmethod
    def change_price(server, price, ts=3.0):
        server.report(
            OrderState.StockOrder,
            {
                "operation": {"op_type": "UpdatePrice", "op_code": "00", "op_msg": ""},
                "order": {
                    "id": "order-1",
                    "account": {"broker_id": "9100", "account_id": "1234567"},
                },
                "status": {"exchange_ts": ts, "modified_price": price},
                "contract": {"security_type": "STK", "code": "2330"},
            },
        )

    def test_newer_price_survives_a_later_deal(self, server, sync):
        self.change_price(server, 101)
        server.answer.modified_price = 102
        sync._query_trades(server.account)
        server.deal("1")
        assert server.trade.status.modified_price == 102

    def test_direct_query_with_an_old_answer_is_repaired(self, server, sync):
        server.deal("1", quantity=2)
        server.api.update_status(server.account)
        assert server.trade.status.deal_quantity == 0
        assert sync.list_trades()[0].status.deal_quantity == 2

    def test_old_answer_does_not_undo_a_confirmed_reduction(self, server, sync):
        server.answer = server.status(Status.Filled, [("1", 3)], cancelled=2)
        sync._query_trades(server.account)
        server.answer = server.status(Status.Submitted)
        sync._query_trades(server.account)
        status = server.trade.status
        assert (status.deal_quantity, status.cancel_quantity) == (3, 2)
        assert status.status == Status.Filled

    def test_second_reduction_is_asked_for_until_it_shows(self, server, sync):
        server.answer = server.status(Status.Submitted, cancelled=2)
        sync._query_trades(server.account)
        calls = server.api.update_status.call_count
        server.cancel(1, op_type="UpdateQty", ts=time.time() + 60)
        assert wait_until(lambda: server.api.update_status.call_count >= calls + 2)
        server.answer = server.status(Status.Submitted, cancelled=3)
        assert wait_until(lambda: server.trade.status.cancel_quantity == 3)

    def test_cancel_after_a_missed_deal_shows_what_was_cancelled(self, server, sync):
        server.cancel(3)
        assert server.trade.status.cancel_quantity == 3
        server.answer = server.status(Status.Cancelled, [("1", 2)], cancelled=3)
        assert wait_until(lambda: server.trade.status.deal_quantity == 2)

    def test_malformed_deal_does_not_raise(self, server, sync):
        seen = []
        sync.set_order_callback(lambda state, data: seen.append(data))
        with patch.object(sync, "_project_deal_event", side_effect=KeyError("ts")):
            server.deal("1")
        assert len(seen) == 1
        assert held(sync) == 1

    def test_reduction_report_after_manual_sync_counts_once(self, server, sync):
        server.answer = server.status(Status.Submitted, cancelled=2)
        sync.sync_from_api()
        server.cancel(2, op_type="UpdateQty")
        assert server.trade.status.cancel_quantity == 2

    @pytest.mark.parametrize("asked_by", ["user", "recovery"])
    @pytest.mark.parametrize(
        "op_type, quantity, status",
        [("UpdateQty", 2, "Submitted"), ("Cancel", 5, "Cancelled")],
    )
    @pytest.mark.parametrize("fraction", [0.0, 0.001, 0.999])
    def test_answer_before_the_report_of_the_same_second(
        self, server, sync, asked_by, op_type, quantity, status, fraction
    ):
        """Stock queries only have seconds while reports have milliseconds."""
        status = getattr(Status, status)
        second = float(int(time.time()))
        server.answer = server.status(status, cancelled=quantity)
        server.answer.modified_ts = second
        if asked_by == "user":
            server.api.update_status(server.account)
        else:
            sync._query_trades(server.account)

        server.cancel(quantity, op_type=op_type, ts=second + fraction)
        assert server.trade.status.cancel_quantity == quantity
        assert server.trade.status.status == status

    def test_order_still_open_after_a_reduction_is_not_filled(self, server, sync):
        """Five ordered, two cancelled, two filled: one is still working."""
        server.answer = server.status(Status.PartFilled, [("1", 2)], cancelled=2)
        sync._query_trades(server.account)
        server.cancel(2, op_type="UpdateQty", ts=time.time())
        server.deal("1", quantity=2)
        assert server.trade.status.status == Status.PartFilled
        server.answer = server.status(
            Status.Filled, [("1", 2), ("2", 1)], cancelled=2, order_quantity=3
        )
        sync._query_trades(server.account)
        status = server.trade.status
        assert (status.deal_quantity, status.cancel_quantity) == (3, 2)
        assert status.status == Status.Filled

    @pytest.mark.parametrize("reported", [1, 2, 3])
    def test_reported_order_quantity_does_not_decide_filled(
        self, server, sync, reported
    ):
        """It is what remains for stocks, but what was reduced for futures."""
        server.deal("1", quantity=2)
        server.cancel(2, op_type="UpdateQty", order_quantity=reported)
        assert server.trade.status.status == Status.PartFilled
        server.deal("2")
        assert server.trade.status.status == Status.Filled

    def test_filled_concluded_from_a_wrong_quantity_is_corrected(self, server, sync):
        server.trade.order.quantity = 2
        sync._ledgers.clear()
        server.deal("1", quantity=2)
        assert server.trade.status.status == Status.Filled
        server.answer = server.status(Status.PartFilled, [("1", 2)])
        sync._query_trades(server.account)
        assert server.trade.status.status == Status.PartFilled

    def test_cancel_in_flight_while_sync_is_created(self, server):
        server.trade.status = server.status(Status.Submitted, cancelled=2)
        server.answer = server.status(Status.Submitted, cancelled=2)
        now = time.time()
        with PositionSync(server.api):
            server.cancel(2, op_type="UpdateQty", ts=now - 0.5)
            assert server.trade.status.cancel_quantity == 2
            server.cancel(1, op_type="UpdateQty", ts=now + 60)
            server.answer = server.status(Status.Submitted, cancelled=3)
            assert server.trade.status.cancel_quantity == 3

    def test_cancel_total_is_asked_for_until_it_adds_up(self, server, sync):
        server.answer = server.status(Status.Submitted, cancelled=2)
        sync._query_trades(server.account)
        server.cancel(3)
        calls = server.api.update_status.call_count
        assert wait_until(lambda: server.api.update_status.call_count >= calls + 2)
        server.answer = server.status(Status.Cancelled, cancelled=5)
        assert wait_until(lambda: server.trade.status.cancel_quantity == 5)

    def test_every_object_for_an_order_stays_up_to_date(self, server, sync):
        server.trade.order.ordno = "A0001"
        first = server.trade
        for quantity in (1, 3, 5):
            server.trade = SimpleNamespace(**vars(server.trade))
            server.answer = server.status(Status.PartFilled, [("1", quantity)])
            server.answer.deals[0].quantity = quantity
            sync._query_trades(server.account)
            assert first.status.deal_quantity == quantity

    def test_padded_and_plain_sequence_count_once(self, server, sync):
        server.deal("1")
        server.deal("000001")
        assert server.trade.status.deal_quantity == 1
        assert held(sync) == 1

    def test_deal_without_order_id_reaches_the_user(self, server, sync):
        seen = []
        sync.set_order_callback(lambda state, data: seen.append(data))
        data = {
            "exchange_seq": "1",
            "broker_id": "9100",
            "account_id": "1234567",
            "action": "Buy",
            "code": "2330",
            "quantity": 1,
        }
        server.report(OrderState.StockDeal, data)
        assert seen == [data]
        assert held(sync) == 1

    def test_retained_report_notifies_the_user_once(self, server, sync):
        seen = []
        trade = sync._trades.pop((ACCOUNT, "order-1"))
        server.api.list_trades.side_effect = lambda: []
        server.cancel(5)
        sync.set_order_callback(lambda state, data: seen.append(data))
        sync._trades[(ACCOUNT, "order-1")] = trade
        threads = [threading.Thread(target=sync.list_trades) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(seen) == 1


@live_sync_only
class TestPositionConfirmation:
    def test_lagging_answer_does_not_clear_a_known_position(self, server, sync):
        server.deal("1", quantity=2)
        server.answer = server.status(Status.PartFilled, [("1", 2)])
        time.sleep(0.06)
        result = sync._recover_positions(server.account, ACCOUNT, False)
        assert result is RecoveryResult.RECHECK
        assert held(sync) == 2
        server.held = 2
        result = sync._recover_positions(server.account, ACCOUNT, False)
        assert result is RecoveryResult.DONE
        assert held(sync) == 2

    def test_deal_already_in_the_first_positions_is_corrected(self, server):
        server.held = 2
        with PositionSync(server.api) as sync:
            server.answer = server.status(Status.PartFilled, [("1", 2)])
            server.deal("1", quantity=2)
            assert wait_until(lambda: held(sync) == 2)

    def test_position_answer_ahead_of_the_deal_report(self, server, sync):
        server.held = 1
        sync._recover_positions(server.account, ACCOUNT, False)
        server.deal("1")
        assert held(sync) == 1

    def test_unexplained_answer_is_believed_the_second_time(self, server, sync):
        server.held = 3
        sync._recover_positions(server.account, ACCOUNT, False)
        assert held(sync) == 0
        sync._recover_positions(server.account, ACCOUNT, False)
        assert held(sync) == 3
        # A report for a deal that was already in it is corrected again.
        server.deal("1", quantity=3)
        assert wait_until(lambda: held(sync) == 3)

    def test_old_answers_right_after_a_deal_are_not_believed(
        self, server, sync, monkeypatch
    ):
        monkeypatch.setattr(position_sync_module, "POSITION_SETTLE_SECONDS", 60)
        server.deal("1", quantity=2)
        time.sleep(0.06)
        for final in (False, False, True):
            sync._recover_positions(server.account, ACCOUNT, final)
            assert held(sync) == 2

    def test_last_answer_is_not_believed_unless_repeated(self, server, sync):
        for quantity in (1, 2, 3):
            server.held = quantity
            sync._recover_positions(server.account, ACCOUNT, quantity == 3)
        assert held(sync) == 0

    def test_partly_updated_answer_is_not_applied(self, server, sync):
        """Reported 2, missed 1 more, and the positions only show 1."""
        server.deal("1", quantity=2)
        server.answer = server.status(Status.PartFilled, [("1", 2), ("2", 1)])
        sync._query_trades(server.account)
        time.sleep(0.06)
        server.held = 1
        sync._recover_positions(server.account, ACCOUNT, False)
        assert held(sync) == 2
        server.held = 3
        sync._recover_positions(server.account, ACCOUNT, False)
        assert held(sync) == 3

    def test_constant_trading_does_not_block_recovery(self, server, sync, monkeypatch):
        monkeypatch.setattr(position_sync_module, "POSITION_QUIET_SECONDS", 60)
        monkeypatch.setattr(position_sync_module, "POSITION_WAIT_SECONDS", 0.1)
        server.deal("1")
        server.answer = server.status(Status.PartFilled, [("1", 1), ("2", 1)])
        server.held = 2
        server.api.quote.emit(13)
        assert wait_until(lambda: held(sync) == 2)

    def test_gap_is_asked_for_until_the_server_shows_it(self, server, sync):
        server.deal("1", event_seq=1)
        server.answer = server.status(Status.PartFilled, [("1", 1), ("3", 1)])
        server.held = 2
        server.deal("3", event_seq=3)
        assert wait_until(lambda: server.api.update_status.call_count >= 2)
        server.answer = server.status(Status.PartFilled, [("1", 1), ("2", 1), ("3", 1)])
        server.held = 3
        assert wait_until(lambda: held(sync) == 3)
        assert idle(sync)
        assert not sync._report_sequences.missing(ACCOUNT)

    def test_manual_sync_keeps_a_deal_that_arrives_meanwhile(self, server, sync):
        def deal_once():
            server.during_query = lambda: None
            server.deal("1", quantity=2)

        server.during_query = deal_once
        server.held = 2
        sync.sync_from_api()
        assert server.trade.status.deal_quantity == 2
        assert held(sync) == 2

    def test_manual_sync_keeps_a_deal_during_the_position_query(self, server, sync):
        def positions(**_kwargs):
            answer = server.positions()
            if not server.held:
                server.held = 2
                server.deal("1", quantity=2)
            return answer

        server.api.list_positions.side_effect = positions
        sync.sync_from_api()
        assert held(sync) == 2

    def test_outdated_smart_sync_answer_is_discarded(self, server):
        with PositionSync(server.api, sync_threshold=1) as sync:
            version = sync._position_version(ACCOUNT)
            server.held = 2
            sync._sync_account_positions(server.account, refresh_trades=False)
            sync._replace_if_current(server.account, [], version)
            assert sum(p.quantity for p in sync._get_local_positions()) == 2

    def test_manual_sync_queries_every_signed_account(self, server, sync):
        second = SimpleNamespace(**{**vars(server.account), "account_id": "7654321"})
        server.api.list_accounts.return_value = [server.account, second]
        sync.sync_from_api()
        queried = [c.args[0] for c in server.api.update_status.call_args_list]
        assert queried == [server.account, second]

    @pytest.mark.parametrize(
        "rows, offset",
        [
            ([("Sell", 2, "Cancelled", "Common")], 2),
            ([("Buy", 2, "Filled", "Common"), ("Sell", 2, "Filled", "Common")], 0),
            ([("Sell", 2, "Filled", "Common"), ("Buy", 2, "Filled", "Common")], 2),
            # Yesterday's lots cannot be used up twice.
            ([("Sell", 3, "Filled", "Common"), ("Buy", 3, "Filled", "Common")], 2),
            (
                [("Buy", 1, "Filled", "Common")]
                + [("Sell", 1, "Filled", "Common")] * 2,
                1,
            ),
            ([("Sell", 100, "Filled", "IntradayOdd")], 0),
            ([("Sell", 500, "Filled", "IntradayOdd")] * 2, 1),
        ],
    )
    def test_yesterday_offset(self, server, sync, rows, offset):
        trades = []
        for ts, (action, quantity, status, lot) in enumerate(rows):
            deal = Deal(seq=str(ts), price=1.0, quantity=quantity, ts=float(ts))
            trades.append(
                SimpleNamespace(
                    order=SimpleNamespace(
                        account=server.account,
                        action=getattr(Action, action),
                        order_cond=StockOrderCond.Cash,
                        order_lot=lot,
                    ),
                    contract=SimpleNamespace(code="2330"),
                    status=SimpleNamespace(
                        status=getattr(Status, status),
                        deal_quantity=quantity,
                        deals=[deal],
                    ),
                )
            )
        server.api.list_trades.side_effect = lambda: trades
        cash = StockOrderCond.Cash
        used = sync._calculate_yd_offset_for_position(
            "2330", cash, Action.Buy, 2, sync._sum_yd_offsets(server.account)
        )
        assert used == offset

    def test_deals_of_yesterday_do_not_count_today(self, server, monkeypatch):
        """Shioaji keeps old Trades while a program runs overnight."""
        make, margin = TestRepeatedDisconnection, StockOrderCond.MarginTrading
        old = make.filled(server, "1", Action.Sell, margin)
        old.status.deals[0].ts = time.time() - 86400
        new = make.filled(server, "2", Action.Sell, margin)
        new.status.deals[0].ts = time.time()
        rows = [make.row(2, 2, margin)]
        trades = [old]
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None

        def left(sync):
            return [
                (p.quantity, p.yd_remaining_quantity) for p in sync.list_positions()
            ]

        with PositionSync(server.api) as sync:
            assert left(sync) == [(2, 2)]
            server.api.quote.emit(12)
            trades.append(new)
            rows[:] = [make.row(1, 2, margin)]
            server.api.quote.emit(13)
            assert wait_until(lambda: left(sync) == [(1, 1)])
            assert wait_until(lambda: idle(sync))
            assert left(sync) == [(1, 1)]

    @pytest.mark.parametrize("same_stock", [False, True])
    def test_deals_going_on_do_not_keep_a_wrong_position(
        self, server, sync, monkeypatch, same_stock
    ):
        """Only deals of the same stock put an answer in doubt, and only for a while."""
        monkeypatch.setattr(position_sync_module, "POSITION_SETTLE_SECONDS", 0.3)
        monkeypatch.setattr(position_sync_module, "POSITION_WAIT_SECONDS", 0.05)
        server.held = 3
        sync._suspect_positions.add(ACCOUNT)
        sync._recovery.request(ACCOUNT, 0, forced=True)
        code = "2330" if same_stock else "2317"
        for number in range(1, 13):  # Longer than all rechecks take.
            server.report(
                OrderState.StockDeal,
                {
                    "trade_id": f"x-{number}",
                    "seqno": f"{number:06}",
                    "ordno": f"B{number:04}000",
                    "exchange_seq": str(number),
                    "broker_id": "9100",
                    "account_id": "1234567",
                    "action": "Buy",
                    "code": code,
                    "order_cond": "Cash",
                    "order_lot": "Common",
                    "price": 100.0,
                    "quantity": 1,
                    "ts": time.time(),
                },
            )
            server.held += same_stock
            time.sleep(0.1)
        lots = {p.code: p.quantity for p in sync.list_positions()}
        if not same_stock:
            assert lots["2330"] == 3
        assert wait_until(lambda: held(sync) == server.held)

    def test_deals_that_stop_while_waiting(self, server, sync, monkeypatch):
        """The first answer after the last deal is new, so it is asked for again."""
        monkeypatch.setattr(recovery_module, "WAIT_SECONDS", (0.2,))
        monkeypatch.setattr(position_sync_module, "POSITION_SETTLE_SECONDS", 0.1)
        server.held = 3
        sync._suspect_positions.add(ACCOUNT)
        sync._last_code_deal[ACCOUNT] = {"2330": time.monotonic() + 0.4}
        sync._recovery.request(ACCOUNT, 0, forced=True)
        assert wait_until(lambda: sync._recovery._requests[ACCOUNT].waits)
        server.held = 4
        assert wait_until(lambda: held(sync) == 4)
        assert idle(sync)
        assert not sync._confirmations

    def test_doubt_after_the_last_deal_is_bounded(self, server, sync):
        answers = iter(range(3, 100))
        server.api.list_positions.side_effect = lambda **_kwargs: [
            TestRepeatedDisconnection.row(next(answers), 0, StockOrderCond.Cash)
        ]
        sync._last_code_deal[ACCOUNT] = {"2330": time.monotonic()}
        sync._recover_positions(server.account, ACCOUNT, False)
        sync._last_code_deal.clear()
        sync._recover_positions(server.account, ACCOUNT, False)
        results = [
            sync._recover_positions(server.account, ACCOUNT, True) for _ in range(4)
        ]
        result = recovery_module.RecoveryResult
        assert results == [result.CONFIRM] * 3 + [result.RECHECK]

    def test_report_after_smart_sync_counts_once(self, server):
        """Both queries knew the deal before its report came."""
        with PositionSync(server.api, sync_threshold=60) as sync:
            server.held = 1
            server.answer = server.status(Status.PartFilled, [("1", 1)])
            assert held(sync) == 1
            sync._executor.submit(lambda: None).result()
            server.deal("1")
            assert sum(p.quantity for p in sync._get_local_positions()) == 1
            assert sync._in_unstable_period(server.account)  # Reads stay local.

    def test_smart_sync_answer_with_one_of_two_missed_deals(self, server):
        """The second deal is not in the answer, so its report still counts."""
        with PositionSync(server.api, sync_threshold=60) as sync:
            server.answer = server.status(Status.PartFilled, [("1", 1), ("2", 1)])
            sync._query_trades(server.account)
            server.held = 1
            assert held(sync) == 1
            sync._executor.submit(lambda: None).result()
            server.held = 2
            server.deal("2")
            assert sum(p.quantity for p in sync._get_local_positions()) == 2
            assert idle(sync)
            assert sum(p.quantity for p in sync._get_local_positions()) == 2

    def test_smart_sync_knows_which_missed_deal_it_got(self, server, monkeypatch):
        """A later deal must not be taken for one the answer already had."""
        with PositionSync(server.api, sync_threshold=60) as sync:
            server.answer = server.status(Status.PartFilled, [("1", 1), ("2", 1)])
            sync._query_trades(server.account)
            server.held = 1
            assert held(sync) == 1
            sync._executor.submit(lambda: None).result()
            assert sync._position_deals[ACCOUNT] == {("order-1", "1")}
            server.held = 2
            server.deal("2")
            # The third deal fills between the two queries of the recovery.
            server.held = 3
            sync._recover_once(ACCOUNT, 3, 1000)
            server.deal("3")
            server.answer = server.status(Status.PartFilled, [(n, 1) for n in "123"])
            assert idle(sync)
            assert sum(p.quantity for p in sync._get_local_positions()) == 3

    def test_smart_sync_with_one_of_two_missed_margin_sells(self, server):
        """The second sell must not use up yesterday's lots twice."""
        make, margin = TestRepeatedDisconnection, StockOrderCond.MarginTrading
        trades, rows = [], [make.row(2, 2, margin)]
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api, sync_threshold=60) as sync:
            sold = [make.filled(server, n, Action.Sell, margin) for n in "12"]
            trades += sold
            sync._query_trades(server.account)
            rows[:] = [make.row(1, 2, margin)]
            sync.list_positions()
            sync._executor.submit(lambda: None).result()
            local = sync._stock_positions[ACCOUNT]["2330", margin]
            assert (local.quantity, local.yd_offset_quantity) == (1, 1)
            assert sync._position_deals[ACCOUNT] == {("order-1", "1")}
            sync._take_answer(server.account, {("2330", False)}, {}, {})
            rows.clear()
            assert idle(sync)
            assert not sync._stock_positions[ACCOUNT]

    def test_smart_sync_after_an_older_deal_was_missed(self, server):
        """An older sell used up a yesterday lot, although a newer buy came first."""
        make, cash = TestRepeatedDisconnection, StockOrderCond.Cash
        trades, rows = [], [make.row(5, 5, cash)]
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api, sync_threshold=60) as sync:
            for number, action in enumerate((Action.Sell, Action.Buy, Action.Buy), 1):
                trades.append(make.filled(server, str(number), action, cash))
            sync._query_trades(server.account)
            # The answer has the first two only; the second was reported.
            with sync._positions_lock:
                local = sync._stock_positions[ACCOUNT]["2330", StockOrderCond.Cash]
                local.quantity = 6
                sync._position_deals[ACCOUNT] = {("order-2", "2")}
            sync.list_positions()
            sync._executor.submit(lambda: None).result()
            local = sync._stock_positions[ACCOUNT]["2330", StockOrderCond.Cash]
            assert (local.quantity, local.yd_offset_quantity) == (5, 1)
            assert sync._position_deals[ACCOUNT] == {("order-1", "1"), ("order-2", "2")}

    def test_smart_sync_with_missed_buys_and_a_day_trade_sell(self, server):
        """The sell that is still to come closes today's lots, not yesterday's."""
        make, cash = TestRepeatedDisconnection, StockOrderCond.Cash
        trades, rows = [], [make.row(5, 5, cash)]
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api, sync_threshold=60) as sync:
            for number, action in enumerate((Action.Buy, Action.Buy, Action.Sell), 1):
                trades.append(make.filled(server, str(number), action, cash))
            sync._query_trades(server.account)
            rows[:] = [make.row(7, 5, cash)]
            sync.list_positions()
            sync._executor.submit(lambda: None).result()
            local = sync._stock_positions[ACCOUNT]["2330", cash]
            assert (local.quantity, local.yd_offset_quantity) == (7, 0)

    def test_smart_sync_with_an_order_id_used_again(self, server):
        """The missing sell has yesterday's order ID, and must still be left out."""
        make, margin = TestRepeatedDisconnection, StockOrderCond.MarginTrading
        old = make.filled(server, "2", Action.Sell, margin)
        old.status = server.status(Status.Cancelled, [], cancelled=1, order_quantity=1)
        old.status.id = old.order.id
        old.order.ordno = "B0002"
        trades, rows = [old], [make.row(5, 5, margin)]
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api, sync_threshold=60) as sync:
            trades[:] = [
                make.filled(server, "1", Action.Sell, margin),
                make.filled(server, "2", Action.Sell, margin),
            ]
            sync._query_trades(server.account)
            assert (ACCOUNT, "order-2@1") in sync._trades
            rows[:] = [make.row(4, 5, margin)]
            sync.list_positions()
            sync._executor.submit(lambda: None).result()
            local = sync._stock_positions[ACCOUNT]["2330", margin]
            assert (local.quantity, local.yd_offset_quantity) == (4, 1)

    @pytest.mark.parametrize("threshold", [0, 60])
    @pytest.mark.parametrize("in_place", [True, False])
    def test_deals_count_after_their_order_id_is_used_again(
        self, server, threshold, in_place
    ):
        """Shioaji replaces the Trade of a filled order, or only what it shows."""
        make, margin = TestRepeatedDisconnection, StockOrderCond.MarginTrading
        now = time.time()
        first = make.filled(server, "2", Action.Sell, margin)
        bought = make.filled(server, "3", Action.Buy, margin)
        first.status.deals[0].ts, bought.status.deals[0].ts = now - 600, now - 300
        first.order.ordno = "B0002"
        trades, rows = [first, bought], [make.row(5, 5, margin)]
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api, sync_threshold=threshold) as sync:
            local = sync._stock_positions[ACCOUNT]["2330", margin]
            assert (local.quantity, local.yd_offset_quantity) == (5, 1)
            again = make.filled(server, "2", Action.Sell, margin)
            again.status.deals[0].ts, again.status.deals[0].seq = now, "9"
            if in_place:
                first.order, first.status = again.order, again.status
            else:
                trades[0] = again
            sync._query_trades(server.account)
            assert (ACCOUNT, "order-2@1") in sync._trades
            rows[:] = [make.row(4, 5, margin)]
            sync._suspect_positions.clear()
            assert idle(sync)
            local = sync._stock_positions[ACCOUNT]["2330", margin]
            assert (local.quantity, local.yd_offset_quantity) == (4, 2)

    @pytest.mark.parametrize("threshold", [0, 60])
    def test_deals_count_once_for_an_order_with_two_trades(self, server, threshold):
        """The Trade of Shioaji came after the one made from the reports."""
        make, margin = TestRepeatedDisconnection, StockOrderCond.MarginTrading
        now = time.time()
        reported = make.filled(server, "1", Action.Sell, margin)
        reported.status.deals[0].ts = now
        trades, rows = [reported], [make.row(4, 5, margin)]
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api, sync_threshold=threshold) as sync:
            native = make.filled(server, "1", Action.Sell, margin)
            deal = native.status.deals[0]
            deal.ts = now
            native.order.ordno = ""
            native.status = server.status(Status.Submitted, [], order_quantity=1)
            native.status.id = native.order.id
            trades[:] = [native]
            sync._refresh_trade_references()
            assert len(sync._trades) == 2
            offsets = sync._sum_yd_offsets(server.account)
            assert offsets == {("2330", margin, Action.Sell): 1}
            native.order.ordno = reported.order.ordno
            native.status = server.status(Status.Filled, [], order_quantity=1)
            native.status.id, native.status.deals = native.order.id, [deal]
            native.status.deal_quantity = 1
            offsets = sync._sum_yd_offsets(server.account)
            assert offsets == {("2330", margin, Action.Sell): 1}
            sync.sync_from_api()
            assert idle(sync)
            assert len(sync._trades) == 1
            local = sync._stock_positions[ACCOUNT]["2330", margin]
            assert (local.quantity, local.yd_offset_quantity) == (4, 1)

    def test_offsets_are_checked_against_the_deals_they_came_from(self, server):
        """The list may get right after the offsets were calculated from it."""
        make, margin = TestRepeatedDisconnection, StockOrderCond.MarginTrading
        sold = make.filled(server, "1", Action.Sell, margin)
        trades, rows = [], [make.row(4, 5, margin)]
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api) as sync:
            positions = sync._build_positions(server.account, rows, False)
            trades.append(sold)
            sync._refresh_trade_references()
            sync._note_stale_offsets(server.account, {("2330", False)})
            assert sync._stale_offsets[ACCOUNT] == {("2330", False)}
            assert positions["2330", margin].yd_offset_quantity == 0

    def test_a_trade_changed_while_offsets_are_calculated(self, server, monkeypatch):
        """An older answer hides the deal just as the offsets are calculated."""
        make, margin = TestRepeatedDisconnection, StockOrderCond.MarginTrading
        sold = make.filled(server, "1", Action.Sell, margin)
        rows = [make.row(4, 5, margin)]
        server.api.list_trades.side_effect = lambda: [sold]
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api) as sync:
            right, read = sold.status, position_sync_module.trade_snapshot
            behind = server.status(Status.Submitted, [], order_quantity=1)

            def snapshot(trade):
                found = read(trade)
                sold.status = behind
                return found

            for first in (right, behind):
                sold.status = first
                monkeypatch.setattr(position_sync_module, "trade_snapshot", snapshot)
                offsets = sync._sum_yd_offsets(server.account)
                monkeypatch.setattr(position_sync_module, "trade_snapshot", read)
                sold.status = right
                incomplete = sync._incomplete_books(server.account)
                assert bool(offsets) is not bool(incomplete)

    def test_a_buy_without_its_deals_is_checked_again(self, server):
        """Without the time of the buy it is unclear which lots the sell closed."""
        make, cash = TestRepeatedDisconnection, StockOrderCond.Cash
        sold = make.filled(server, "1", Action.Sell, cash)
        bought = make.filled(server, "2", Action.Buy, cash)
        now = time.time()
        sold.status.deals[0].ts, bought.status.deals[0].ts = now - 2, now - 1
        rows = [make.row(5, 5, cash)]
        server.api.list_trades.side_effect = lambda: [sold, bought]
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api) as sync:
            key, deals = ("2330", cash, Action.Sell), bought.status.deals
            assert sync._sum_yd_offsets(server.account)[key] == 1
            assert sync._incomplete_books(server.account) == set()
            bought.status.deals = []
            assert sync._sum_yd_offsets(server.account)[key] == 0
            bought.status.deals = deals
            assert sync._incomplete_books(server.account) == {("2330", True)}

    @pytest.mark.parametrize("bought_first", [True, False])
    def test_deals_of_the_same_second_are_told_apart(self, server, bought_first):
        """The deal numbers show which came first if the times are the same."""
        make, cash = TestRepeatedDisconnection, StockOrderCond.Cash
        sold = make.filled(server, "1", Action.Sell, cash)
        bought = make.filled(server, "2", Action.Buy, cash)
        sold.status.deals[0].ts = bought.status.deals[0].ts = time.time()
        sold.status.deals[0].seq = "000102"
        bought.status.deals[0].seq = "000101" if bought_first else "000103"
        server.api.list_trades.side_effect = lambda: [sold, bought]
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api) as sync:
            offsets = sync._sum_yd_offsets(server.account)
            assert offsets["2330", cash, Action.Sell] == (0 if bought_first else 1)

    def test_a_manual_sync_without_all_deals_is_checked_again(self, server):
        """The answer to a manual sync may lack the deals of a buy."""
        make, cash = TestRepeatedDisconnection, StockOrderCond.Cash
        sold = make.filled(server, "1", Action.Sell, cash)
        bought = make.filled(server, "2", Action.Buy, cash)
        now = time.time()
        sold.status.deals[0].ts, bought.status.deals[0].ts = now - 2, now - 1
        rows, deals = [make.row(5, 5, cash)], bought.status.deals
        server.api.list_trades.side_effect = lambda: [sold, bought]
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api) as sync:
            assert idle(sync)
            bought.status.deals = []
            sync.sync_from_api()
            assert sync._recovery._requests
            bought.status.deals = deals
            assert idle(sync)
            local = sync._stock_positions[ACCOUNT]["2330", cash]
            assert (local.quantity, local.yd_offset_quantity) == (5, 1)

    @pytest.mark.parametrize("threshold", [0, 60])
    def test_manual_sync_before_the_trades_catch_up(self, server, threshold):
        """After a new login the positions show a sell that the Trades do not yet."""
        make, margin = TestRepeatedDisconnection, StockOrderCond.MarginTrading
        sold = make.filled(server, "1", Action.Sell, margin)
        filled = sold.status
        sold.status = server.status(Status.Submitted, [], order_quantity=1)
        sold.status.id = sold.order.id
        rows = [make.row(5, 5, margin)]
        server.api.list_trades.side_effect = lambda: [sold]
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api, sync_threshold=threshold) as sync:
            assert not sync._recovery._requests
            rows[:] = [make.row(4, 5, margin)]
            sync.sync_from_api()
            assert sync._recovery._requests
            sold.status = filled
            assert idle(sync)
            local = sync._stock_positions[ACCOUNT]["2330", margin]
            assert (local.quantity, local.yd_offset_quantity) == (4, 1)

    def test_every_check_repairs_the_offsets(self, server, sync):
        """A later answer may show another order of the same deals."""
        make, cash = TestRepeatedDisconnection, StockOrderCond.Cash
        sold = make.filled(server, "1", Action.Sell, cash)
        bought = make.filled(server, "2", Action.Buy, cash)
        now = time.time()
        sold.status.deals[0].ts, bought.status.deals[0].ts = now - 1, now - 2
        sync._trades = {(ACCOUNT, f"order-{n}"): t for n, t in ((1, sold), (2, bought))}
        server.api.list_trades.side_effect = lambda: [sold, bought]
        answer = sync._build_positions(server.account, [make.row(5, 5, cash)], False)
        local = copy.deepcopy(answer)
        local["2330", cash].yd_offset_quantity = 1
        sync._stock_positions[ACCOUNT] = local
        sync._repair_offsets(server.account, {}, answer)
        assert sync._stock_positions[ACCOUNT]["2330", cash].yd_offset_quantity == 0

    def test_odd_lots_add_up_in_lots(self, server, sync):
        odd = TestRepeatedDisconnection.filled(
            server, "1", Action.Buy, StockOrderCond.Cash
        )
        odd.order.order_lot, odd.status.deals[0].quantity = "IntradayOdd", 1500
        odd.status.deal_quantity = 1500
        sync._trades = {(ACCOUNT, "order-1"): odd}
        key = ("2330", StockOrderCond.Cash, Action.Buy)
        assert sync._today(ACCOUNT) == {key: 1}

    @pytest.mark.parametrize("threshold", [0, 60])
    @pytest.mark.parametrize("closed_out", [True, False])
    def test_first_sync_after_a_new_login_is_checked_again(
        self, server, threshold, closed_out
    ):
        """The first answers may miss deals without showing anything unusual."""
        make, margin = TestRepeatedDisconnection, StockOrderCond.MarginTrading
        trades = [make.filled(server, "1", Action.Sell, margin)]
        if not closed_out:
            trades.append(make.filled(server, "2", Action.Buy, margin))
        filled = [trade.status for trade in trades]
        for trade in trades:
            trade.status = server.status(Status.Submitted, [], order_quantity=1)
            trade.status.id = trade.order.id
        held_before = 1 if closed_out else 5
        rows = [make.row(held_before, held_before, margin)]
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api, sync_threshold=threshold) as sync:
            assert idle(sync)
            server.api.quote.emit(1)
            server.api.quote.emit(0)
            if closed_out:
                rows.clear()
            sync.sync_from_api()
            assert sync._recovery._requests
            for trade, status in zip(trades, filled):
                trade.status = status
            assert idle(sync)
            assert [t.status.deal_quantity for t in sync.list_trades()] == [1] * len(
                trades
            )
            local = sync._stock_positions.get(ACCOUNT, {}).get(("2330", margin))
            if closed_out:
                assert local is None
            else:
                assert (local.quantity, local.yd_offset_quantity) == (5, 1)
            sync.sync_from_api()
            assert not sync._recovery._requests

    def test_an_earlier_check_does_not_replace_the_one_after_a_login(
        self, server, monkeypatch
    ):
        """The server may need a few seconds to show the missed deals."""
        monkeypatch.setattr(recovery_module, "FOLLOW_UP_SECONDS", 5.0)
        server.api.list_positions.side_effect = lambda **_kwargs: []
        with PositionSync(server.api) as sync:
            assert idle(sync)
            started = time.monotonic()
            sync._recovery.confirm(ACCOUNT)
            sync._recovery.request(ACCOUNT, 0.0, True)
            before = server.api.update_status.call_count
            deadline = started + 3
            while server.api.update_status.call_count == before:
                assert time.monotonic() < deadline
                time.sleep(0.01)
            time.sleep(0.2)
            request = sync._recovery._requests[ACCOUNT]
            assert request.due - started >= 4.9

    def test_a_sync_without_an_answer_is_followed_up(self, server, monkeypatch):
        """The first answer after a timeout may still be behind."""
        monkeypatch.setattr(recovery_module, "FOLLOW_UP_SECONDS", 1.0)
        monkeypatch.setattr(position_sync_module, "POSITION_QUIET_SECONDS", 0.05)
        server.api.list_positions.side_effect = lambda **_kwargs: []
        with PositionSync(server.api) as sync:
            assert idle(sync)
            answers = []

            def update_status(*_args, **_kwargs):
                answers.append(time.monotonic())
                if len(answers) == 1:
                    raise TimeoutError("no answer")

            server.api.update_status.side_effect = update_status
            sync.sync_from_api()
            assert idle(sync)
            assert len(answers) >= 3
            assert answers[-1] - answers[1] >= 0.9

    @pytest.mark.parametrize("same_second", [True, False])
    def test_a_query_keeps_the_exact_time_of_a_report(self, server, sync, same_second):
        make, cash = TestRepeatedDisconnection, StockOrderCond.Cash
        trade = make.filled(server, "1", Action.Sell, cash)
        ledger = position_sync_module.TradeLedger(trade)
        ledger.absorb(trade)
        exact = trade.status.deals[0]
        exact.ts = 1.8e9 + 0.25
        answer = copy.copy(exact)
        answer.ts = 1.8e9 if same_second else 1.8e9 + 1
        trade.status.deals = [answer]
        ledger.absorb(trade)
        ledger.write(trade)
        assert trade.status.deals[0].ts == (exact.ts if same_second else answer.ts)

    def test_deals_of_another_stock_do_not_blur_the_times(self, server):
        """The deal numbers of two orders may be the same, but not their times."""
        make, cash = TestRepeatedDisconnection, StockOrderCond.Cash
        trades = [
            make.filled(server, "1", Action.Sell, cash),
            make.filled(server, "2", Action.Buy, cash),
            make.filled(server, "3", Action.Buy, cash),
            make.filled(server, "4", Action.Buy, StockOrderCond.MarginTrading),
        ]
        second = float(int(time.time()))
        for trade, fraction in zip(trades, (0.2, 0.1, 0, 0)):
            trade.status.deals[0].ts = second + fraction
            trade.status.deals[0].seq = "101"
        trades[2].contract = copy.copy(trades[2].contract)
        trades[2].contract.code = "2317"
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api) as sync:
            offsets = sync._sum_yd_offsets(server.account)
            assert offsets["2330", cash, Action.Sell] == 0

    @pytest.mark.parametrize("bought_first", [True, False])
    def test_deals_with_and_without_fractions_of_a_second(self, server, bought_first):
        """A query may round the time of one deal and leave the report's of another."""
        make, cash = TestRepeatedDisconnection, StockOrderCond.Cash
        sold = make.filled(server, "1", Action.Sell, cash)
        bought = make.filled(server, "2", Action.Buy, cash)
        second = float(int(time.time()))
        sold.status.deals[0].ts, bought.status.deals[0].ts = second, second + 0.1
        sold.status.deals[0].seq = "000002"
        bought.status.deals[0].seq = "1" if bought_first else "3"
        server.api.list_trades.side_effect = lambda: [sold, bought]
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api) as sync:
            offsets = sync._sum_yd_offsets(server.account)
            assert offsets["2330", cash, Action.Sell] == (0 if bought_first else 1)

    def test_smart_sync_tells_margin_from_short(self, server):
        """After a short sell only: margin 5 and short 1, not margin 4."""
        make = TestRepeatedDisconnection
        margin, short = StockOrderCond.MarginTrading, StockOrderCond.ShortSelling
        trades, rows = [], [make.row(5, 5, margin)]
        server.api.list_trades.side_effect = lambda: list(trades)
        server.api.list_positions.side_effect = lambda **_kwargs: list(rows)
        server.api.update_status.side_effect = lambda *_args, **_kwargs: None
        with PositionSync(server.api, sync_threshold=60) as sync:
            trades += [
                make.filled(server, "1", Action.Sell, short),
                make.filled(server, "2", Action.Sell, margin),
                make.filled(server, "3", Action.Buy, margin),
            ]
            sync._query_trades(server.account)
            row = make.row(1, 0, short)
            row.direction = Action.Sell
            rows.append(row)
            sync.list_positions()
            sync._executor.submit(lambda: None).result()
            assert sync._position_deals[ACCOUNT] == {("order-1", "1")}
            held = sync._stock_positions[ACCOUNT]
            assert {key[1]: p.quantity for key, p in held.items()} == {
                margin: 5,
                short: 1,
            }

    def test_smart_sync_checks_an_unexplained_answer(self, server):
        """A late answer is corrected without another call of list_positions."""
        with PositionSync(server.api, sync_threshold=60) as sync:
            server.held = 3
            assert held(sync) == 3
            sync._executor.submit(lambda: None).result()
            server.held = 4
            assert idle(sync)
            assert sum(p.quantity for p in sync._get_local_positions()) == 4

    def test_smart_sync_asks_again_after_a_partial_answer(self, server):
        """Missed deals are old, so they do not keep smart sync from asking."""
        with PositionSync(server.api, sync_threshold=60) as sync:
            server.answer = server.status(Status.PartFilled, [("1", 1), ("2", 1)])
            sync._query_trades(server.account)
            for quantity in (1, 2):
                server.held = quantity
                assert held(sync) == quantity
                sync._executor.submit(lambda: None).result()

    def test_margin_sells_missing_from_the_answer_hold_back_cash(self, server, sync):
        """Two margin lots sold, one bought back and one bought in cash."""
        make = TestRepeatedDisconnection
        cash, margin = ("2330", True), ("2330", False)
        sync._stock_positions[ACCOUNT] = sync._build_positions(
            server.account, [make.row(2, 2, StockOrderCond.MarginTrading)], False
        )
        rows = [make.row(3, 2, StockOrderCond.MarginTrading)]
        rows.append(make.row(1, 0, StockOrderCond.Cash))
        answer = sync._build_positions(server.account, rows, False)
        missed = {cash: {("a", "1"): 1}, margin: {("b", "2"): 1, ("c", "3"): -2}}
        assert sync._half_done(server.account, cash, {cash}, missed, answer)
        # The second margin sell came between the two queries.
        rows = [make.row(2, 0, StockOrderCond.Cash)]
        answer = sync._build_positions(server.account, rows, False)
        missed = {cash: {("a", "1"): 2}, margin: {("b", "2"): -1}}
        assert sync._half_done(server.account, cash, {cash}, missed, answer)

    @pytest.mark.parametrize("behind", [True, False])
    def test_margin_and_short_that_cancel_out(self, server, sync, behind):
        """A margin sell and a short cover leave the net quantity unchanged."""
        make = TestRepeatedDisconnection
        margin, short = StockOrderCond.MarginTrading, StockOrderCond.ShortSelling
        left = 2 if behind else 1

        def lots(cond, quantity):
            return StockPosition(
                code="2330",
                direction=Action.Sell if cond == short else Action.Buy,
                quantity=quantity,
                yd_quantity=2,
                yd_offset_quantity=2 - quantity,
                cond=cond,
            )

        trades = {
            "1": make.filled(server, "1", Action.Sell, margin),
            "2": make.filled(server, "2", Action.Buy, short),
        }
        sync._trades = {(ACCOUNT, f"order-{n}"): t for n, t in trades.items()}
        sync._ledgers = {}
        server.api.list_trades.side_effect = lambda: list(trades.values())
        answer = {("2330", cond): lots(cond, left) for cond in (margin, short)}
        sync._stock_positions[ACCOUNT] = copy.deepcopy(answer)
        missed = {("2330", False): {("order-1", "1"): -1, ("order-2", "2"): 1}}
        sync._sum_yd_offsets(server.account)
        covered = sync._repair_offsets(server.account, missed, answer)
        assert bool(covered) is not behind


@live_sync_only
class TestReusedOrderId:
    """The ID is a hash of a number that the servers use again."""

    @staticmethod
    def new_order(server, ordno, seqno="000001", action="Buy"):
        server.report(
            OrderState.StockOrder,
            {
                "operation": {"op_type": "New", "op_code": "00", "op_msg": ""},
                "order": {
                    "id": "order-1",
                    "seqno": seqno,
                    "ordno": ordno,
                    "account": {"broker_id": "9100", "account_id": "1234567"},
                    "action": action,
                    "price": 100.0,
                    "quantity": 5,
                    "order_type": "ROD",
                    "price_type": "LMT",
                    "order_cond": "Cash",
                    "order_lot": "Common",
                    "custom_field": "",
                },
                "status": {
                    "id": "order-1",
                    "exchange_ts": time.time(),
                    "modified_price": 0.0,
                    "cancel_quantity": 0,
                    "order_quantity": 5,
                    "web_id": "137",
                },
                "contract": {"security_type": "STK", "exchange": "TSE", "code": "2330"},
            },
        )

    @staticmethod
    def next_day(monkeypatch):
        tomorrow = ledger_module.trading_day() + datetime.timedelta(days=1)
        monkeypatch.setattr(ledger_module, "trading_day", lambda: tomorrow)
        monkeypatch.setattr(position_sync_module, "trading_day", lambda: tomorrow)

    def test_new_order_does_not_change_the_old_trade(self, server, sync):
        old = server.trade
        self.new_order(server, "A0001")
        server.deal("1", quantity=5)
        assert old.status.status == Status.Filled

        self.new_order(server, "A0002")
        assert wait_until(lambda: len(sync.list_trades()) == 2)
        new = next(trade for trade in sync.list_trades() if trade is not old)
        assert old.order.ordno == "A0001"
        assert old.status.deal_quantity == 5
        assert new.order.ordno == "A0002"
        assert (new.status.status, new.status.deal_quantity) == (Status.Submitted, 0)

    def test_replacing_object_for_another_order_leaves_the_old_alone(
        self, server, sync
    ):
        old = server.trade
        self.new_order(server, "A0001")
        server.deal("1", quantity=5)
        server.trade = SimpleNamespace(
            order=SimpleNamespace(**{**vars(old.order), "ordno": "A0002"}),
            contract=old.contract,
            status=server.status(Status.Submitted),
        )
        assert sync.list_trades() == [old, server.trade]
        assert server.trade.status.deal_quantity == 0
        assert old.order.ordno == "A0001"

    @staticmethod
    def native(server, code="2317", ordno=""):
        """Return a new order as place_order() does, before its New report."""
        order = SimpleNamespace(**{**vars(server.trade.order), "ordno": ordno})
        return SimpleNamespace(
            order=order,
            contract=Stock(security_type="STK", exchange="TSE", code=code),
            status=server.status(Status.PendingSubmit),
        )

    def external(self, server, sync):
        """Return a Trade built from the report of another client's order."""
        server.api.list_trades.side_effect = lambda: []
        sync._trades.clear()
        sync._ledgers.clear()
        sync._order_keys.clear()
        self.new_order(server, "A0001")
        assert wait_until(lambda: sync.list_trades(), timeout=4)
        return sync.list_trades()[0]

    def test_new_order_without_a_number_is_kept_apart(self, server, sync):
        old = self.external(server, sync)
        server.deal("1", quantity=2)
        new = self.native(server)
        server.api.list_trades.side_effect = lambda: [new]

        assert sync.list_trades() == [old, new]
        assert old.order is not new.order
        assert (old.order.ordno, old.status.deal_quantity) == ("A0001", 2)
        assert new.status.deal_quantity == 0

        server.deal("2", quantity=3, ordno="A0002", code="2317")
        assert (old.status.deal_quantity, new.status.deal_quantity) == (2, 3)

    def test_old_order_is_not_taken_for_a_new_one_without_a_number(self, server, sync):
        """Same stock and side, so only the order number tells them apart."""
        old = self.external(server, sync)
        new = self.native(server, code="2330")
        server.api.list_trades.side_effect = lambda: [new]
        assert sync.list_trades() == [old, new]
        assert old.order is not new.order

        # The query then shows that it is the same order after all.
        new.order.ordno = "A0001"
        server.deal("1", quantity=2)
        assert sync.list_trades() == [new]
        assert old.order is new.order
        assert new.status.deal_quantity == 2

    def test_late_return_of_place_order_is_found_by_a_query(self, server, sync):
        old = self.external(server, sync)
        new = server.trade = self.native(server, code="2330")

        def query(*_args, **_kwargs):
            new.order.ordno = "A0001"
            server.update_status()

        server.api.update_status.side_effect = query
        server.api.list_trades.side_effect = lambda: [new]
        sync.list_trades()
        assert wait_until(lambda: sync.list_trades() == [new])
        server.deal("1", quantity=5)
        assert old.status.status == new.status.status == Status.Filled

    @pytest.mark.parametrize("op_type", ["UpdatePrice", "UpdateQty", "Cancel"])
    def test_report_of_another_order_does_not_change_this_one(
        self, server, sync, op_type
    ):
        old = server.trade
        self.new_order(server, "A0001")
        server.report(
            OrderState.StockOrder,
            {
                "operation": {"op_type": op_type, "op_code": "00", "op_msg": ""},
                "order": {
                    "id": "order-1",
                    "ordno": "A0002",
                    "account": {"broker_id": "9100", "account_id": "1234567"},
                },
                "status": {
                    "exchange_ts": time.time() + 9,
                    "modified_price": 105,
                    "cancel_quantity": 1,
                },
                "contract": {"security_type": "STK", "code": "2330"},
            },
        )
        assert old.order.ordno == "A0001"
        status = old.status
        assert (status.modified_price, status.cancel_quantity) == (0, 0)
        assert status.status == Status.Submitted

    def test_deal_before_the_new_report_reaches_the_new_order(self, server, sync):
        old = server.trade
        self.new_order(server, "A0001")
        server.deal("9", ordno="A0002001")
        server.held = 1
        assert old.status.deal_quantity == 0

        self.new_order(server, "A0002")
        assert wait_until(lambda: len(sync.list_trades()) == 2)
        new = next(trade for trade in sync.list_trades() if trade is not old)
        assert wait_until(lambda: new.status.deal_quantity == 1)
        server.deal("9", ordno="A0002001")
        assert (new.status.deal_quantity, held(sync)) == (1, 1)

    def test_trade_that_shioaji_turned_into_another_order(self, server, sync):
        trade = server.trade
        self.new_order(server, "A0001")
        server.deal("1", quantity=5)
        # A query puts the new order into the existing object.
        trade.order = SimpleNamespace(**{**vars(trade.order), "ordno": "A0002"})
        trade.status = server.status(Status.Submitted)

        server.deal("2", quantity=1, ordno="A0001")  # A late report of the old one
        assert trade.status.deal_quantity == 0
        assert sync.list_trades() == [trade]
        server.deal("3", quantity=2, ordno="A0002")
        assert trade.status.deal_quantity == 2

    def test_same_deal_number_on_the_next_day_counts(self, server, sync, monkeypatch):
        server.deal("7", quantity=5)
        self.next_day(monkeypatch)
        server.deal("7", quantity=1)
        assert held(sync) == 6

    def test_reserved_order_fills_on_the_next_day(self, server, sync, monkeypatch):
        self.new_order(server, "")
        self.next_day(monkeypatch)
        server.deal("1", quantity=5)
        assert server.trade.status.status == Status.Filled

    def test_orders_with_the_shared_number_are_kept_apart(self, server, sync):
        server.api.list_trades.side_effect = lambda: []
        for ordno in ("b0001", "b0002"):
            self.new_order(server, ordno, seqno="000000")
        sync.sync_from_api()  # Must not drop what is still being classified.
        assert wait_until(lambda: len(sync.list_trades()) == 3, timeout=4)
        trades = {t.order.ordno: t for t in sync.list_trades() if t != server.trade}
        assert set(trades) == {"b0001", "b0002"}

        server.deal("1", quantity=2, seqno="000000", ordno="b0002abc")
        assert trades["b0001"].status.deal_quantity == 0
        assert trades["b0002"].status.deal_quantity == 2
        assert held(sync) == 2

    def test_quick_cancel_of_the_shared_number(self, server, sync):
        server.api.list_trades.side_effect = lambda: []
        seen = []
        sync.set_order_callback(
            lambda _state, data: seen.append(data["operation"]["op_type"])
        )
        self.new_order(server, "b0001", seqno="000000")
        server.report(
            OrderState.StockOrder,
            {
                "operation": {"op_type": "Cancel", "op_code": "00", "op_msg": ""},
                "order": {
                    "id": "order-1",
                    "seqno": "000000",
                    "ordno": "b0001",
                    "account": {"broker_id": "9100", "account_id": "1234567"},
                },
                "status": {"exchange_ts": time.time() + 9, "cancel_quantity": 5},
            },
        )
        assert wait_until(lambda: seen == ["New", "Cancel"], timeout=4)
        trade = sync._trades[(ACCOUNT, "order-1#b0001")]
        assert trade.status.status == Status.Cancelled

    def test_shared_number_on_the_next_day(self, server, sync, monkeypatch):
        server.api.list_trades.side_effect = lambda: []
        self.new_order(server, "b0001", seqno="000000")
        assert wait_until(lambda: len(sync.list_trades()) == 2, timeout=4)
        server.deal("7", quantity=5, seqno="000000", ordno="b0001001")
        self.next_day(monkeypatch)
        self.new_order(server, "b0001", seqno="000000", action="Sell")
        assert wait_until(lambda: len(sync.list_trades()) == 3, timeout=4)
        new = sync.list_trades()[-1]
        assert (new.order.action, new.status.deal_quantity) == (Action.Sell, 0)

    @pytest.mark.parametrize("seqno", ["000001", "000000"])
    def test_open_order_of_yesterday_with_the_same_number(
        self, server, sync, monkeypatch, seqno
    ):
        """ID, order number, stock and side are the same; only the day differs."""
        server.api.list_trades.side_effect = lambda: []
        sync._trades.clear()
        sync._ledgers.clear()
        sync._order_keys.clear()
        self.new_order(server, "A0001", seqno=seqno)
        assert wait_until(lambda: len(sync.list_trades()) == 1, timeout=4)
        old = sync.list_trades()[0]

        self.next_day(monkeypatch)
        new = self.native(server, code="2330")
        new.order.seqno = seqno
        if seqno != "000000":
            server.api.list_trades.side_effect = lambda: [new]
        self.new_order(server, "A0001", seqno=seqno)
        assert wait_until(lambda: len(sync.list_trades()) == 2, timeout=4)
        new.order.ordno = "A0001"
        server.deal("1", quantity=2, seqno=seqno, ordno="A0001001")
        latest = sync.list_trades()[-1]
        assert latest is not old
        assert old.order is not latest.order
        assert (old.status.deal_quantity, latest.status.deal_quantity) == (0, 2)

    def test_query_of_the_shared_number_is_ignored(self, server, sync):
        shared = SimpleNamespace(
            order=SimpleNamespace(
                **{**vars(server.trade.order), "seqno": "000000", "ordno": "b0001"}
            ),
            contract=server.trade.contract,
            status=server.status(Status.Filled, [("1", 5)]),
        )
        server.api.list_trades.side_effect = lambda: [server.trade, shared]
        sync._query_trades(server.account)
        assert server.trade.status.deal_quantity == 0
        assert sync.list_trades() == [server.trade, shared]


EXIT_PROGRAM = """
import sys
import time
from sj_sync import recovery

def recover(*_args):
    sys.stderr.write("x" * 200000)
    return recovery.RecoveryResult.WAIT

recovery.WAIT_SECONDS = (0.0,)
scheduler = recovery.RecoveryScheduler(lambda: ["a"], lambda _: True, recover)
scheduler.request("a", 0.0, forced=True)
time.sleep(0.1)
print("exiting", flush=True)
"""


def test_program_can_exit_without_close():
    """A worker that writes to stderr during interpreter shutdown aborts Python."""
    program = subprocess.Popen(
        [sys.executable, "-c", EXIT_PROGRAM],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert program.stdout.readline()
    time.sleep(1.5)  # The full pipe keeps the worker inside its write.
    program.communicate(timeout=30)
    assert program.returncode == 0


@live_sync_only
class TestClose:
    def test_failing_restore_still_stops_the_worker(self, server):
        sync = PositionSync(server.api)
        server.api.quote.emit(13)
        server.api.quote.set_event_callback = Mock(side_effect=RuntimeError("closed"))
        sync.close()
        assert wait_until(lambda: not sync._recovery._thread.is_alive())

    def test_answer_after_close_is_not_applied(self, server):
        sync = PositionSync(server.api)
        release, asked = threading.Event(), threading.Event()

        def positions(**_kwargs):
            asked.set()
            release.wait(2)
            return server.positions()

        server.answer = server.status(Status.PartFilled, [("1", 1)])
        server.held = 1
        server.api.list_positions.side_effect = positions
        server.api.quote.emit(13)
        assert asked.wait(1)
        sync.close()
        release.set()
        assert wait_until(lambda: not sync._recovery._thread.is_alive())
        assert held(sync) == 0


def test_other_versions_do_not_hook_session_events(monkeypatch):
    monkeypatch.setattr(position_sync_module.sj, "__version__", "1.8.1")
    server = Server()
    original = server.api.quote.on_event_wrap
    with PositionSync(server.api):
        assert server.api.quote.on_event_wrap == original
        server.api.update_status.reset_mock()
        server.api.quote.emit(13)
        server.deal("1", event_seq=1)
        server.deal("2", event_seq=5)
        time.sleep(0.1)
        server.api.update_status.assert_not_called()


class TestReportSequenceTracker:
    def test_gap_and_late_arrival(self):
        tracker = ReportSequenceTracker()
        assert not tracker.observe("a", "v1:SO:x:r1:5")
        assert not tracker.observe("a", "v1:SO:x:r1:6")
        assert tracker.observe("a", "v1:SO:x:r1:9")
        assert {item[2] for item in tracker.missing("a")} == {7, 8}
        assert not tracker.observe("a", "v1:SO:x:r1:7")
        tracker.resolve("a", [("SO", "r1", 8)])
        assert not tracker.missing("a")

    def test_streams_rounds_and_accounts_are_independent(self):
        tracker = ReportSequenceTracker()
        for account, event_id in [
            ("a", "v1:SO:x:r1:5"),
            ("a", "v1:SD:x:r1:9"),
            ("a", "v1:SO:x:r2:50"),
            ("b", "v1:SO:x:r1:20"),
        ]:
            assert not tracker.observe(account, event_id)

    @pytest.mark.parametrize(
        "event_id", [None, "", "abc", "v2:SO:x:r:1", "v1:SO:x:r:z"]
    )
    def test_untrackable_ids_are_ignored(self, event_id):
        assert not ReportSequenceTracker().observe("a", event_id)


class TestRecoveryScheduler:
    def test_account_lookup_failure_does_not_lose_the_request(self):
        answers = [RuntimeError("not ready"), ["a"]]
        done = threading.Event()

        def accounts():
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        def recover(_account, _final):
            done.set()
            return RecoveryResult.DONE

        scheduler = RecoveryScheduler(accounts, lambda _account: True, recover)
        scheduler.on_session_event(13)
        assert done.wait(1)
        scheduler.close()

    def test_unexpected_error_is_retried(self):
        answers = [RuntimeError("bug"), RecoveryResult.DONE]

        def recover(_account, _final):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        scheduler = RecoveryScheduler(lambda: ["a"], lambda _account: True, recover)
        scheduler.request("a", 0, forced=True)
        assert wait_until(lambda: not answers and not scheduler._requests)
        scheduler.close()
        scheduler.request("a", 0, forced=True)
        assert not scheduler._requests

    def test_rechecks_are_bounded(self):
        calls = []

        def recover(_account, _final):
            calls.append(1)
            return RecoveryResult.RECHECK

        scheduler = RecoveryScheduler(lambda: ["a"], lambda _account: True, recover)
        scheduler.request("a", 0, forced=True)
        assert wait_until(lambda: not scheduler._requests)
        assert len(calls) == 1 + len(recovery_module.RECHECK_SECONDS)
        scheduler.close()

    def test_accounts_are_spaced_to_respect_the_rate_limit(self, monkeypatch):
        monkeypatch.setattr(recovery_module, "SPACING_SECONDS", 0.05)
        times = []

        def recover(_account, _final):
            times.append(time.monotonic())
            return RecoveryResult.DONE

        accounts = [str(number) for number in range(4)]
        scheduler = RecoveryScheduler(lambda: accounts, lambda _account: True, recover)
        scheduler.on_session_event(13)
        assert wait_until(lambda: len(times) >= 4)
        scheduler.close()
        assert all(b - a >= 0.045 for a, b in zip(times, times[1:]))
