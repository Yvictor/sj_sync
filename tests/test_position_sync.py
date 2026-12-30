"""Tests for PositionSync real-time position tracking."""

import random
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sj_sync.shioaji_compat import (
    Action,
    OrderState,
    SjStockPosition,
    Status,
    StockOrderCond,
    Unit,
)

from sj_sync.position_sync import PositionSync
from sj_sync.models import FuturesPosition, StockPosition


def create_stock_deal(
    account,
    code: str,
    action: str,
    quantity: int,
    price: float,
    order_cond: str = "Cash",
):
    """Helper to create stock deal event data matching official API format."""
    return {
        "trade_id": f"test_{code}_{action}",
        "seqno": "269866",
        "ordno": "IN497",
        "exchange_seq": "669915",
        "broker_id": account.broker_id,
        "account_id": account.account_id,
        "action": action,
        "code": code,
        "order_cond": order_cond,
        "order_lot": "Common",
        "price": price,
        "quantity": quantity,
        "web_id": "137",
        "custom_field": "",
        "ts": 1673577256.354,
    }


class TestPositionSyncInitialization:
    """Test position initialization from list_positions()."""

    def test_init_with_empty_positions(self, mock_api):
        """Test initialization with no existing positions."""
        mock_api.list_positions.return_value = []

        sync = PositionSync(mock_api)

        positions = sync.list_positions()
        assert len(positions) == 0

    def test_init_with_stock_positions(self, mock_api, sample_stock_pnl):
        """Test initialization with stock positions."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)

        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [sample_stock_pnl]
        mock_api.stock_account = account  # Set as default account

        sync = PositionSync(mock_api)

        positions = sync.list_positions()
        assert len(positions) == 1
        assert isinstance(positions[0], StockPosition)
        assert positions[0].code == "2330"
        assert positions[0].direction == Action.Buy
        assert positions[0].quantity == 10
        assert positions[0].yd_quantity == 10
        assert positions[0].cond == StockOrderCond.Cash

    def test_init_with_margin_trading(self, mock_api, sample_margin_pnl):
        """Test initialization with margin trading positions."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)

        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [sample_margin_pnl]
        mock_api.stock_account = account

        sync = PositionSync(mock_api)

        positions = sync.list_positions()
        assert len(positions) == 1
        assert isinstance(positions[0], StockPosition)
        assert positions[0].cond == StockOrderCond.MarginTrading
        assert positions[0].quantity == 5

    def test_init_with_short_selling(self, mock_api, sample_short_pnl):
        """Test initialization with short selling positions."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)

        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [sample_short_pnl]
        mock_api.stock_account = account

        sync = PositionSync(mock_api)

        positions = sync.list_positions()
        assert len(positions) == 1
        assert isinstance(positions[0], StockPosition)
        assert positions[0].cond == StockOrderCond.ShortSelling
        assert positions[0].direction == Action.Sell

    def test_init_filters_zero_quantity(self, mock_api):
        """Test that zero quantity positions are not stored."""
        pnl_zero = Mock()
        pnl_zero.code = "2330"
        pnl_zero.direction = Action.Buy
        pnl_zero.quantity = 0  # Zero quantity
        pnl_zero.cond = StockOrderCond.Cash
        pnl_zero.yd_quantity = 0

        mock_api.list_positions.return_value = [pnl_zero]
        mock_api.stock_account = Mock()

        sync = PositionSync(mock_api)

        positions = sync.list_positions()
        assert len(positions) == 0  # Should be filtered out

    def test_list_positions_filter_by_account(self, mock_api, sample_stock_pnl):
        """Test filtering positions by account."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        from sj_sync.shioaji_compat import SjStockPosition

        account1 = create_mock_account("9100", "ACC1", AccountType.Stock)
        account2 = create_mock_account("9100", "ACC2", AccountType.Stock)

        pnl1 = Mock(spec=SjStockPosition)
        pnl1.code = "2330"
        pnl1.direction = Action.Buy
        pnl1.quantity = 10
        pnl1.yd_quantity = 10
        pnl1.cond = StockOrderCond.Cash

        pnl2 = Mock(spec=SjStockPosition)
        pnl2.code = "2317"
        pnl2.direction = Action.Buy
        pnl2.quantity = 5
        pnl2.yd_quantity = 5
        pnl2.cond = StockOrderCond.Cash

        # Setup list_accounts to return both accounts
        mock_api.list_accounts.return_value = [account1, account2]

        # Setup list_positions to return different results per account
        def list_positions_side_effect(account, unit, timeout=5000):
            if account == account1:
                return [pnl1]
            elif account == account2:
                return [pnl2]
            return []

        mock_api.list_positions.side_effect = list_positions_side_effect
        mock_api.stock_account = account1

        sync = PositionSync(mock_api)

        # Get all positions (only from default stock_account which is account1)
        all_positions = sync.list_positions()
        assert len(all_positions) == 1

        # Filter by account1
        acc1_positions = sync.list_positions(account=account1)  # type: ignore[arg-type]
        assert len(acc1_positions) == 1
        assert acc1_positions[0].code == "2330"

        # Filter by account2
        acc2_positions = sync.list_positions(account=account2)  # type: ignore[arg-type]
        assert len(acc2_positions) == 1
        assert acc2_positions[0].code == "2317"


class TestStockDealEvents:
    """Test stock deal event handling."""

    def test_new_buy_position_from_deal(self, mock_api, sample_stock_deal):
        """Test creating new position from buy deal."""
        mock_api.list_positions.return_value = []
        sync = PositionSync(mock_api)

        # Simulate deal callback
        sync.on_order_deal_event(OrderState.StockDeal, sample_stock_deal)

        positions = sync.list_positions()
        assert len(positions) == 1
        assert positions[0].code == "2330"
        assert positions[0].direction == Action.Buy
        assert positions[0].quantity == 2

    def test_add_to_existing_position_same_direction(
        self, mock_api, sample_stock_pnl, sample_stock_deal
    ):
        """Test adding to existing position (same direction)."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        # Set account before creating sync
        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.stock_account = account
        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [sample_stock_pnl]

        sync = PositionSync(mock_api)

        # Initial position: 10 lots
        positions = sync.list_positions()
        assert positions[0].quantity == 10

        # Buy 2 more lots with same account
        sync.on_order_deal_event(OrderState.StockDeal, sample_stock_deal)

        positions = sync.list_positions()
        assert len(positions) == 1
        assert positions[0].quantity == 12  # 10 + 2

    def test_reduce_position_opposite_direction(
        self, mock_api, sample_stock_pnl, sample_sell_deal
    ):
        """Test reducing position (opposite direction)."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        # Set account before creating sync
        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.stock_account = account
        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [sample_stock_pnl]

        sync = PositionSync(mock_api)

        # Initial position: Buy 10 lots
        positions = sync.list_positions()
        assert positions[0].quantity == 10

        # Sell 3 lots with same account
        sync.on_order_deal_event(OrderState.StockDeal, sample_sell_deal)

        positions = sync.list_positions()
        assert len(positions) == 1
        assert positions[0].quantity == 7  # 10 - 3

    def test_close_position_exact_opposite(self, mock_api, sample_stock_pnl):
        """Test closing position when quantity becomes zero."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        # Set account before creating sync
        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.stock_account = account
        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [sample_stock_pnl]

        sync = PositionSync(mock_api)

        # Initial position: Buy 10 lots
        positions = sync.list_positions()
        assert len(positions) == 1

        # Sell exactly 10 lots to close with same account
        close_deal = {
            "trade_id": "test_close",
            "seqno": "269900",
            "ordno": "IN500",
            "exchange_seq": "669920",
            "broker_id": account.broker_id,
            "account_id": account.account_id,
            "action": "Sell",
            "code": "2330",
            "order_cond": "Cash",
            "order_lot": "Common",
            "price": 510.0,
            "quantity": 10,
            "web_id": "137",
            "custom_field": "",
            "ts": 1673577300.0,
        }
        sync.on_order_deal_event(OrderState.StockDeal, close_deal)

        # Position should be removed
        positions = sync.list_positions()
        assert len(positions) == 0


class TestDayTrading:
    """Test day trading scenarios (當沖)."""

    def test_day_trading_buy_then_sell(self, mock_api):
        """Test day trading: buy then sell same quantity."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.stock_account = account

        mock_api.list_positions.return_value = []
        sync = PositionSync(mock_api)

        # Buy 5 lots
        buy_deal = create_stock_deal(account, "2454", "Buy", 5, 200.0)
        sync.on_order_deal_event(OrderState.StockDeal, buy_deal)

        positions = sync.list_positions()
        assert len(positions) == 1
        assert positions[0].quantity == 5

        # Sell 5 lots (close position)
        sell_deal = create_stock_deal(account, "2454", "Sell", 5, 205.0)
        sync.on_order_deal_event(OrderState.StockDeal, sell_deal)

        # Position should be removed after day trading close
        positions = sync.list_positions()
        assert len(positions) == 0

    def test_day_trading_partial(self, mock_api):
        """Test partial day trading (buy 10, sell 7)."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.stock_account = account

        mock_api.list_positions.return_value = []
        sync = PositionSync(mock_api)

        # Buy 10 lots
        buy_deal = create_stock_deal(account, "2330", "Buy", 10, 500.0)
        sync.on_order_deal_event(OrderState.StockDeal, buy_deal)

        # Sell 7 lots (partial close)
        sell_deal = create_stock_deal(account, "2330", "Sell", 7, 505.0)
        sync.on_order_deal_event(OrderState.StockDeal, sell_deal)

        positions = sync.list_positions()
        assert len(positions) == 1
        assert positions[0].quantity == 3  # 10 - 7


class TestMarginAndShortSelling:
    """Test margin trading and short selling scenarios."""

    def test_margin_and_cash_same_stock(self, mock_api):
        """Test that margin and cash positions of same stock are separate."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.stock_account = account

        mock_api.list_positions.return_value = []
        sync = PositionSync(mock_api)

        # Buy cash
        cash_deal = create_stock_deal(account, "2330", "Buy", 10, 500.0, "Cash")
        sync.on_order_deal_event(OrderState.StockDeal, cash_deal)

        # Buy margin
        margin_deal = create_stock_deal(
            account, "2330", "Buy", 5, 500.0, "MarginTrading"
        )
        sync.on_order_deal_event(OrderState.StockDeal, margin_deal)

        positions = sync.list_positions()
        assert len(positions) == 2  # Should be two separate positions

        cash_pos = [
            p
            for p in positions
            if isinstance(p, StockPosition) and p.cond == StockOrderCond.Cash
        ][0]
        margin_pos = [
            p
            for p in positions
            if isinstance(p, StockPosition) and p.cond == StockOrderCond.MarginTrading
        ][0]

        assert cash_pos.quantity == 10
        assert margin_pos.quantity == 5

    def test_short_selling_deal(self, mock_api, sample_short_deal):
        """Test short selling deal event."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.stock_account = account

        mock_api.list_positions.return_value = []
        sync = PositionSync(mock_api)

        sync.on_order_deal_event(OrderState.StockDeal, sample_short_deal)

        positions = sync.list_positions()
        assert len(positions) == 1
        assert isinstance(positions[0], StockPosition)
        assert positions[0].cond == StockOrderCond.ShortSelling
        assert positions[0].direction == Action.Sell


class TestFuturesDealEvents:
    """Test futures deal event handling."""

    def test_new_futures_position_from_deal(self, mock_api, sample_futures_deal):
        """Test creating new futures position from deal."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Future)
        mock_api.futopt_account = account

        mock_api.list_positions.return_value = []
        sync = PositionSync(mock_api)

        sync.on_order_deal_event(OrderState.FuturesDeal, sample_futures_deal)

        positions = sync.list_positions()
        assert len(positions) == 1
        assert isinstance(positions[0], FuturesPosition)
        assert positions[0].code == "TXFJ4"
        assert positions[0].quantity == 1


class TestMultipleAccounts:
    """Test multiple account scenarios."""

    def test_separate_accounts_separate_positions(self, mock_api):
        """Test that different accounts maintain separate positions."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account1 = create_mock_account("9100", "ACC1", AccountType.Stock)
        account2 = create_mock_account("9100", "ACC2", AccountType.Stock)

        # Set account1 as default account
        mock_api.stock_account = account1

        mock_api.list_positions.return_value = []
        sync = PositionSync(mock_api)

        # Account1 buys
        deal1 = create_stock_deal(account1, "2330", "Buy", 10, 500.0)
        sync.on_order_deal_event(OrderState.StockDeal, deal1)

        # Account2 buys same stock
        deal2 = create_stock_deal(account2, "2330", "Buy", 5, 500.0)
        sync.on_order_deal_event(OrderState.StockDeal, deal2)

        # Default account positions (only account1)
        default_positions = sync.list_positions()
        assert len(default_positions) == 1
        assert default_positions[0].quantity == 10

        # Filter by account1
        acc1_pos = sync.list_positions(account=account1)  # type: ignore[arg-type]
        assert len(acc1_pos) == 1
        assert acc1_pos[0].quantity == 10

        # Filter by account2
        acc2_pos = sync.list_positions(account=account2)  # type: ignore[arg-type]
        assert len(acc2_pos) == 1
        assert acc2_pos[0].quantity == 5


class TestEdgeCases:
    """Test edge cases and error handling."""

    def test_callback_registration(self, mock_api):
        """Test that internal callback is registered on init."""
        mock_api.list_positions.return_value = []
        sync = PositionSync(mock_api)

        mock_api.set_order_callback.assert_called_once()
        callback = mock_api.set_order_callback.call_args[0][0]
        assert callback == sync._internal_callback

    def test_user_callback_registration(self, mock_api):
        """Test that user callback can be registered and is called."""
        from sj_sync.shioaji_compat import OrderState

        mock_api.list_positions.return_value = []
        sync = PositionSync(mock_api)

        # Create a mock user callback
        user_callback = Mock()

        # Register user callback
        sync.set_order_callback(user_callback)

        # Simulate a deal event
        deal_data = {
            "code": "2330",
            "action": "Buy",
            "quantity": 1000,
            "price": 500.0,
            "broker_id": "F002000",
            "account_id": "1234567",
            "order_cond": "Cash",
        }

        # Call internal callback (which should trigger user callback)
        sync._internal_callback(OrderState.StockDeal, deal_data)

        # Verify user callback was called
        user_callback.assert_called_once_with(OrderState.StockDeal, deal_data)

    def test_user_callback_exception_handling(self, mock_api):
        """Test that exceptions in user callback are caught and logged."""
        from sj_sync.shioaji_compat import OrderState
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        mock_api.list_positions.return_value = []

        # Setup mock stock account
        stock_account = create_mock_account("F002000", "1234567", AccountType.Stock)
        mock_api.stock_account = stock_account

        sync = PositionSync(mock_api)

        # Create a callback that raises an exception
        def failing_callback(state, data):
            raise ValueError("Test exception")

        # Register failing callback
        sync.set_order_callback(failing_callback)

        # Simulate a deal event
        deal_data = {
            "code": "2330",
            "action": "Buy",
            "quantity": 1000,
            "price": 500.0,
            "broker_id": "F002000",
            "account_id": "1234567",
            "order_cond": "Cash",
        }

        # Call internal callback - should not raise exception
        sync._internal_callback(OrderState.StockDeal, deal_data)

        # Verify position was still updated despite callback error
        positions = sync.list_positions()
        assert len(positions) == 1
        assert positions[0].code == "2330"
        assert positions[0].quantity == 1000


class TestSmartSync:
    """Test smart sync feature with sync_threshold."""

    def test_sync_threshold_disabled_always_use_local(self, mock_api, sample_stock_pnl):
        """Test sync_threshold=0 always uses local positions."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [sample_stock_pnl]
        mock_api.stock_account = account

        # sync_threshold=0 (default, disabled)
        sync = PositionSync(mock_api, sync_threshold=0)

        # Clear the initialization call
        mock_api.list_positions.reset_mock()

        # list_positions should use local without querying API
        positions = sync.list_positions()

        # Should not call API again
        mock_api.list_positions.assert_not_called()

        assert len(positions) == 1
        assert positions[0].code == "2330"

    def test_sync_threshold_in_unstable_period_use_local(
        self, mock_api, sample_stock_pnl
    ):
        """Test using local positions within threshold after deal."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [sample_stock_pnl]
        mock_api.stock_account = account

        # Enable smart sync with 5 second threshold
        sync = PositionSync(mock_api, sync_threshold=5)

        # Simulate a deal event
        deal = create_stock_deal(account, "2330", "Buy", 1, 500.0)
        sync.on_order_deal_event(OrderState.StockDeal, deal)

        # Clear the initialization call
        mock_api.list_positions.reset_mock()

        # Immediately after deal, should use local (within unstable period)
        positions = sync.list_positions()

        # Should not call API
        mock_api.list_positions.assert_not_called()

        assert len(positions) == 1

    def test_sync_threshold_in_stable_period_query_api(
        self, mock_api, sample_stock_pnl
    ):
        """Test querying API after threshold period."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        import datetime

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [sample_stock_pnl]
        mock_api.stock_account = account

        # Enable smart sync with 1 second threshold
        sync = PositionSync(mock_api, sync_threshold=1)

        # Manually set last deal time to 2 seconds ago (beyond threshold)
        account_key = sync._get_account_key(account)  # type: ignore[arg-type]
        sync._last_deal_time[account_key] = (
            datetime.datetime.now() - datetime.timedelta(seconds=2)
        )

        # Clear the initialization call
        mock_api.list_positions.reset_mock()

        # After threshold, should query API
        positions = sync.list_positions()

        # Should call API
        mock_api.list_positions.assert_called_once()

        assert len(positions) == 1

    def test_sync_threshold_no_previous_deals_query_api(
        self, mock_api, sample_stock_pnl
    ):
        """Test querying API when no previous deals recorded."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [sample_stock_pnl]
        mock_api.stock_account = account

        # Enable smart sync
        sync = PositionSync(mock_api, sync_threshold=30)

        # Clear the initialization call
        mock_api.list_positions.reset_mock()

        # No deals yet, should query API (not in unstable period)
        positions = sync.list_positions()

        # Should call API
        mock_api.list_positions.assert_called_once()

        assert len(positions) == 1

    def test_background_sync_with_inconsistent_positions(
        self, mock_api, sample_stock_pnl
    ):
        """Test background sync detects and updates inconsistent positions."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        from sj_sync.shioaji_compat import SjStockPosition

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.stock_account = account

        # Initialize with one position
        mock_api.list_positions.return_value = [sample_stock_pnl]
        sync = PositionSync(mock_api, sync_threshold=1)

        # Set last deal time to past threshold
        import datetime

        account_key = sync._get_account_key(account)  # type: ignore[arg-type]
        sync._last_deal_time[account_key] = (
            datetime.datetime.now() - datetime.timedelta(seconds=2)
        )

        # API returns different quantity (inconsistency)
        inconsistent_pnl = Mock(spec=SjStockPosition)
        inconsistent_pnl.code = "2330"
        inconsistent_pnl.direction = Action.Buy
        inconsistent_pnl.quantity = 15  # Different from local (11)
        inconsistent_pnl.yd_quantity = 10
        inconsistent_pnl.cond = StockOrderCond.Cash

        mock_api.list_positions.return_value = [inconsistent_pnl]
        mock_api.list_trades.return_value = []  # No trades today

        # Query API - should trigger background sync
        positions = sync.list_positions()

        # Wait for background thread to complete
        sync._executor.shutdown(wait=True)

        # Local positions should eventually be updated from API
        # (Note: In real scenario, this happens asynchronously)
        assert len(positions) == 1
        assert positions[0].quantity == 15  # API value returned immediately

    def test_futures_position_direct_update_from_api(
        self, mock_api, sample_futures_pnl
    ):
        """Test futures positions are directly updated from API."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        import datetime

        account = create_mock_account("9100", "FUTOPT", AccountType.Future)
        mock_api.list_accounts.return_value = [account]
        mock_api.futopt_account = account
        mock_api.list_positions.return_value = [sample_futures_pnl]

        # Enable smart sync
        sync = PositionSync(mock_api, sync_threshold=1)

        # Set last deal time to past threshold
        account_key = sync._get_account_key(account)  # type: ignore[arg-type]
        sync._last_deal_time[account_key] = (
            datetime.datetime.now() - datetime.timedelta(seconds=2)
        )

        # Clear the initialization call
        mock_api.list_positions.reset_mock()

        # Query should update futures directly from API
        positions = sync.list_positions(account=account)  # type: ignore[arg-type]

        # Should call API
        mock_api.list_positions.assert_called_once()

        # Wait for background thread
        sync._executor.shutdown(wait=True)

        assert len(positions) == 1
        assert isinstance(positions[0], FuturesPosition)

    def test_api_query_failure_fallback_to_local(self, mock_api, sample_stock_pnl):
        """Test fallback to local positions when API query fails."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        import datetime

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [sample_stock_pnl]
        mock_api.stock_account = account

        # Enable smart sync
        sync = PositionSync(mock_api, sync_threshold=1)

        # Set last deal time to past threshold
        account_key = sync._get_account_key(account)  # type: ignore[arg-type]
        sync._last_deal_time[account_key] = (
            datetime.datetime.now() - datetime.timedelta(seconds=2)
        )

        # Make API query fail
        mock_api.list_positions.side_effect = Exception("API Error")

        # Should fallback to local positions without crashing
        positions = sync.list_positions()

        # Should still return local positions
        assert len(positions) == 1
        assert positions[0].code == "2330"

    def test_get_default_account_no_accounts(self, mock_api):
        """Test _get_default_account when no accounts available."""
        # No stock_account or futopt_account
        mock_api.list_accounts.return_value = []
        mock_api.stock_account = None
        mock_api.futopt_account = None

        sync = PositionSync(mock_api, sync_threshold=0)

        # Should return None when no accounts
        result = sync._get_default_account()
        assert result is None

    def test_get_default_account_only_futopt(self, mock_api):
        """Test _get_default_account when only futopt_account exists."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        futopt_account = create_mock_account("9100", "FUTOPT", AccountType.Future)

        mock_api.list_accounts.return_value = [futopt_account]
        mock_api.stock_account = None
        mock_api.futopt_account = futopt_account

        sync = PositionSync(mock_api, sync_threshold=0)

        # Should return futopt_account when no stock_account
        result = sync._get_default_account()
        assert result == futopt_account

    def test_initialize_positions_api_error(self, mock_api):
        """Test _initialize_positions handles API errors gracefully."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        # Make list_positions raise an exception
        mock_api.list_positions.side_effect = Exception("API Connection Error")
        mock_api.stock_account = account

        # Should not crash, just log warning and continue
        sync = PositionSync(mock_api, sync_threshold=0)

        # Positions should be empty since API call failed
        positions = sync.list_positions()
        assert len(positions) == 0

    def test_in_unstable_period_no_default_account(self, mock_api):
        """Test _in_unstable_period when no default account exists."""
        mock_api.list_accounts.return_value = []
        mock_api.stock_account = None
        mock_api.futopt_account = None

        sync = PositionSync(mock_api, sync_threshold=30)

        # Should return False (not in unstable period) when no account
        result = sync._in_unstable_period(account=None)
        assert result is False

    def test_query_and_check_positions_no_default_account(self, mock_api):
        """Test _query_and_check_positions when no default account."""
        mock_api.list_accounts.return_value = []
        mock_api.stock_account = None
        mock_api.futopt_account = None

        sync = PositionSync(mock_api, sync_threshold=30)

        # Should return empty list and log warning
        positions = sync._query_and_check_positions(account=None)
        assert positions == []

    def test_background_check_and_sync_exception_handling(
        self, mock_api, sample_stock_pnl
    ):
        """Test _background_check_and_sync handles exceptions gracefully."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        import datetime

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.stock_account = account
        mock_api.list_positions.return_value = [sample_stock_pnl]

        sync = PositionSync(mock_api, sync_threshold=1)

        # Set last deal time to past threshold
        account_key = sync._get_account_key(account)  # type: ignore[arg-type]
        sync._last_deal_time[account_key] = (
            datetime.datetime.now() - datetime.timedelta(seconds=2)
        )

        # Make _compare_and_sync_stock raise an exception by mocking list_trades
        mock_api.list_trades.side_effect = Exception("Background sync error")

        # Query API - should trigger background sync
        positions = sync.list_positions()

        # Wait for background thread to complete
        sync._executor.shutdown(wait=True)

        # Should not crash - exception should be caught and logged
        assert len(positions) == 1

    def test_handle_inconsistencies_all_types(self, mock_api, sample_stock_pnl):
        """Test _handle_inconsistencies_stock with all inconsistency types."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        from sj_sync.shioaji_compat import SjStockPosition
        import datetime

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.stock_account = account

        # Initialize with one position (2330)
        mock_api.list_positions.return_value = [sample_stock_pnl]
        sync = PositionSync(mock_api, sync_threshold=1)

        # Set last deal time to past threshold
        account_key = sync._get_account_key(account)  # type: ignore[arg-type]
        sync._last_deal_time[account_key] = (
            datetime.datetime.now() - datetime.timedelta(seconds=2)
        )

        # Create API positions with:
        # - mismatch: 2330 with different quantity
        # - missing_local: 2454 not in local
        # - missing_api: local has 1101 not in API
        inconsistent_pnl = Mock(spec=SjStockPosition)
        inconsistent_pnl.code = "2330"
        inconsistent_pnl.direction = Action.Buy
        inconsistent_pnl.quantity = 20  # Different from local
        inconsistent_pnl.yd_quantity = 15
        inconsistent_pnl.cond = StockOrderCond.Cash

        new_pnl = Mock(spec=SjStockPosition)
        new_pnl.code = "2454"
        new_pnl.direction = Action.Buy
        new_pnl.quantity = 5
        new_pnl.yd_quantity = 5
        new_pnl.cond = StockOrderCond.Cash

        # Add a position to local that's not in API
        sync._stock_positions[account_key][("1101", StockOrderCond.Cash)] = (
            StockPosition(
                code="1101",
                direction=Action.Buy,
                quantity=3,
                yd_quantity=3,
                yd_offset_quantity=0,
                cond=StockOrderCond.Cash,
            )
        )

        mock_api.list_positions.return_value = [inconsistent_pnl, new_pnl]
        mock_api.list_trades.return_value = []

        # Query API - should trigger background sync with all three types
        positions = sync.list_positions()

        # Wait for background thread to complete
        sync._executor.shutdown(wait=True)

        # All inconsistencies should be logged and synced
        assert len(positions) == 2  # API positions returned

    def test_load_and_sum_today_trades_with_non_stock_orders(
        self, mock_api, sample_stock_pnl
    ):
        """Test _load_and_sum_today_trades filters non-stock orders."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)

        # Create mock trades with various edge cases
        from sj_sync.shioaji_compat import Status

        # Trade 1: Filled stock order (should be included)
        trade1 = Mock()
        trade1.status.status = Status.Filled
        trade1.status.deal_quantity = 5
        trade1.order.account.broker_id = "9100"
        trade1.order.account.account_id = "1234567"
        trade1.order.order_cond = StockOrderCond.Cash
        trade1.order.action = Action.Buy
        trade1.contract.code = "2330"

        # Trade 2: Non-filled order (should be skipped)
        trade2 = Mock()
        trade2.status.status = Status.Cancelled
        trade2.status.deal_quantity = 0
        trade2.order.account.broker_id = "9100"
        trade2.order.account.account_id = "1234567"
        trade2.order.order_cond = StockOrderCond.Cash
        trade2.order.action = Action.Buy
        trade2.contract.code = "2330"

        # Trade 3: Different account (should be skipped)
        trade3 = Mock()
        trade3.status.status = Status.Filled
        trade3.status.deal_quantity = 3
        trade3.order.account.broker_id = "9999"
        trade3.order.account.account_id = "9999999"
        trade3.order.order_cond = StockOrderCond.Cash
        trade3.order.action = Action.Buy
        trade3.contract.code = "2330"

        # Trade 4: Zero deal quantity (should be skipped)
        trade4 = Mock()
        trade4.status.status = Status.Filled
        trade4.status.deal_quantity = 0
        trade4.order.account.broker_id = "9100"
        trade4.order.account.account_id = "1234567"
        trade4.order.order_cond = StockOrderCond.Cash
        trade4.order.action = Action.Buy
        trade4.contract.code = "2330"

        # Trade 5: Futures order (no order_cond, should be skipped)
        trade5 = Mock()
        trade5.status.status = Status.Filled
        trade5.status.deal_quantity = 1
        trade5.order.account.broker_id = "9100"
        trade5.order.account.account_id = "1234567"
        trade5.order.action = Action.Buy
        trade5.contract.code = "TXFJ4"
        # No order_cond attribute

        # Trade 6: AttributeError (should be skipped)
        trade6 = Mock()
        trade6.status.status = Status.Filled
        trade6.status.deal_quantity = 2
        # Missing account attribute will raise AttributeError

        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [sample_stock_pnl]
        mock_api.list_trades.return_value = [
            trade1,
            trade2,
            trade3,
            trade4,
            trade5,
            trade6,
        ]
        mock_api.stock_account = account

        sync = PositionSync(mock_api, sync_threshold=0)

        # Should handle all edge cases without crashing
        # Only trade1 should be counted
        positions = sync.list_positions()
        assert len(positions) == 1

    def test_sync_from_api_all_accounts(self, mock_api, sample_stock_pnl):
        """Test sync_from_api() without account parameter syncs all accounts."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        stock_account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [stock_account]
        mock_api.stock_account = stock_account
        mock_api.list_positions.return_value = [sample_stock_pnl]
        mock_api.list_trades.return_value = []

        sync = PositionSync(mock_api)

        # Initial position
        positions = sync.list_positions()
        assert len(positions) == 1
        assert positions[0].quantity == 10

        # Modify local position
        account_key = sync._get_account_key(stock_account)
        sync._stock_positions[account_key][
            ("2330", StockOrderCond.Cash)
        ].quantity = 2000

        # Sync from API should reset to API value
        sync.sync_from_api()

        positions = sync.list_positions()
        assert len(positions) == 1
        assert positions[0].quantity == 10  # Reset to API value

    def test_sync_from_api_specific_account(self, mock_api, sample_stock_pnl):
        """Test sync_from_api() with specific account parameter."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        stock_account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [stock_account]
        mock_api.stock_account = stock_account
        mock_api.list_positions.return_value = [sample_stock_pnl]
        mock_api.list_trades.return_value = []

        sync = PositionSync(mock_api)

        # Modify local position
        account_key = sync._get_account_key(stock_account)
        sync._stock_positions[account_key][
            ("2330", StockOrderCond.Cash)
        ].quantity = 2000

        # Sync specific account from API
        sync.sync_from_api(account=stock_account)

        positions = sync.list_positions()
        assert len(positions) == 1
        assert positions[0].quantity == 10  # Reset to API value

    def test_deal_during_api_query_uses_local_positions(
        self, mock_api, sample_stock_pnl
    ):
        """Test that deals occurring during API query cause return of local positions."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        from sj_sync.shioaji_compat import OrderState
        import datetime

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.stock_account = account
        mock_api.list_positions.return_value = [sample_stock_pnl]

        sync = PositionSync(mock_api, sync_threshold=1)

        # Set last deal time to past threshold so it will query API
        account_key = sync._get_account_key(account)
        sync._last_deal_time[account_key] = (
            datetime.datetime.now() - datetime.timedelta(seconds=2)
        )

        # Add a local position different from API
        from sj_sync.shioaji_compat import StockOrderCond

        sync._stock_positions[account_key] = {
            ("2330", StockOrderCond.Cash): sync._stock_positions[account_key][
                ("2330", StockOrderCond.Cash)
            ]
        }
        sync._stock_positions[account_key][
            ("2330", StockOrderCond.Cash)
        ].quantity = 2000

        # Simulate deal occurring during API query
        def mock_list_positions_with_deal(*_args, **_kwargs):
            # Simulate a deal happening during the query
            deal_data = {
                "code": "2330",
                "action": "Buy",
                "quantity": 500,
                "price": 500.0,
                "broker_id": "9100",
                "account_id": "1234567",
                "order_cond": "Cash",
            }
            sync._internal_callback(OrderState.StockDeal, deal_data)
            return [sample_stock_pnl]

        mock_api.list_positions.side_effect = mock_list_positions_with_deal

        # Query positions - should detect deal and use local
        positions = sync.list_positions()

        # Should return local positions (2500) not API positions (1000)
        assert len(positions) == 1
        assert positions[0].quantity == 2500  # 2000 + 500 from deal during query


class TestYdOffsetExposure:
    """Test that yd_offset_quantity and yd_remaining_quantity are exposed on
    public StockPosition."""

    def test_stock_position_remaining_computed(self):
        """yd_remaining_quantity = yd_quantity - yd_offset_quantity."""
        pos = StockPosition(
            code="2330",
            direction=Action.Buy,
            quantity=10,
            yd_quantity=10,
            yd_offset_quantity=3,
        )
        assert pos.yd_remaining_quantity == 7

    def test_stock_position_remaining_default_zero_offset(self):
        """With no offset, remaining equals yd_quantity."""
        pos = StockPosition(
            code="2330",
            direction=Action.Buy,
            quantity=10,
            yd_quantity=10,
        )
        assert pos.yd_offset_quantity == 0
        assert pos.yd_remaining_quantity == 10

    def test_stock_position_dump_includes_both_fields(self):
        """model_dump() and JSON include both yd_offset_quantity and yd_remaining_quantity."""
        pos = StockPosition(
            code="2330",
            direction=Action.Buy,
            quantity=10,
            yd_quantity=10,
            yd_offset_quantity=4,
        )
        dumped = pos.model_dump()
        assert dumped["yd_offset_quantity"] == 4
        assert dumped["yd_remaining_quantity"] == 6

        json_str = pos.model_dump_json()
        assert "yd_offset_quantity" in json_str
        assert "yd_remaining_quantity" in json_str

    def test_stock_position_remaining_not_settable(self):
        """Passing yd_remaining_quantity to constructor is silently ignored;
        the computed value is still derived from yd_quantity - yd_offset_quantity."""
        pos = StockPosition(
            code="2330",
            direction=Action.Buy,
            quantity=10,
            yd_quantity=10,
            yd_offset_quantity=2,
            yd_remaining_quantity=999,  # type: ignore[call-arg]
        )
        assert pos.yd_remaining_quantity == 8  # 10 - 2, not 999

    def test_stock_position_offset_affects_equality(self):
        """yd_offset_quantity is a real field, so it participates in __eq__."""
        a = StockPosition(
            code="2330",
            direction=Action.Buy,
            quantity=10,
            yd_quantity=10,
            yd_offset_quantity=3,
        )
        b = StockPosition(
            code="2330",
            direction=Action.Buy,
            quantity=10,
            yd_quantity=10,
            yd_offset_quantity=5,
        )
        assert a != b

    def test_list_positions_exposes_yd_offset_after_init(self, mock_api):
        """After initialization that computes yd_offset from today's trades,
        list_positions() returns positions with the calculated yd_offset_quantity."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        from sj_sync.shioaji_compat import SjStockPosition

        account = create_mock_account("9100", "1234567", AccountType.Stock)

        pnl = Mock(spec=SjStockPosition)
        pnl.code = "2330"
        pnl.direction = Action.Buy
        pnl.quantity = 7
        pnl.yd_quantity = 10
        pnl.cond = StockOrderCond.Cash

        # Today sold 3 lots of yesterday's holding -> yd_offset should be 3
        sold_trade = Mock()
        sold_trade.contract = Mock()
        sold_trade.contract.code = "2330"
        sold_trade.order = Mock()
        sold_trade.order.account = account
        sold_trade.order.order_cond = StockOrderCond.Cash
        sold_trade.order.action = Action.Sell
        sold_trade.status = Mock()
        from sj_sync.shioaji_compat import Status

        sold_trade.status.status = Status.Filled
        sold_trade.status.deal_quantity = 3

        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [pnl]
        mock_api.list_trades.return_value = [sold_trade]
        mock_api.stock_account = account

        sync = PositionSync(mock_api)
        positions = sync.list_positions()

        assert len(positions) == 1
        assert positions[0].yd_quantity == 10
        assert positions[0].yd_offset_quantity == 3
        assert positions[0].yd_remaining_quantity == 7

    def test_yd_offset_updates_on_normal_trading_offset_deal(self, mock_api):
        """Normal-trading opposite-direction deal updates yd_offset_quantity,
        and the public position reflects it."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        from sj_sync.shioaji_compat import SjStockPosition

        account = create_mock_account("9100", "1234567", AccountType.Stock)

        # Yesterday's MarginTrading buy of 10
        pnl = Mock(spec=SjStockPosition)
        pnl.code = "2330"
        pnl.direction = Action.Buy
        pnl.quantity = 10
        pnl.yd_quantity = 10
        pnl.cond = StockOrderCond.MarginTrading

        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [pnl]
        mock_api.list_trades.return_value = []
        mock_api.stock_account = account

        sync = PositionSync(mock_api)

        # MarginTrading sell of 4 (closes 4 of yesterday's position)
        sell_deal = create_stock_deal(
            account, "2330", "Sell", 4, 510.0, "MarginTrading"
        )
        sync.on_order_deal_event(OrderState.StockDeal, sell_deal)

        positions = sync.list_positions()
        assert len(positions) == 1
        assert positions[0].quantity == 6
        assert positions[0].yd_quantity == 10
        assert positions[0].yd_offset_quantity == 4
        assert positions[0].yd_remaining_quantity == 6

    def test_convert_api_positions_no_trades_yields_zero_offset(self, mock_api):
        """In stable-period API path with no today's trades, yd_offset_quantity
        is correctly 0 even when the position has no local entry."""
        import datetime
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        from sj_sync.shioaji_compat import SjStockPosition

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.stock_account = account

        # Initialize with empty local
        mock_api.list_positions.return_value = []
        sync = PositionSync(mock_api, sync_threshold=1)

        # Force stable-period: simulate last deal in distant past
        account_key = sync._get_account_key(account)  # type: ignore[arg-type]
        sync._last_deal_time[account_key] = (
            datetime.datetime.now() - datetime.timedelta(seconds=10)
        )

        # API now returns a position not present locally
        pnl = Mock(spec=SjStockPosition)
        pnl.code = "2330"
        pnl.direction = Action.Buy
        pnl.quantity = 10
        pnl.yd_quantity = 10
        pnl.cond = StockOrderCond.Cash
        mock_api.list_positions.return_value = [pnl]
        mock_api.list_trades.return_value = []

        positions = sync.list_positions()
        sync._executor.shutdown(wait=True)

        assert len(positions) == 1
        assert positions[0].yd_offset_quantity == 0
        assert positions[0].yd_remaining_quantity == 10

    def test_convert_api_positions_computes_offset_when_local_missing(self, mock_api):
        """In stable-period API path, when API has a (code, cond) that local
        does NOT, yd_offset_quantity is still computed correctly from today's
        trades — there is no misleading fallback to 0."""
        import datetime
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        from sj_sync.shioaji_compat import SjStockPosition
        from sj_sync.shioaji_compat import Status

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.stock_account = account

        # Initialize with empty local
        mock_api.list_positions.return_value = []
        sync = PositionSync(mock_api, sync_threshold=1)

        # Force stable-period
        account_key = sync._get_account_key(account)  # type: ignore[arg-type]
        sync._last_deal_time[account_key] = (
            datetime.datetime.now() - datetime.timedelta(seconds=10)
        )

        # API now returns a position not present locally
        pnl = Mock(spec=SjStockPosition)
        pnl.code = "2330"
        pnl.direction = Action.Buy
        pnl.quantity = 7
        pnl.yd_quantity = 10
        pnl.cond = StockOrderCond.Cash
        mock_api.list_positions.return_value = [pnl]

        # Today sold 3 lots of yesterday's holding
        sold_trade = Mock()
        sold_trade.contract = Mock()
        sold_trade.contract.code = "2330"
        sold_trade.order = Mock()
        sold_trade.order.account = account
        sold_trade.order.order_cond = StockOrderCond.Cash
        sold_trade.order.action = Action.Sell
        sold_trade.status = Mock()
        sold_trade.status.status = Status.Filled
        sold_trade.status.deal_quantity = 3
        mock_api.list_trades.return_value = [sold_trade]

        positions = sync.list_positions()
        sync._executor.shutdown(wait=True)

        assert len(positions) == 1
        # Even though local had no entry, offset is correctly derived from trades
        assert positions[0].yd_offset_quantity == 3
        assert positions[0].yd_remaining_quantity == 7

    def test_convert_api_positions_computes_offset_from_trades(self, mock_api):
        """In stable-period API path, yd_offset_quantity is derived from
        today's filled trades (not from any cached local value)."""
        import datetime
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        from sj_sync.shioaji_compat import SjStockPosition
        from sj_sync.shioaji_compat import Status

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.stock_account = account

        # Initialize with a position that has yd_offset=2 (today sold 2)
        pnl_init = Mock(spec=SjStockPosition)
        pnl_init.code = "2330"
        pnl_init.direction = Action.Buy
        pnl_init.quantity = 8
        pnl_init.yd_quantity = 10
        pnl_init.cond = StockOrderCond.Cash

        sold_trade = Mock()
        sold_trade.contract = Mock()
        sold_trade.contract.code = "2330"
        sold_trade.order = Mock()
        sold_trade.order.account = account
        sold_trade.order.order_cond = StockOrderCond.Cash
        sold_trade.order.action = Action.Sell
        sold_trade.status = Mock()
        sold_trade.status.status = Status.Filled
        sold_trade.status.deal_quantity = 2

        mock_api.list_positions.return_value = [pnl_init]
        mock_api.list_trades.return_value = [sold_trade]

        sync = PositionSync(mock_api, sync_threshold=1)

        # Force stable-period
        account_key = sync._get_account_key(account)  # type: ignore[arg-type]
        sync._last_deal_time[account_key] = (
            datetime.datetime.now() - datetime.timedelta(seconds=10)
        )

        # Same (code, cond) returned by API on the next query
        positions = sync.list_positions()
        sync._executor.shutdown(wait=True)

        assert len(positions) == 1
        assert positions[0].yd_offset_quantity == 2
        assert positions[0].yd_remaining_quantity == 8

    def test_list_positions_returns_copies_not_references(self, mock_api):
        """Mutating a position returned by list_positions() must not corrupt
        internal state — and the deal-callback mutation must not retroactively
        change a previously-returned snapshot."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        from sj_sync.shioaji_compat import SjStockPosition

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        pnl = Mock(spec=SjStockPosition)
        pnl.code = "2330"
        pnl.direction = Action.Buy
        pnl.quantity = 10
        pnl.yd_quantity = 10
        pnl.cond = StockOrderCond.Cash

        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [pnl]
        mock_api.list_trades.return_value = []
        mock_api.stock_account = account

        sync = PositionSync(mock_api)

        snapshot = sync.list_positions()
        assert snapshot[0].quantity == 10

        # Mutate the returned snapshot
        snapshot[0].quantity = 999
        snapshot[0].yd_offset_quantity = 999

        # Internal cache must be untouched
        fresh = sync.list_positions()
        assert fresh[0].quantity == 10
        assert fresh[0].yd_offset_quantity == 0

        # And a deal that mutates the cached object must NOT change the old snapshot
        sell_deal = create_stock_deal(account, "2330", "Sell", 4, 510.0, "Cash")
        sync.on_order_deal_event(OrderState.StockDeal, sell_deal)
        # snapshot was taken before the deal — should still reflect the old quantity
        assert snapshot[0].quantity == 999  # untouched (it was mutated locally only)
        # but a new list_positions() call sees the deal effect
        after = sync.list_positions()
        assert after[0].quantity == 6
        assert after[0].yd_offset_quantity == 4

    def test_day_trade_margin_short_yd_offset_unchanged(self, mock_api):
        """Margin↔Short day trade offsets only TODAY's quantity. yesterday's
        position (and its yd_offset_quantity) must not change."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        from sj_sync.shioaji_compat import SjStockPosition

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        # Yesterday's MarginTrading buy of 5
        pnl = Mock(spec=SjStockPosition)
        pnl.code = "2330"
        pnl.direction = Action.Buy
        pnl.quantity = 5
        pnl.yd_quantity = 5
        pnl.cond = StockOrderCond.MarginTrading

        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [pnl]
        mock_api.list_trades.return_value = []
        mock_api.stock_account = account

        sync = PositionSync(mock_api)

        # Today MarginTrading Buy +3 (creates today's portion)
        sync.on_order_deal_event(
            OrderState.StockDeal,
            create_stock_deal(account, "2330", "Buy", 3, 510.0, "MarginTrading"),
        )
        # Today ShortSelling Sell 2 → day-trade offset against today's margin portion
        sync.on_order_deal_event(
            OrderState.StockDeal,
            create_stock_deal(account, "2330", "Sell", 2, 511.0, "ShortSelling"),
        )

        positions = sync.list_positions()
        margin = [p for p in positions if p.cond == StockOrderCond.MarginTrading][0]
        # Margin: 5 (yd) + 3 (today) - 2 (day-trade offset of today's) = 6
        assert margin.quantity == 6
        # yd_offset_quantity must NOT have changed; only today's portion was offset
        assert margin.yd_quantity == 5
        assert margin.yd_offset_quantity == 0
        assert margin.yd_remaining_quantity == 5

    def test_cash_day_trade_remainder_creates_new_position(self, mock_api):
        """Cash day trade where today's quantity is exhausted leaves a
        remainder that creates a NEW opposite-direction position with
        yd_offset_quantity=0 (it cannot offset yesterday)."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = []
        mock_api.list_trades.return_value = []
        mock_api.stock_account = account

        sync = PositionSync(mock_api)

        # Today Cash Buy 5 (today-only position, no yesterday)
        sync.on_order_deal_event(
            OrderState.StockDeal,
            create_stock_deal(account, "2330", "Buy", 5, 500.0, "Cash"),
        )
        # Today Cash Sell 8: offsets 5 of today's, remainder 3 becomes new Sell
        sync.on_order_deal_event(
            OrderState.StockDeal,
            create_stock_deal(account, "2330", "Sell", 8, 510.0, "Cash"),
        )

        positions = sync.list_positions()
        assert len(positions) == 1
        pos = positions[0]
        assert pos.direction == Action.Sell
        assert pos.quantity == 3
        # New position cannot have yesterday context
        assert pos.yd_quantity == 0
        assert pos.yd_offset_quantity == 0
        assert pos.yd_remaining_quantity == 0

    def test_yd_offset_full_close_removes_position(self, mock_api):
        """When a normal-trading offset closes the position completely, the
        position is removed from local; no entry remains."""
        from tests.conftest import create_mock_account
        from sj_sync.shioaji_compat import AccountType
        from sj_sync.shioaji_compat import SjStockPosition

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        pnl = Mock(spec=SjStockPosition)
        pnl.code = "2330"
        pnl.direction = Action.Buy
        pnl.quantity = 4
        pnl.yd_quantity = 4
        pnl.cond = StockOrderCond.MarginTrading

        mock_api.list_accounts.return_value = [account]
        mock_api.list_positions.return_value = [pnl]
        mock_api.list_trades.return_value = []
        mock_api.stock_account = account

        sync = PositionSync(mock_api)

        # MarginTrading Sell 4 closes the entire yesterday position
        sync.on_order_deal_event(
            OrderState.StockDeal,
            create_stock_deal(account, "2330", "Sell", 4, 510.0, "MarginTrading"),
        )

        positions = sync.list_positions()
        assert positions == []

    def test_stock_position_dump_roundtrip_ignores_computed(self):
        """model_dump_json() includes yd_remaining_quantity but feeding the
        dumped dict back into the constructor ignores the computed field
        (the reconstructed instance still computes it from the real fields)."""
        original = StockPosition(
            code="2330",
            direction=Action.Buy,
            quantity=10,
            yd_quantity=10,
            yd_offset_quantity=4,
        )
        dumped = original.model_dump()
        assert dumped["yd_remaining_quantity"] == 6

        # Tamper with the computed field in the dumped dict
        dumped["yd_remaining_quantity"] = 999

        # Reconstruct — computed field input is silently ignored
        reconstructed = StockPosition(**dumped)
        assert reconstructed.yd_remaining_quantity == 6
        assert reconstructed == original


class TestNormalizeCompatibility:
    def test_normalize_direction_supports_instances_attrs_and_legacy_lookup(
        self, mock_api, monkeypatch
    ):
        class FakeAction:
            Buy = "buy-attr"
            Sell = "sell-attr"

            def __class_getitem__(cls, key):
                if key == "LegacyBuy":
                    return "legacy-buy"
                raise KeyError(key)

        direction = FakeAction()
        monkeypatch.setattr("sj_sync.position_sync.Action", FakeAction)

        sync = PositionSync(mock_api)

        assert sync._normalize_direction(direction) is direction
        assert sync._normalize_direction("Buy") == "buy-attr"
        assert sync._normalize_direction("sell") == "sell-attr"
        assert sync._normalize_direction("LegacyBuy") == "legacy-buy"

    def test_normalize_cond_supports_instances_attrs_legacy_lookup_and_default(
        self, mock_api, monkeypatch
    ):
        class FakeStockOrderCond:
            Cash = "cash-attr"
            MarginTrading = "margin-attr"

            def __class_getitem__(cls, key):
                if key == "LegacyCond":
                    return "legacy-cond"
                raise KeyError(key)

        cond = FakeStockOrderCond()
        monkeypatch.setattr("sj_sync.position_sync.StockOrderCond", FakeStockOrderCond)

        sync = PositionSync(mock_api)

        assert sync._normalize_cond(cond) is cond
        assert sync._normalize_cond("MarginTrading") == "margin-attr"
        assert sync._normalize_cond("LegacyCond") == "legacy-cond"
        assert sync._normalize_cond("InvalidCond") == "cash-attr"


class TestWholeLotStockDeals:
    """Whole-lot deals give the same quantity as the server would show."""

    @staticmethod
    def make_sync(mock_api, quantity=0, **options):
        from sj_sync.shioaji_compat import AccountType
        from tests.conftest import create_mock_account

        account = create_mock_account("9100", "1234567", AccountType.Stock)
        mock_api.list_accounts.return_value = [account]
        mock_api.stock_account = account
        mock_api.list_trades.return_value = []

        def positions(unit=None, **_kwargs):
            if not quantity:
                return []
            position = Mock(spec=SjStockPosition)
            position.code = "2330"
            position.direction = Action.Buy
            position.quantity = quantity * (1000 if unit == Unit.Share else 1)
            position.yd_quantity = position.quantity
            position.cond = StockOrderCond.Cash
            return [position]

        mock_api.list_positions.side_effect = positions
        return PositionSync(mock_api, **options), account

    @staticmethod
    def deal(sync, account, action, quantity, cond="Cash"):
        sync.on_order_deal_event(
            OrderState.StockDeal,
            create_stock_deal(account, "2330", action, quantity, 500.0, cond),
        )

    @pytest.mark.parametrize("sold, left", [(1, 2), (2, 1), (3, 0)])
    def test_one_sell_closes_today_and_yesterday(self, mock_api, sold, left):
        sync, account = self.make_sync(mock_api, quantity=2)
        self.deal(sync, account, "Buy", 1)
        self.deal(sync, account, "Sell", sold)
        positions = sync.list_positions()
        assert sum(p.quantity for p in positions) == left
        assert all(p.direction == Action.Buy for p in positions)
        assert all(p.yd_remaining_quantity == left for p in positions)

    def test_random_cash_deals_match_the_net_quantity(self, mock_api):
        generator = random.Random(1230)
        for _ in range(300):
            start = net = generator.randint(0, 5)
            sync, account = self.make_sync(mock_api, quantity=start)
            deals = []
            for _ in range(generator.randint(1, 12)):
                action = generator.choice(["Buy", "Sell"])
                quantity = generator.randint(1, 4)
                deals.append((action, quantity))
                self.deal(sync, account, action, quantity)
                net += quantity if action == "Buy" else -quantity
                local = sum(
                    p.quantity if p.direction == Action.Buy else -p.quantity
                    for p in sync.list_positions()
                )
                assert local == net, (start, deals)
            sync.close()

    def test_query_in_shares_keeps_local_lots(self, mock_api):
        sync, account = self.make_sync(mock_api, quantity=2, sync_threshold=1)
        assert sync.list_positions(unit=Unit.Share)[0].quantity == 2000
        sync.close()  # Waits for the background comparison.
        assert sync._get_local_positions(account)[0].quantity == 2

    @pytest.mark.parametrize("reload_each_time", [False, True])
    def test_random_margin_and_short_deals(self, mock_api, reload_each_time):
        """Margin and short lots, also when the server is asked in between.

        Buying on margin and selling short on the same day offset each other, but
        never touch what was held before. That needs a margin sell or a short cover.
        """
        margin, short = StockOrderCond.MarginTrading, StockOrderCond.ShortSelling
        generator = random.Random(1228)
        for _ in range(200):
            yesterday = {
                margin: generator.randint(0, 3),
                short: generator.randint(0, 3),
            }
            old, new = dict(yesterday), {margin: 0, short: 0}
            trades = []
            sync, account = self.make_sync(mock_api)

            def positions(**_kwargs):
                result = []
                for cond, side in ((margin, Action.Buy), (short, Action.Sell)):
                    if old[cond] + new[cond]:
                        position = Mock(spec=SjStockPosition)
                        position.code, position.cond = "2330", cond
                        position.direction = side
                        position.quantity = old[cond] + new[cond]
                        position.yd_quantity = yesterday[cond]
                        result.append(position)
                return result

            mock_api.list_positions.side_effect = positions
            mock_api.list_trades.side_effect = lambda: list(trades)
            sync.sync_from_api()
            for number in range(generator.randint(1, 10)):
                cond = generator.choice([margin, short])
                other = short if cond is margin else margin
                opening = Action.Buy if cond is margin else Action.Sell
                closing = Action.Sell if cond is margin else Action.Buy
                quantity = generator.randint(1, 3)
                if generator.random() < 0.6:
                    action = opening
                    offset = min(quantity, new[other])
                    new[other] -= offset
                    new[cond] += quantity - offset
                elif old[cond] >= quantity:
                    action = closing
                    old[cond] -= quantity
                else:
                    continue
                deal = SimpleNamespace(seq=str(number), quantity=quantity, ts=number)
                order = SimpleNamespace(
                    id=f"order-{number}",
                    seqno=f"{number + 1:06}",
                    ordno=f"A{number:04}",
                    account=account,
                    order_cond=cond,
                    action=action,
                    order_lot="Common",
                    quantity=quantity,
                )
                status = SimpleNamespace(
                    status=Status.Filled,
                    deal_quantity=quantity,
                    cancel_quantity=0,
                    order_quantity=quantity,
                    modified_price=0,
                    deals=[deal],
                )
                trades.append(
                    SimpleNamespace(
                        order=order,
                        status=status,
                        contract=SimpleNamespace(code="2330"),
                    )
                )
                self.deal(sync, account, action.value, quantity, cond.value)
                if reload_each_time and generator.random() < 0.3:
                    sync.sync_from_api()
                local = {p.cond: p.quantity for p in sync.list_positions()}
                expected = {c: old[c] + new[c] for c in (margin, short)}
                assert local == {c: q for c, q in expected.items() if q}
            sync.close()
