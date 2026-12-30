"""Recovery of Trades and positions after missed reports (Shioaji 1.2/1.3)."""

import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sj_sync import PositionSync
from sj_sync import position_sync as position_sync_module
from sj_sync import recovery as recovery_module
from sj_sync.recovery import RecoveryResult, RecoveryScheduler, ReportSequenceTracker
from sj_sync.shioaji_compat import (
    AccountType,
    Action,
    Deal,
    OrderState,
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

    def deal(self, seq, quantity=1, event_seq=None):
        data = {
            "trade_id": "order-1",
            "seqno": "000001",
            "ordno": "A0001",
            "exchange_seq": seq,
            "broker_id": "9100",
            "account_id": "1234567",
            "action": "Buy",
            "code": "2330",
            "order_cond": "Cash",
            "price": 100.0,
            "quantity": quantity,
            "ts": 1.0,
        }
        if event_seq is not None:
            data["event_id"] = f"v1:SD:x:r1:{event_seq}"
        self.report(OrderState.StockDeal, data)

    def cancel(self, quantity, op_type="Cancel", ts=2.0):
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
                    "order_quantity": 5,
                },
                "contract": {"security_type": "STK", "code": "2330"},
            },
        )


@pytest.fixture
def server():
    return Server()


@pytest.fixture
def sync(server):
    with PositionSync(server.api) as instance:
        server.api.update_status.reset_mock()
        server.api.list_positions.reset_mock()
        yield instance


def held(sync):
    return sum(position.quantity for position in sync.list_positions())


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
        assert server.api.update_status.call_count == 2  # once, then a follow-up

    def test_follow_up_finds_what_the_first_query_could_not(self, server, sync):
        server.api.quote.emit(12)
        server.api.quote.emit(13)
        assert wait_until(lambda: server.api.list_positions.call_count == 1)
        server.answer = server.status(Status.Filled, [("1", 5)])
        server.held = 5

        assert wait_until(lambda: held(sync) == 5)
        assert server.trade.status.status == Status.Filled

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

    def test_report_after_a_new_login_resumes_recovery(self, server, sync):
        server.deal("1", event_seq=1)
        server.api.quote.emit(1)
        server.answer = server.status(Status.PartFilled, [("1", 1), ("2", 1), ("3", 1)])
        server.held = 3
        server.deal("3", event_seq=3)
        assert wait_until(lambda: held(sync) == 3)

    def test_unknown_account_is_ignored(self, server, sync):
        sync._recovery.request("other", 0, forced=True)
        assert idle(sync)
        server.api.update_status.assert_not_called()


@live_sync_only
class TestEventCallback:
    def test_gap_recovery_works_without_session_events(self, server):
        server.api.quote = None
        with PositionSync(server.api) as sync:
            server.deal("1", event_seq=1)
            server.answer = server.status(Status.PartFilled, [("1", 1), ("2", 4)])
            server.held = 5
            server.deal("9", event_seq=3)
            assert wait_until(lambda: held(sync) == 5)

    def test_failing_registration_does_not_break_creation(self, server):
        server.api.quote.set_event_callback = Mock(side_effect=RuntimeError("closed"))
        with PositionSync(server.api) as sync:
            assert sync.list_trades() == [server.trade]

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
        assert wait_until(lambda: server.trade.status.status == Status.Filled)
        assert quantities[:2] == [2, 3]  # never the sum of unrelated answers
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

        def recover(_account):
            done.set()
            return RecoveryResult.DONE

        scheduler = RecoveryScheduler(accounts, lambda _account: True, recover)
        scheduler.on_session_event(13)
        assert done.wait(1)
        scheduler.close()

    def test_unexpected_error_is_retried(self):
        answers = [RuntimeError("bug"), RecoveryResult.DONE]

        def recover(_account):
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

        def recover(_account):
            calls.append(1)
            return RecoveryResult.RECHECK

        scheduler = RecoveryScheduler(lambda: ["a"], lambda _account: True, recover)
        scheduler.request("a", 0, forced=True)
        assert wait_until(lambda: not scheduler._requests)
        assert len(calls) == 1 + recovery_module.MAX_RECHECKS
        scheduler.close()
