"""Real-time position synchronization for Shioaji."""

from loguru import logger
from typing import (
    AbstractSet,
    Any,
    Set,
    Dict,
    Iterable,
    List,
    Optional,
    Union,
    Tuple,
    TypedDict,
    Literal,
    Callable,
    cast,
)
import copy
import datetime
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from .shioaji_compat import (
    sj,
    Account,
    AccountType,
    Action,
    Deal,
    Future,
    FutureAccount,
    FuturesOrder,
    NativeOrderStatus as OrderStatus,
    Option,
    OrderState,
    SjFuturePosition,
    SjStockPosition,
    Stock,
    StockAccount,
    StockOrder,
    Status,
    StockOrderCond,
    Trade,
    Unit,
)
from .ledger import (
    OrderIdentity,
    TradeLedger,
    deal_seq,
    order_number,
    trade_deals,
    is_past_deal,
    today_quantity,
    trade_snapshot,
    trading_day,
)
from .models import StockPosition, FuturesPosition, AccountDict
from .recovery import (
    MAX_ATTEMPTS,
    RecoveryResult,
    RecoveryScheduler,
    ReportSequenceTracker,
)
from .types import StockDeal, FuturesDeal

# Configure logger: add file handler for sj_sync logs (INFO and above)
# Keep default stderr handler so users can control it with LOGURU_* env vars
logger.add(
    "sj_sync.log",
    rotation="1 day",
    retention="5 days",
    level="INFO",
    format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} - {message}",
)

# Type alias for order deal callback
OrderDealCallback = Callable[[OrderState, Union[StockDeal, FuturesDeal, Dict]], None]


TERMINAL_STATUSES = {Status.Filled, Status.Cancelled, Status.Failed}

# Futures orders from other channels all have this number and hence the same ID.
SHARED_SEQNO = "000000"

# Let the usual late New report or place_order() return before querying.
UNRESOLVED_REPORT_SECONDS = 3.0
# Positions on the server can lag a deal, so do not overwrite right after one.
POSITION_QUIET_SECONDS = 2.0
# An account that keeps trading is queried anyway after this long.
POSITION_WAIT_SECONDS = 10.0
RECHECK_SECONDS = 1.0
# Deals this soon after an unexplained position change may already be in it.
UNEXPLAINED_SECONDS = 60.0
# A position answer that contradicts the reports needs this long without deals.
POSITION_SETTLE_SECONDS = 10.0
MAX_SYNC_ATTEMPTS = 3
# How often to ask again when the last answer is still in doubt.
MAX_CONFIRMATIONS = 3
# How long automatic recovery waits for an answer at first; doubled on failure.
FIRST_TIMEOUT_MS = 5000
# A gap is closed after this many further answers.
GAP_CONFIRMATIONS = 2

Deals = set[Tuple[str, str]]
# Cash lots of a stock never mix with its margin and short ones: (code, is cash).
Book = Tuple[str, bool]
MissedDeals = Dict[Book, Dict[Tuple[str, str], int]]
Positions = Union[
    Dict[Tuple[str, StockOrderCond], StockPosition], Dict[str, FuturesPosition]
]


class StockInconsistency(TypedDict):
    """Stock position inconsistency record."""

    type: Literal["missing_local", "mismatch", "missing_api"]
    code: str
    cond: StockOrderCond
    api: Optional[SjStockPosition]
    local: Optional[StockPosition]


class PositionSync:
    """Synchronize positions in real-time using deal callbacks.

    Usage:
        sync = PositionSync(api)
        # Positions are automatically loaded on init
        positions = sync.list_positions()  # Get all positions
        positions = sync.list_positions(account=api.stock_account)  # Filter by account
    """

    def __init__(self, api: sj.Shioaji, sync_threshold: int = 0, timeout: int = 5000):
        """Initialize PositionSync with Shioaji API instance.

        Automatically loads all positions and registers internal callback.

        Args:
            api: Shioaji API instance
            sync_threshold: Smart sync threshold in seconds
                          - 0: Always use local calculated positions (default)
                          - >0: Use local positions for N seconds after deal,
                                then switch to API and compare
            timeout: API query timeout in milliseconds (default: 5000)
        """
        self.api = api
        self.sync_threshold = sync_threshold
        self.timeout = timeout
        self._user_callback: Optional[OrderDealCallback] = None
        self._live_trade_sync_enabled = self._supports_live_trade_sync()

        # Separate dicts for stock and futures positions
        # Stock: {account_key: {(code, cond): StockPosition}}
        # Futures: {account_key: {code: FuturesPosition}}
        # account_key = broker_id + account_id
        self._stock_positions: Dict[
            str, Dict[Tuple[str, StockOrderCond], StockPosition]
        ] = {}
        self._futures_positions: Dict[str, Dict[str, FuturesPosition]] = {}

        # Native Trade references keyed by (account key, order id).
        self._trades: Dict[Tuple[str, str], Trade] = {}
        self._trade_lock = threading.RLock()
        self._seen_deal_events: set[Tuple[str, str, str]] = set()
        self._projected_deal_events: set[Tuple[str, str, str]] = set()
        self._deferred_deals: Dict[
            Tuple[str, str], Dict[Tuple[str, str, str], Dict]
        ] = {}
        self._pending_new_orders: set[Tuple[str, str]] = set()
        self._discarded_order_keys: set[Tuple[str, str]] = set()
        self._seen_order_events: set[Tuple[str, str, str, float]] = set()
        self._last_order_event_ts: Dict[Tuple[str, str], float] = {}
        self._pending_order_events: Dict[
            Tuple[str, str],
            Dict[Tuple[str, str, str, float], Tuple[OrderState, Dict]],
        ] = {}
        self._trade_sync_closed = threading.Event()
        self._closed = False

        # Missed-report recovery (Shioaji 1.2/1.3 only).
        self._positions_lock = threading.RLock()
        self._position_revisions: Dict[str, int] = {}
        self._last_deal_monotonic: Dict[str, float] = {}
        # Deals already contained in the local positions of each account.
        self._position_deals: Dict[str, Deals] = {}
        # An answer that no known deal explains, waiting to be confirmed.
        self._unconfirmed_positions: Dict[str, Dict[Book, Positions]] = {}
        # Extra queries used to confirm a last answer in doubt, by account.
        self._confirmations: Dict[str, int] = {}
        # When each code was last dealt, by account.
        self._last_code_deal: Dict[str, Dict[str, float]] = {}
        # Stocks whose yesterday offsets came from an incomplete list of Trades.
        self._stale_offsets: Dict[str, Set[Book]] = {}
        self._unexplained_until: Dict[str, float] = {}
        self._position_wait_since: Dict[str, float] = {}
        # What is known about each order, and older objects a user may still hold.
        self._ledgers: Dict[Tuple[str, str], TradeLedger] = {}
        self._loading = True
        # All orders that used an ID, and what tells them apart.
        self._order_keys: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
        self._identities: Dict[Tuple[str, str], OrderIdentity] = {}
        # Accounts whose last position answer may lack deals that Trades have.
        self._suspect_positions: Set[str] = set()
        self._recovery_available = True
        self._recovery_failures: Dict[str, int] = {}
        self._unanswered = threading.local()  # Queries of each thread.
        self._offset_basis = threading.local()  # Deals its last offsets came from.
        # What is known about each order, kept when Shioaji reuses its Trade.
        self._order_facts: Dict[Tuple[str, str], Any] = {}
        self._replaced_trades: Dict[Tuple[str, str], Any] = {}
        self._trade_aliases: Dict[Tuple[str, str], List[Trade]] = {}
        self._report_sequences = ReportSequenceTracker()
        # The connection that each account was last synced on by the caller.
        self._synced_generation: Dict[str, int] = {}
        self._recovery = RecoveryScheduler(
            self._recoverable_account_keys, self._needs_recovery, self._recover_account
        )
        self._restore_event_hook: Optional[Callable[[], None]] = None

        # Track last deal time for smart sync - one timestamp per account
        self._last_deal_time: Dict[str, datetime.datetime] = {}

        # Thread pool executor for background sync tasks
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sync")
        self._trade_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="trade-sync"
        )

        self.api.set_order_callback(self._internal_callback)

        if self._live_trade_sync_enabled:
            self._install_event_hook()
            self._reconcile_trade_references()
        else:
            logger.warning(
                "Live Trade synchronization is disabled for Shioaji "
                f"{getattr(sj, '__version__', 'unknown')}; it is supported only "
                "for Shioaji 1.2.x and 1.3.x."
            )

        # Auto-load positions on init.
        self._initialize_positions()

    @staticmethod
    def _supports_live_trade_sync() -> bool:
        """Return whether the installed Shioaji exposes mutable Trade references."""
        match = re.match(r"^(\d+)\.(\d+)", getattr(sj, "__version__", ""))
        return bool(match and match.group(1) == "1" and match.group(2) in {"2", "3"})

    def _trade_key(self, trade: Trade) -> Tuple[str, str]:
        """Return the stable account/order identity for a Native Trade."""
        return self._resolve_key(self._base_key(trade), self._identity_of(trade), trade)

    def _base_key(self, trade: Trade) -> Tuple[str, str]:
        """Return account and order ID, which several orders can share."""
        order = getattr(trade, "order")
        return self._get_account_key(order.account), self._order_id(
            order.id, getattr(order, "seqno", ""), getattr(order, "ordno", "")
        )

    def _order_id(self, order_id: object, seqno: object, ordno: object) -> str:
        """Return an ID that tells orders with the shared number apart."""
        if self._live_trade_sync_enabled and seqno == SHARED_SEQNO:
            return f"{order_id}#{order_number(ordno)}"
        return str(order_id)

    @staticmethod
    def _is_shared(trade: Trade) -> bool:
        """Return whether Shioaji mixes several orders in this Trade.

        A query answers only one of them, with the deals of the others added.
        """
        return getattr(trade.order, "seqno", "") == SHARED_SEQNO

    def _refresh_trade_references(self) -> None:
        """Merge Native Trade references currently known by Shioaji."""
        try:
            trades = self.api.list_trades()
            with self._trade_lock:
                for trade in trades:
                    if not self._is_shared(trade):
                        self._track_trade(self._trade_key(trade), trade)
        except Exception as e:
            logger.warning(f"Failed to load Trade references: {e}")

    def _track_trade(self, key: Tuple[str, str], trade: Trade) -> None:
        """Track a Trade, keeping objects the user already holds up to date."""
        previous = self._trades.get(key)
        self._trades[key] = trade
        self._replaced_trades.pop(key, None)
        if key not in self._order_facts:
            self._order_facts[key] = self._facts_of(trade)
        if key not in self._ledgers:
            # Only the first load can contain cancels reported before this sync.
            self._ledgers[key] = TradeLedger(trade, known_cancel=self._loading)
        ledger = self._ledgers[key]
        if previous is None or previous is trade:
            if previous is trade and ledger.is_overwritten(trade):
                # The user queried directly, maybe with an older answer.
                ledger.absorb(trade)
                self._write_trade(key, trade, ledger)
            return
        aliases = self._trade_aliases.setdefault(key, [])
        if not any(alias is previous for alias in aliases):
            aliases.append(previous)
        ledger.absorb(trade)
        self._write_trade(key, trade, ledger)

    @staticmethod
    def _identity_of(trade: Trade) -> OrderIdentity:
        """Return the identity that a Trade shows right now."""
        is_stock = isinstance(trade.contract, Stock)
        return OrderIdentity(
            order_number(getattr(trade.order, "ordno", "")),
            PositionSync._side(getattr(trade.order, "action", "")),
            str(trade.contract.code) if is_stock else "",
        )

    @staticmethod
    def _side(action: object) -> str:
        side = PositionSync._enum_value(action)
        return side if side in ("Buy", "Sell") else ""

    def _resolve_key(
        self,
        base: Tuple[str, str],
        identity: OrderIdentity,
        trade: Optional[Trade] = None,
        is_new: bool = False,
    ) -> Tuple[str, str]:
        """Return the key of one order among all orders that used its ID.

        The first order keeps the plain ID. Everything known about it stays under
        its own key, so another order can never change it.

        Args:
            base: Account and order ID
            identity: What the report or Trade tells about the order
            trade: The Trade to find a key for; None for a report
            is_new: Whether this is a New report
        """
        if not self._live_trade_sync_enabled:
            return base
        with self._trade_lock:
            keys = self._order_keys.setdefault(base, [])
            for key in keys:
                # A query may have filled in the order number meanwhile.
                tracked = self._trades.get(key)
                if tracked is not None:
                    current = self._identity_of(tracked)
                    if not self._identities[key].conflicts(current):
                        self._identities[key].learn(current)
            usable = [
                key
                for key in reversed(keys)
                if not self._identities[key].conflicts(identity)
                and (trade is not None or not self._is_past_order(key, is_new))
            ]
            held = [k for k in usable if trade and self._trades.get(k) is trade]
            # The oldest key has the facts if a query shows later that a Trade
            # without a number is an order already known from reports.
            exact = [
                key
                for key in reversed(usable)
                if identity.number
                and self._identities[key].number == identity.number
                and not self._is_past_order(key, False)
            ]
            if held and self._is_past_order(held[0], False):
                exact = []
            found = exact or held
            if not found:
                # Two Trade objects are only the same order if the number says so.
                found = [k for k in usable if trade is None or k not in self._trades]
            if found:
                key = found[0]
                self._identities[key].learn(identity)
            else:
                key = (base[0], f"{base[1]}@{len(keys)}") if keys else base
                keys.append(key)
                self._identities[key] = identity
                if len(keys) > 1:
                    logger.warning(f"Order ID {base[1]} is used by another order")
                    # A query tells the order number if it is still unknown.
                    self._recovery.request(base[0], RECHECK_SECONDS, forced=True)
            if is_new:
                for other in keys:
                    if other != key and self._is_past_order(other, True):
                        self._identities[other].superseded = True
            if trade is not None:
                for other in keys:
                    if other != key and self._trades.get(other) is trade:
                        self._release_trade(other)
            return key

    def _is_past_order(self, key: Tuple[str, str], is_new: bool) -> bool:
        """Return whether a report now must be for a later order with this ID."""
        ledger = self._ledgers.get(key)
        if self._identities[key].superseded:
            return True
        return ledger is not None and (
            ledger.is_from_another_day
            or (is_new and ledger.new_reported and ledger.day != trading_day())
        )

    def _release_trade(self, key: Tuple[str, str]) -> None:
        """Stop writing to a Trade that Shioaji turned into another order."""
        trade, identity = self._trades.pop(key, None), self._identities.get(key)
        ledger, facts = self._ledgers.pop(key, None), self._order_facts.pop(key, None)
        another = (
            trade is not None
            and identity is not None
            and identity.conflicts(self._identity_of(trade))
        )
        if another and ledger is not None and facts is not None and ledger.deals:
            # Its deals still changed today's positions. If it is the same order
            # under another key, that key has them.
            deals = list(ledger.deals.values())
            facts.status = SimpleNamespace(
                id=key[1],
                status=Status.Filled,
                deals=deals,
                deal_quantity=sum(deal.quantity for deal in deals),
            )
            self._replaced_trades[key] = facts
        self._trade_aliases.pop(key, None)

    @staticmethod
    def _facts_of(trade: Trade) -> Any:
        """Return what offsets need to know of an order, in case it is replaced."""
        order = trade.order
        names = ("account", "action", "order_cond", "order_lot")
        known = {name: getattr(order, name) for name in names if hasattr(order, name)}
        return SimpleNamespace(
            order=SimpleNamespace(**known),
            contract=SimpleNamespace(code=trade.contract.code),
        )

    def _replaced(self, account_key: str) -> List[Any]:
        """Return the filled orders whose Trade now shows another order."""
        with self._trade_lock:
            return [
                trade
                for key, trade in self._replaced_trades.items()
                if key[0] == account_key
            ]

    def _all_trades(self, account_key: str) -> List[Any]:
        """Return the filled orders, also those not listed as their ID is reused.

        If a listed Trade may be the same order as one made from the reports, the
        one with more deals stands for both. All are copies that no query changes.
        """
        trades = {id(trade): trade for trade in self.api.list_trades()}
        with self._trade_lock:
            shared = {
                base: keys
                for base, keys in self._order_keys.items()
                if base[0] == account_key and len(keys) > 1
            }
            listed: Dict[Tuple[str, str], List[Trade]] = {}
            for trade in trades.values() if shared else ():
                listed.setdefault(self._base_key(trade), []).append(trade)
            for base, keys in shared.items():
                for key in keys:
                    trade = self._trades.get(key)
                    if trade is None or id(trade) in trades:
                        continue
                    same = [
                        other
                        for other in listed.get(base, ())
                        if not self._identities[key].conflicts(self._identity_of(other))
                    ]
                    if not same:
                        trades[id(trade)] = trade
                    elif today_quantity(trade) > today_quantity(same[0]):
                        trades[id(same[0])] = trade
            # Not while a report is being written to one of them.
            return [
                trade_snapshot(trade)
                for trade in (*trades.values(), *self._replaced(account_key))
                if trade.status.deal_quantity
            ]

    def _tracked(self, key: Tuple[str, str]) -> Optional[Trade]:
        """Return the Trade of a key if it still shows that order."""
        trade, identity = self._trades.get(key), self._identities.get(key)
        if trade is None or identity is None:
            return trade
        if identity.conflicts(self._identity_of(trade)):
            self._release_trade(key)
            return None
        return trade

    def _ledger(self, key: Tuple[str, str], trade: Trade) -> TradeLedger:
        """Return the ledger of a tracked Trade, updated from its current state."""
        ledger = self._ledgers.get(key)
        if ledger is None:
            ledger = self._ledgers[key] = TradeLedger(trade)
        else:
            ledger.absorb(trade)
        return ledger

    def _write_trade(
        self,
        key: Tuple[str, str],
        trade: Trade,
        ledger: TradeLedger,
        since: Optional[int] = None,
    ) -> None:
        """Write merged state to a Trade and every older object for its order."""
        ledger.write(trade, since)
        for alias in self._trade_aliases.get(key, ()):
            if alias is not trade:
                alias.order = trade.order
                alias.status = trade.status

    def _reconcile_trade_references(self) -> None:
        """Load authoritative Trade state, then retain its Native references."""
        for account in (self.api.stock_account, self.api.futopt_account):
            try:
                # One request each: the connection may drop between two of them.
                if account is not None and self._may_query():
                    self.api.update_status(account, timeout=self.timeout)
            except Exception as e:
                logger.warning(f"Failed to reconcile Trade status: {e}")
                self._recovery.request(
                    self._get_account_key(account), POSITION_QUIET_SECONDS, True
                )
        self._refresh_trade_references()
        self._loading = False
        self._replay_reports()

    def _replay_reports(self, account_key: Optional[str] = None) -> None:
        """Apply retained reports whose Trade is known by now."""
        with self._trade_lock:
            keys = [k for k in self._trades if account_key in (None, k[0])]
        for key in keys:
            self._replay_pending_order_events(key)
            self._replay_deferred_deals(key)

    def _discard_unresolved(
        self, account_key: Optional[str], keep: Iterable[str]
    ) -> None:
        """Drop reports that match no order even after a successful query."""
        with self._trade_lock:
            missing = {
                key
                for key in (
                    *self._pending_new_orders,
                    *self._deferred_deals,
                    *self._pending_order_events,
                )
                if account_key in (None, key[0])
                and key[0] not in keep
                and "#" not in key[1]  # No query can ever explain these.
                and key not in self._trades
            }
            self._discarded_order_keys.update(missing & self._pending_new_orders)
            self._pending_new_orders.difference_update(missing)
            for key in missing:
                self._deferred_deals.pop(key, None)
                self._pending_order_events.pop(key, None)
        for key_account in {key[0] for key in missing}:
            # The server may only be late; the next answer can still contain them.
            self._recovery.request(key_account, POSITION_QUIET_SECONDS, True)
        for _, order_id in missing:
            logger.warning(
                f"Discarded unresolved Trade reports for order {order_id} "
                "after reconciliation"
            )

    @staticmethod
    def _enum_value(value: object) -> str:
        """Normalize Shioaji enums and callback strings."""
        return str(getattr(value, "value", value))

    @staticmethod
    def _is_combo_event(state: OrderState, data: Dict) -> bool:
        """Return whether a futures report belongs to an unsupported combo order."""
        if state == OrderState.FuturesOrder:
            value = data.get("order", {}).get("combo", False)
        elif state == OrderState.FuturesDeal:
            value = data.get("combo", False)
        else:
            return False
        return value is True or str(value).lower() == "true"

    def _project_order_event(self, data: Dict) -> bool:
        """Project an order report into an existing Native Trade reference."""
        if not self._live_trade_sync_enabled:
            return False

        order_data = data["order"]
        key = self._order_trade_key(data)
        operation = data["operation"]
        op_type = self._enum_value(operation["op_type"])
        op_code = str(operation["op_code"])
        status_data = data.get("status", {})
        exchange_ts = float(status_data.get("exchange_ts", 0))
        event_key = (key[0], key[1], op_type, exchange_ts)

        with self._trade_lock:
            trade = self._tracked(key)
            if trade is None:
                return False
            if event_key in self._seen_order_events:
                return True
            ledger = self._ledger(key, trade)
            self._seen_order_events.add(event_key)

            last_ts = self._last_order_event_ts.get(key, float("-inf"))
            # A late report is old news, except that its quantity still counts.
            late = exchange_ts < last_ts
            if late and (op_code != "00" or op_type not in {"UpdateQty", "Cancel"}):
                return True
            self._last_order_event_ts[key] = max(exchange_ts, last_ts)

            status = trade.status
            ledger.new_reported |= op_type == "New"
            if op_type == "New" and status.status not in TERMINAL_STATUSES:
                if op_code != "00":
                    ledger.terminal = Status.Failed
                elif status.status != Status.PartFilled:
                    status.status = ledger.progress = Status.Submitted
            elif (
                op_type == "Cancel"
                and op_code == "00"
                and status.status not in TERMINAL_STATUSES
            ):
                ledger.terminal = Status.Cancelled

            for field in ("id", "seqno", "ordno", "custom_field"):
                if field == "ordno" and not order_number(order_data.get(field)):
                    continue
                if field in order_data:
                    setattr(trade.order, field, order_data[field])

            fields: Dict[str, object] = {}
            fields["status_code"] = op_code
            fields["msg"] = str(operation.get("op_msg", ""))
            if "id" in status_data:
                fields["id"] = status_data["id"]
            if exchange_ts and (op_code == "00" or op_type == "New"):
                event_time = datetime.datetime.fromtimestamp(
                    exchange_ts,
                    tz=datetime.timezone(datetime.timedelta(hours=8)),
                )
                if op_type == "New" and status.order_datetime is None:
                    fields["order_datetime"] = event_time
                fields["modified_time"] = event_time
            ask_server = False
            if op_code == "00":
                if op_type in {"UpdateQty", "Cancel"}:
                    ask_server = ledger.add_cancel(
                        status_data.get("cancel_quantity", 0) or 0, exchange_ts
                    )
                if op_type == "UpdatePrice" and "modified_price" in status_data:
                    fields["modified_price"] = status_data["modified_price"]
                if "web_id" in status_data:
                    fields["web_id"] = status_data["web_id"]
                # For futures this is the reduced quantity unless the order is new.
                security_type = data.get("contract", {}).get("security_type", "")
                if "order_quantity" in status_data and (
                    op_type == "New" or self._enum_value(security_type) == "STK"
                ):
                    fields["order_quantity"] = status_data["order_quantity"]
            ledger.touch()
            if not late:
                ledger.set_fields(fields)
            self._write_trade(key, trade, ledger, since=ledger.version - 1)
            if ask_server or (op_type == "Cancel" and ledger.incomplete(trade)):
                # A query already counted this cancel, or something was missed.
                self._recovery.request(key[0], RECHECK_SECONDS, forced=True)
        return True

    def _order_trade_key(self, data: Dict) -> Tuple[str, str]:
        """Return the account/order identity from an order report."""
        order_data = data["order"]
        base = (
            self._get_account_key(order_data["account"]),
            self._order_id(
                order_data["id"],
                order_data.get("seqno", ""),
                order_data.get("ordno", ""),
            ),
        )
        contract = data.get("contract", {})
        is_stock = self._enum_value(contract.get("security_type", "")) == "STK"
        identity = OrderIdentity(
            order_number(order_data.get("ordno", "")),
            self._side(order_data.get("action", "")),
            str(contract.get("code", "")) if is_stock else "",
        )
        op_type = self._enum_value(data["operation"]["op_type"])
        return self._resolve_key(base, identity, is_new=op_type == "New")

    def _order_event_key(self, data: Dict) -> Tuple[str, str, str, float]:
        """Return the deduplication identity of an order report."""
        trade_key = self._order_trade_key(data)
        op_type = self._enum_value(data["operation"]["op_type"])
        exchange_ts = float(data.get("status", {}).get("exchange_ts", 0))
        return trade_key[0], trade_key[1], op_type, exchange_ts

    def _defer_order_event(self, state: OrderState, data: Dict) -> None:
        """Retain an Update/Cancel report until its Local Trade appears."""
        trade_key = self._order_trade_key(data)
        event_key = self._order_event_key(data)
        with self._trade_lock:
            self._pending_order_events.setdefault(trade_key, {})[event_key] = (
                state,
                data,
            )
        logger.warning(
            f"Deferred {self._enum_value(data['operation']['op_type'])} report "
            f"for unresolved order {trade_key[1]}"
        )
        if self._live_trade_sync_enabled:
            self._recovery.request(trade_key[0], UNRESOLVED_REPORT_SECONDS)

    def _replay_pending_order_events(self, trade_key: Tuple[str, str]) -> None:
        """Project retained Update/Cancel reports after a Local Trade appears."""
        while True:
            with self._trade_lock:
                events = self._pending_order_events.get(trade_key)
                if not events or trade_key not in self._trades:
                    return
                # Taking the report out first lets only one thread notify the user.
                state, data = events.pop(next(iter(events)))
                if not events:
                    self._pending_order_events.pop(trade_key, None)
                self._project_order_event(data)
            self._replay_deferred_deals(trade_key)
            self._notify_user_callback(state, data)

    def _build_external_trade(self, state: OrderState, data: Dict) -> Trade:
        """Build a Native Trade for an order submitted by another client."""
        order_data = dict(data["order"])
        account_data = order_data.pop("account")
        common_account = {
            "person_id": account_data.get("person_id", ""),
            "broker_id": account_data["broker_id"],
            "account_id": account_data["account_id"],
            "signed": account_data.get("signed", False),
            "username": account_data.get("username", ""),
        }
        contract_data = dict(data["contract"])

        if state == OrderState.StockOrder:
            account = StockAccount(**common_account)
            order_data["account"] = account
            order = StockOrder(**order_data)
            contract = Stock(**contract_data)
        else:
            account = FutureAccount(**common_account)
            if "oc_type" in order_data and "octype" not in order_data:
                order_data["octype"] = order_data.pop("oc_type")
            for extra_field in ("market_type", "subaccount", "combo"):
                order_data.pop(extra_field, None)
            order_data["account"] = account
            order = FuturesOrder(**order_data)
            security_type = self._enum_value(contract_data.get("security_type", "FUT"))
            full_code = contract_data.pop("full_code", None)
            if full_code:
                contract_data["code"] = full_code
            contract_cls = Option if security_type == "OPT" else Future
            option_right = contract_data.get("option_right")
            if contract_cls is Future:
                contract_data.pop("option_right", None)
            elif option_right == "OptionCall":
                contract_data["option_right"] = "C"
            elif option_right == "OptionPut":
                contract_data["option_right"] = "P"
            contract = contract_cls(**contract_data)

        status_data = data.get("status", {})
        status = OrderStatus(
            id=status_data.get("id", order.id),
            status=Status.PendingSubmit,
            status_code="",
            web_id=status_data.get("web_id", ""),
            modified_price=status_data.get("modified_price", 0),
            order_quantity=status_data.get("order_quantity", order.quantity),
            deal_quantity=0,
            cancel_quantity=status_data.get("cancel_quantity", 0),
            deals=[],
        )
        return Trade(contract=contract, order=order, status=status)

    def _resolve_new_order(self, state: OrderState, data: Dict) -> None:
        """Resolve a callback-before-return race, then classify an External Order."""
        key = self._order_trade_key(data)
        deadline = time.monotonic() + 1.0
        try:
            while not self._trade_sync_closed.is_set() and time.monotonic() < deadline:
                self._refresh_trade_references()
                with self._trade_lock:
                    if key in self._discarded_order_keys:
                        return
                    if key in self._trades:
                        break
                self._trade_sync_closed.wait(0.02)

            with self._trade_lock:
                if key in self._discarded_order_keys:
                    return
                if not self._trade_sync_closed.is_set():
                    if key not in self._trades:
                        self._trades[key] = self._build_external_trade(state, data)
                    # Under one lock, so that nobody sees the Trade half built.
                    self._project_order_event(data)

            if not self._trade_sync_closed.is_set():
                self._replay_deferred_deals(key)
                self._notify_user_callback(state, data)
                self._replay_pending_order_events(key)
        except Exception as e:
            logger.error(f"Failed to resolve order report {key[1]}: {e}")
        finally:
            with self._trade_lock:
                self._pending_new_orders.discard(key)

    def _schedule_new_order_resolution(self, state: OrderState, data: Dict) -> bool:
        """Schedule unresolved New report classification once."""
        if self._enum_value(data["operation"]["op_type"]) != "New":
            return False
        key = self._order_trade_key(data)
        with self._trade_lock:
            if self._closed or self._trade_sync_closed.is_set():
                return True
            if key in self._pending_new_orders:
                return True
            self._pending_new_orders.add(key)
            try:
                self._trade_executor.submit(self._resolve_new_order, state, data)
            except RuntimeError:
                self._pending_new_orders.discard(key)
        return True

    def _notify_user_callback(
        self, state: OrderState, data: Union[StockDeal, FuturesDeal, Dict]
    ) -> None:
        """Notify the user after internal projections have run."""
        if self._user_callback is not None:
            try:
                self._user_callback(state, data)
            except Exception as e:
                logger.error(f"Error in user callback: {e}")

    def _deal_event_key(self, data: Dict) -> Tuple[str, str, str]:
        """Return the account, Trade, and exchange identity of a deal report."""
        account: AccountDict = {
            "broker_id": str(data["broker_id"]),
            "account_id": str(data["account_id"]),
        }
        account_key = self._get_account_key(account)
        seq = str(data["exchange_seq"])
        if self._live_trade_sync_enabled:
            seq = deal_seq(seq)
        order_id = self._order_id(
            data["trade_id"], data.get("seqno", ""), data.get("ordno", "")
        )
        identity = OrderIdentity(
            order_number(data.get("ordno", "")),
            self._side(data.get("action", "")),
            str(data.get("code", "")) if "order_cond" in data else "",
        )
        return (*self._resolve_key((account_key, order_id), identity), seq)

    def _project_deal_event(self, data: Dict) -> bool:
        """Project a deal report into its Native Trade once."""
        if not self._live_trade_sync_enabled:
            return False

        event_key = self._deal_event_key(data)
        with self._trade_lock:
            if event_key in self._projected_deal_events:
                return True

        trade_key = (event_key[0], event_key[1])
        with self._trade_lock:
            trade = self._tracked(trade_key)
            if trade is None:
                self._deferred_deals.setdefault(trade_key, {})[event_key] = data
                self._recovery.request(trade_key[0], UNRESOLVED_REPORT_SECONDS)
                return False

            ledger = self._ledger(trade_key, trade)
            ask_server = ledger.add_deal(
                trade,
                Deal(
                    seq=str(data["exchange_seq"]),
                    price=data["price"],
                    quantity=data["quantity"],
                    ts=data["ts"],
                ),
            )
            ledger.touch()
            self._write_trade(trade_key, trade, ledger)
            self._finish_deal_projection(event_key)
            if ask_server:
                self._recovery.request(trade_key[0], RECHECK_SECONDS, forced=True)
        return True

    def _finish_deal_projection(self, event_key: Tuple[str, str, str]) -> None:
        """Remember a projected deal and drop its deferred copy."""
        trade_key = (event_key[0], event_key[1])
        self._projected_deal_events.add(event_key)
        pending = self._deferred_deals.get(trade_key)
        if pending is not None:
            pending.pop(event_key, None)
            if not pending:
                self._deferred_deals.pop(trade_key, None)

    # ----- Missed-report recovery -----

    def _install_event_hook(self) -> None:
        """Observe session events without taking the user's callback slot.

        Shioaji 1.2/1.3 routes every session event through ``on_event_wrap``,
        which then calls whatever callback the user registered.
        """
        session_api = getattr(self.api, "quote", None)
        original = getattr(session_api, "on_event_wrap", None)
        user_callback = getattr(session_api, "on_event_callback", None)
        if session_api is None or original is None or user_callback is None:
            self._disable_recovery("session events are unavailable")
            return

        def observe_event(
            resp_code: int, event_code: int, info: str, event: str
        ) -> None:
            # Enter first, or a query could start just before the user's callback.
            with self._recovery.running_callback():
                try:
                    self._recovery.on_session_event(event_code)
                except Exception as e:
                    logger.error(f"Failed to observe session event: {e}")
                original(resp_code, event_code, info, event)

        def restore() -> None:
            # Another PositionSync may have hooked on top; then stay in the chain.
            if session_api.on_event_wrap is observe_event:
                session_api.on_event_wrap = original
                session_api.set_event_callback(session_api.on_event_callback)

        try:
            session_api.on_event_wrap = observe_event
            # The session holds the old bound method until it is registered again.
            session_api.set_event_callback(user_callback)
            self._restore_event_hook = restore
        except Exception as e:
            session_api.on_event_wrap = original
            self._disable_recovery(str(e))

    def _disable_recovery(self, reason: str) -> None:
        """Turn automatic recovery off; queries during a reconnect can freeze."""
        self._recovery.close()
        self._recovery_available = False
        logger.warning(
            f"Missed reports are not recovered automatically: {reason}. "
            "Call sync_from_api() after a disconnection."
        )

    def _observe_report(self, state: OrderState, data: Dict) -> None:
        """Track the report sequence and request recovery on a gap."""
        try:
            if state in (OrderState.StockOrder, OrderState.FuturesOrder):
                account = data["order"]["account"]
            else:
                account = data
            account_key = f"{account['broker_id']}{account['account_id']}"
            if self._report_sequences.observe(account_key, data.get("event_id")):
                logger.warning(f"Missed reports detected for account {account_key}")
                self._recovery.request(account_key, RECHECK_SECONDS)
        except Exception as e:
            logger.error(f"Failed to track report sequence: {e}")

    def _recoverable_accounts(self) -> Dict[str, Account]:
        """Return accounts whose Trades can be queried."""
        return {
            self._get_account_key(account): account
            for account in self.api.list_accounts()
            if account.account_type in (AccountType.Stock, AccountType.Future)
            and (account.signed or self.api.simulation)
        }

    def _recoverable_account_keys(self) -> List[str]:
        return list(self._recoverable_accounts())

    def _needs_recovery(self, account_key: str) -> bool:
        """Return whether skipped or unresolved reports are still outstanding."""
        if self._report_sequences.missing(account_key):
            return True
        with self._trade_lock:
            return any(
                key[0] == account_key and "#" not in key[1]
                for key in (*self._deferred_deals, *self._pending_order_events)
            )

    def _may_query(self) -> bool:
        """Return whether a request cannot hit a reconnecting session.

        Check this last, right before the request. Without session events there is
        nothing to check, and only the user's own calls get here.
        """
        return self._recovery.connected or not self._recovery_available

    def _note_failure(self, error: Exception) -> None:
        """Remember a query without an answer. Shioaji has its own TimeoutError."""
        if type(error).__name__ == "TimeoutError":
            self._unanswered.found = True

    def _cut_off(self) -> bool:
        """Return whether this thread should leave the rest to the background."""
        return self._recovery_available and getattr(self._unanswered, "found", False)

    def _query_trades(
        self, account: Account, timeout: Optional[int] = None
    ) -> Optional[bool]:
        """Query an account and merge the answer with everything reported.

        Returns:
            None if the query failed, otherwise whether it should be repeated
            because the server does not show everything that is already known.
        """
        account_key = self._get_account_key(account)
        with self._trade_lock:
            versions = {
                key: self._ledger(key, trade).version
                for key in list(self._trades)
                if key[0] == account_key and (trade := self._tracked(key))
            }
        trades: List[Trade] = []
        try:
            # Nothing may come between this check and the request.
            if not self._may_query():
                return None
            self.api.update_status(account, timeout=timeout or self.timeout)
            trades = self.api.list_trades()
        except Exception as e:
            self._note_failure(e)
            logger.warning(f"Failed to query Trades for account {account_key}: {e}")
            self._restore_trades(versions)
            return None

        if self._closed:
            return None
        repeat = False
        for trade in trades:
            # Lock each Trade separately so that reports do not wait for all.
            try:
                with self._trade_lock:
                    repeat |= self._merge_answer(account_key, trade, versions)
            except Exception as e:
                logger.warning(f"Failed to merge a queried Trade: {e}")
        self._restore_trades(versions)
        self._replay_reports(account_key)
        return repeat

    def _merge_answer(
        self, account_key: str, trade: Trade, versions: Dict[Tuple[str, str], int]
    ) -> bool:
        """Merge one queried Trade. Return whether to query again."""
        if self._base_key(trade)[0] != account_key or self._is_shared(trade):
            return False
        key = self._trade_key(trade)
        previous = self._trades.get(key)
        ledger = self._ledgers.get(key)
        repeat = False
        if ledger is not None and previous is not None:
            version = versions.get(key, -1)
            repeat = ledger.disagrees(trade) or version != ledger.version
            ledger.learn_answer(trade, version)
        self._track_trade(key, trade)
        ledger = self._ledgers[key]
        self._write_trade(key, trade, ledger)
        return repeat or ledger.incomplete(trade)

    def _restore_trades(self, keys: Iterable[Tuple[str, str]]) -> None:
        """Undo what a failed query may have written to the user's Trades."""
        for key in keys:
            with self._trade_lock:
                trade, ledger = self._tracked(key), self._ledgers.get(key)
                if trade is not None and ledger and ledger.is_overwritten(trade):
                    ledger.absorb(trade)
                    self._write_trade(key, trade, ledger)

    def _recover_account(self, account_key: str, attempt: int) -> RecoveryResult:
        """Recover one account, waiting longer after each failure.

        A request that was cut off by a disconnection never gets an answer. With a
        long user timeout that would keep the state stale long after reconnecting.
        """
        failures = self._recovery_failures.get(account_key, 0)
        timeout = min(self.timeout, FIRST_TIMEOUT_MS * 2 ** min(failures, 10))
        result = self._recover_once(account_key, attempt, timeout)
        failed = result is RecoveryResult.RETRY
        self._recovery_failures[account_key] = failures + 1 if failed else 0
        return result

    def _recover_once(
        self, account_key: str, attempt: int, timeout: int
    ) -> RecoveryResult:
        """Query one account and repair its Trades, then its positions.

        Args:
            account_key: Account to recover
            attempt: How many inconclusive answers came before
            timeout: How long to wait for each answer, in milliseconds
        """
        account = self._recoverable_accounts().get(account_key)
        if account is None:
            return RecoveryResult.DONE
        final = attempt >= MAX_ATTEMPTS
        missing = self._report_sequences.missing(account_key)

        repeat = self._query_trades(account, timeout)
        if repeat is None:
            return RecoveryResult.RETRY
        with self._trade_lock:
            repeat |= any(
                key[0] == account_key and "#" not in key[1]
                for key in (*self._deferred_deals, *self._pending_order_events)
            )

        result = self._recover_positions(account, account_key, final, timeout)
        if result not in (RecoveryResult.DONE, RecoveryResult.RECHECK):
            return result
        # The server may lag, and nothing tells which report was skipped.
        if attempt >= GAP_CONFIRMATIONS:
            self._report_sequences.resolve(account_key, missing)
        elif missing:
            repeat = True
        if not final and (repeat or result is RecoveryResult.RECHECK):
            return RecoveryResult.RECHECK
        if repeat or result is RecoveryResult.RECHECK:
            logger.warning(
                f"The server and the reports of account {account_key} still differ"
            )
        else:
            logger.info(f"Recovered Trades and positions for account {account_key}")
        return RecoveryResult.DONE

    def _recover_positions(
        self,
        account: Account,
        account_key: str,
        final: bool,
        timeout: Optional[int] = None,
    ) -> RecoveryResult:
        """Repair local positions once the server's answer can be trusted."""
        now = time.monotonic()
        with self._positions_lock:
            last_deal = self._last_deal_monotonic.get(account_key, float("-inf"))
            waiting_since = self._position_wait_since.setdefault(account_key, now)
        if (
            now - last_deal < POSITION_QUIET_SECONDS
            and now - waiting_since < POSITION_WAIT_SECONDS
        ):
            return RecoveryResult.WAIT

        version = self._position_version(account_key)
        known = self._known_deals(account_key)
        positions = self._query_positions(account, False, timeout)
        if positions is None:
            return RecoveryResult.RETRY
        with self._positions_lock:
            if version != self._position_version(account_key):
                return RecoveryResult.WAIT
            self._position_wait_since.pop(account_key, None)
            missed = known - self._position_deals.get(account_key, set())
            missed_deals = self._missed_deals(account, missed)
            suspect = account_key in self._suspect_positions and not final
            if not suspect:
                # Without a missed deal, local yesterday offsets are right too.
                missed -= self._repair_offsets(account, missed_deals, positions, final)
                missed_deals = self._missed_deals(account, missed)
            changed = self._changed_books(account, positions)
            explained = self._explained(account, missed_deals, positions) & changed
            explained = {
                book
                for book in explained
                if not self._half_done(
                    account, book, explained, missed_deals, positions
                )
            }
            self._take_answer(account, explained, positions, missed_deals)
            changed -= explained
            answers = {
                book: cast(
                    Positions,
                    {k: p for k, p in positions.items() if self._book(p) == book},
                )
                for book in changed
            }
            unconfirmed = self._unconfirmed_positions.pop(account_key, {})
            confirmations = self._confirmations.pop(account_key, 0)
            confirmations = confirmations if final else 0
            more = final and confirmations < MAX_CONFIRMATIONS
            if not changed:
                if explained or suspect:
                    return RecoveryResult.RECHECK
                self._suspect_positions.discard(account_key)
                stale = self._stale_offsets.get(account_key)
                return (
                    RecoveryResult.RECHECK if missed or stale else RecoveryResult.DONE
                )
            dealt = self._last_code_deal.get(account_key, {})
            busy = {
                book
                for book in changed
                if now - dealt.get(book[0], float("-inf")) <= POSITION_SETTLE_SECONDS
            }
            # Either side may be behind. Believe an answer given twice, unless the
            # same code was dealt lately. Deals of other codes do not matter.
            doubted = busy | {
                book for book in changed if unconfirmed.get(book) != answers[book]
            }
            doubted_codes = {book[0] for book in doubted}
            settled = {book for book in changed if book[0] not in doubted_codes}
            if settled:
                self._take_answer(account, settled, positions, missed_deals)
                self._unexplained_until[account_key] = now + UNEXPLAINED_SECONDS
            if doubted and (busy or more or not final):
                self._unconfirmed_positions[account_key] = {
                    book: answers[book] for book in changed - settled
                }
            if final and busy:
                # Do not give up while deals of the same code keep it in doubt.
                return RecoveryResult.WAIT
            if doubted and more:
                # Never drop the last answer without asking whether it stays.
                self._confirmations[account_key] = confirmations + 1
                return RecoveryResult.CONFIRM
        return RecoveryResult.RECHECK

    @staticmethod
    def _book(position: Union[StockPosition, FuturesPosition]) -> Book:
        """Return what a position is checked and replaced together with."""
        return position.code, getattr(position, "cond", None) == StockOrderCond.Cash

    @staticmethod
    def _trade_book(trade: Trade) -> Book:
        cond = getattr(trade.order, "order_cond", None)
        return trade.contract.code, cond == StockOrderCond.Cash

    def _missed_deals(self, account: Account, missed: Deals) -> MissedDeals:
        """Return the signed quantity of each missed deal, by book, oldest first."""
        account_key = self._get_account_key(account)
        is_stock = account.account_type == AccountType.Stock
        result: MissedDeals = {}
        with self._trade_lock:
            found = []
            for order_id, seq in missed:
                key = (account_key, order_id)
                trade, ledger = self._trades.get(key), self._ledgers.get(key)
                if trade is None or ledger is None or seq not in ledger.deals:
                    continue
                ts = ledger.deals[seq].ts
                ts = float(ts) if isinstance(ts, (int, float)) else 0.0
                found.append((ts, seq.zfill(12), order_id, seq, trade, ledger))
            for _ts, _order, order_id, seq, trade, ledger in sorted(
                found, key=lambda item: item[:3]
            ):
                sign = 1 if trade.order.action == Action.Buy else -1
                book = self._trade_book(trade)
                # A futures order may carry an order_cond that means nothing.
                deals = result.setdefault(book if is_stock else (book[0], False), {})
                deals[order_id, seq] = sign * ledger.deals[seq].quantity
        return result

    def _changed_books(self, account: Account, positions: Positions) -> Set[Book]:
        """Return the books whose rows differ from the answer, ignoring offsets."""

        def yesterday(position: Union[StockPosition, FuturesPosition]) -> int:
            return getattr(position, "yd_quantity", 0)

        def rows(items: Positions) -> Set[Tuple]:
            return {
                (self._book(p), key, p.direction, p.quantity, yesterday(p))
                for key, p in items.items()
            }

        return {
            row[0] for row in rows(self._local_positions(account)) ^ rows(positions)
        }

    def _explained(
        self,
        account: Account,
        missed_deals: MissedDeals,
        positions: Positions,
    ) -> Set[Book]:
        """Return the books whose missed deals turn local positions into the answer."""
        return {
            book
            for book, deals in missed_deals.items()
            if sum(deals.values()) == self._moved(account, book, positions)
        }

    def _moved(self, account: Account, book: Book, positions: Positions) -> int:
        """Return how far the answer's signed quantity of a book is from the local."""

        def net(items: Positions) -> int:
            return sum(
                p.quantity if p.direction == Action.Buy else -p.quantity
                for p in items.values()
                if self._book(p) == book
            )

        return net(positions) - net(self._local_positions(account))

    def _half_done(
        self,
        account: Account,
        book: Book,
        explained: Set[Book],
        missed_deals: MissedDeals,
        positions: Positions,
    ) -> bool:
        """Return whether the other half of a margin to cash change is still unclear.

        Taking one half would show the lots twice, or not at all.
        """
        other = (book[0], not book[1])
        if other in explained:
            return False
        own = self._moved(account, book, positions)
        moved = self._moved(account, other, positions)
        # The Trades show deals that the positions do not have yet.
        if (sum(missed_deals.get(other, {}).values()) - moved) * own < 0 and (
            other in missed_deals
        ):
            return True
        # The positions show deals that the Trades do not have yet.
        return other in self._changed_books(account, positions) and moved * own <= 0

    def _take_answer(
        self,
        account: Account,
        books: Set[Book],
        positions: Positions,
        missed_deals: MissedDeals,
    ) -> None:
        """Replace the local positions of these books only."""
        if self._closed or not books:
            return
        account_key = self._get_account_key(account)
        merged = {
            key: position
            for items, taken in (
                (self._local_positions(account), False),
                (positions, True),
            )
            for key, position in items.items()
            if (self._book(position) in books) is taken
        }
        self._note_stale_offsets(account, books)
        applied = set(self._position_deals.get(account_key, set()))
        for book in books:
            applied.update(missed_deals.get(book, {}))
        self._replace_positions(account, cast(Positions, merged), applied)

    def _incomplete_books(self, account: Account) -> Optional[Set[Book]]:
        """Return the books for which the SDK's own list lacks known deals.

        Offsets of an answer are calculated from that list. A deal that was reported
        may be missing from it until the next query. None means it could be any.
        """
        account_key = self._get_account_key(account)

        # What the offsets were calculated from, as the list may be right by now.
        listed = getattr(self._offset_basis, "dealt", {}).get(account_key)
        if listed is None:
            listed = self._dealt(account_key, self._all_trades(account_key))
        with self._trade_lock:
            known_deals = self._known_deals(account_key) | {
                (trade.status.id, deal_seq(deal.seq))
                for trade in self._replaced(account_key)
                for deal in trade.status.deals
            }
            if self._position_deals.get(account_key, set()) - known_deals:
                return None
            tracked = [t for key, t in self._trades.items() if key[0] == account_key]
            known = self._dealt(
                account_key,
                map(trade_snapshot, [*tracked, *self._replaced(account_key)]),
            )
        return {kind[0] for kind, _quantity in listed.items() ^ known.items()}

    def _note_unexplained(self, account: Account, positions: Positions) -> None:
        """Remember the books of an answer that today's Trades do not explain yet."""
        if account.account_type != AccountType.Stock:
            return
        account_key = self._get_account_key(account)
        answer = cast(Dict[Tuple[str, StockOrderCond], StockPosition], positions)
        today = self._today(account_key)
        self._stale_offsets.setdefault(account_key, set()).update(
            book
            for book in {self._book(position) for position in answer.values()}
            if not self._adds_up(book, answer, today)
        )

    def _dealt(self, account_key: str, trades: Iterable[Trade]) -> Dict[Tuple, int]:
        """Return today's filled quantity of an account by book, side and condition."""
        total: Dict[Tuple, int] = {}
        for trade in trades:
            order, quantity = trade.order, today_quantity(trade)
            if (
                quantity
                and hasattr(order, "order_cond")
                and self._get_account_key(order.account) == account_key
            ):
                kind = (self._trade_book(trade), order.action, order.order_cond)
                total[kind] = total.get(kind, 0) + quantity
        return total

    def _note_stale_offsets(self, account: Account, books: Set[Book]) -> None:
        """Remember which of these books just got offsets that may be wrong."""
        if account.account_type != AccountType.Stock:
            return
        incomplete = self._incomplete_books(account)
        stale = self._stale_offsets.setdefault(self._get_account_key(account), set())
        stale -= books
        stale |= books if incomplete is None else books & incomplete

    def _repair_offsets(
        self,
        account: Account,
        missed_deals: MissedDeals,
        positions: Positions,
        final: bool = False,
    ) -> Deals:
        """Take over what deals closed of yesterday's lots.

        Only books whose quantities already agree are checked, each on its own:
        yesterday's lots plus today's deals must give the answer. Returns the deals
        now covered.
        """
        account_key = self._get_account_key(account)
        changed = self._changed_books(account, positions)
        if account.account_type != AccountType.Stock:
            # Futures have no yesterday's lots. Deals that cancel out changed nothing.
            covered = {
                deal
                for book, deals in missed_deals.items()
                if book not in changed and not sum(deals.values())
                for deal in deals
            }
            self._position_deals.setdefault(account_key, set()).update(covered)
            return covered
        books = {*missed_deals, *self._stale_offsets.get(account_key, set())}
        # The Trades may tell more by now than when these offsets were calculated.
        books |= self._other_offsets(account, positions)
        books -= changed
        if not books:
            return set()
        incomplete = self._incomplete_books(account)
        if incomplete is None:
            return set()
        answer = cast(Dict[Tuple[str, StockOrderCond], StockPosition], positions)
        held = {self._book(position) for position in answer.values()}
        today = self._today(account_key)
        # A book that was closed out is missing from the answer. So is one whose
        # deals the server does not show yet; only the last answer decides.
        right = {
            book
            for book in books - incomplete
            if (
                self._adds_up(book, answer, today)
                and (book in held or not sum(missed_deals.get(book, {}).values()))
            )
            or (final and book not in held)
        }
        self._take_answer(account, right, positions, missed_deals)
        return {deal for book in right for deal in missed_deals.get(book, {})}

    def _other_offsets(self, account: Account, positions: Positions) -> Set[Book]:
        """Return the books whose yesterday's offsets differ from the answer's."""
        local = self._local_positions(account)
        return {
            self._book(position)
            for key, position in positions.items()
            if key in local
            and getattr(position, "yd_offset_quantity", 0)
            != getattr(local[key], "yd_offset_quantity", 0)
        }

    def _today(self, account_key: str) -> Dict[Tuple[str, StockOrderCond, Action], int]:
        """Return the lots of an account that were filled today."""
        lots: Dict[Tuple[str, StockOrderCond, Action], int] = {}
        shares: Dict[Tuple[str, StockOrderCond, Action], int] = {}
        with self._trade_lock:
            tracked = [t for key, t in self._trades.items() if key[0] == account_key]
            for trade in [*tracked, *self._replaced(account_key)]:
                order = trade.order
                if not hasattr(order, "order_cond"):
                    continue
                kind = (trade.contract.code, order.order_cond, order.action)
                lot = self._enum_value(getattr(order, "order_lot", ""))
                total = shares if lot in ("Odd", "IntradayOdd") else lots
                total[kind] = total.get(kind, 0) + today_quantity(trade)
        for kind, quantity in shares.items():
            lots[kind] = lots.get(kind, 0) + quantity // 1000
        return lots

    @staticmethod
    def _adds_up(
        book: Book,
        answer: Dict[Tuple[str, StockOrderCond], StockPosition],
        today: Dict[Tuple[str, StockOrderCond, Action], int],
    ) -> bool:
        """Return whether yesterday's lots and today's deals give the answer."""
        code, is_cash = book
        if is_cash:
            cash = answer.get((code, StockOrderCond.Cash))
            opened = 0
            if cash is not None:
                opened = cash.quantity - cash.yd_quantity
                opened = opened if cash.direction == Action.Buy else -opened
            bought = today.get((code, StockOrderCond.Cash, Action.Buy), 0)
            return (
                bought - today.get((code, StockOrderCond.Cash, Action.Sell), 0)
                == opened
            )

        def offset(cond: StockOrderCond, opens: Action, closes: Action) -> int:
            """Return how many lots must have been day traded for this row."""
            closed = today.get((code, cond, closes), 0)
            row = answer.get((code, cond))
            # Margin sells and short covers only close yesterday's lots. Once all are
            # closed the answer has no row that tells how many there were.
            left = -closed if row is None else row.quantity - row.yd_quantity
            return today.get((code, cond, opens), 0) - closed - left

        margin = offset(StockOrderCond.MarginTrading, Action.Buy, Action.Sell)
        short = offset(StockOrderCond.ShortSelling, Action.Sell, Action.Buy)
        return margin == short and margin >= 0

    def _position_version(self, account_key: str) -> Tuple[int, int]:
        """Return a value that changes when a running position query is outdated."""
        with self._positions_lock:
            revision = self._position_revisions.get(account_key, 0)
        return revision, self._recovery.generation

    def _local_positions(self, account: Account) -> Positions:
        account_key = self._get_account_key(account)
        if account.account_type == AccountType.Stock:
            return self._stock_positions.get(account_key, {})
        return self._futures_positions.get(account_key, {})

    def _replace_positions(
        self, account: Account, positions: Positions, known_deals: Deals
    ) -> None:
        """Replace local positions with a query answer."""
        if self._closed:
            return
        account_key = self._get_account_key(account)
        with self._positions_lock:
            if account.account_type == AccountType.Stock:
                self._stock_positions[account_key] = cast(
                    Dict[Tuple[str, StockOrderCond], StockPosition], positions
                )
            elif account.account_type == AccountType.Future:
                self._futures_positions[account_key] = cast(
                    Dict[str, FuturesPosition], positions
                )
            self._position_deals[account_key] = set(known_deals)
            self._position_revisions[account_key] = (
                self._position_revisions.get(account_key, 0) + 1
            )

    def _known_deals(self, account_key: str) -> Deals:
        """Return the deals currently contained in an account's Trades."""
        with self._trade_lock:
            return {
                (key[1], deal_seq(deal.seq))
                for key, trade in self._trades.items()
                if key[0] == account_key
                for deal in trade_deals(trade)
            }

    def _replay_deferred_deals(self, trade_key: Tuple[str, str]) -> None:
        """Apply retained Deal-before-Order reports without touching positions again."""
        with self._trade_lock:
            deferred = list(self._deferred_deals.get(trade_key, {}).values())
        for deal in deferred:
            self._project_deal_event(deal)

    def list_trades(self) -> List[Trade]:
        """Return a new list containing the currently tracked Native Trades."""
        if not self._live_trade_sync_enabled:
            return list(self.api.list_trades())
        self._refresh_trade_references()
        self._replay_reports()
        with self._trade_lock:
            trades = list(self._trades.values())
            known = set(self._trades)
        # Not kept up to date, but listed as Shioaji does.
        shared = [t for t in self.api.list_trades() if self._is_shared(t)]
        return trades + [t for t in shared if self._base_key(t) not in known]

    def close(self) -> None:
        """Stop background classification and synchronization work."""
        with self._trade_lock:
            if self._closed:
                return
            self._closed = True
            self._trade_sync_closed.set()
        thread_name = threading.current_thread().name
        try:
            if self._restore_event_hook is not None:
                self._restore_event_hook()
        except Exception as e:
            logger.warning(f"Failed to stop observing session events: {e}")
        self._recovery.close()
        self._trade_executor.shutdown(
            wait=not thread_name.startswith("trade-sync"), cancel_futures=True
        )
        self._executor.shutdown(
            wait=not thread_name.startswith("sync"), cancel_futures=True
        )

    def __enter__(self) -> "PositionSync":
        """Return this sync for use as a context manager."""
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        """Close background workers when leaving a context."""
        self.close()

    def _get_account_key(self, account: Union[Account, AccountDict]) -> str:
        """Generate account key from Account object or dict.

        Args:
            account: Account object or AccountDict with broker_id and account_id

        Returns:
            Account key string (broker_id + account_id)
        """
        if isinstance(account, dict):
            return f"{account['broker_id']}{account['account_id']}"
        return f"{account.broker_id}{account.account_id}"

    def _get_default_account(self) -> Optional[Account]:
        """Get default account (stock_account first, then futopt_account).

        Returns:
            Default account or None if no account available
        """
        if hasattr(self.api, "stock_account") and self.api.stock_account is not None:
            return self.api.stock_account
        elif (
            hasattr(self.api, "futopt_account") and self.api.futopt_account is not None
        ):
            return self.api.futopt_account
        return None

    def _initialize_positions(self) -> None:
        """Initialize positions from api.list_positions() for all accounts."""
        # Get all accounts
        accounts = self.api.list_accounts()

        for account in accounts:
            synced = self._sync_account_positions(
                account, refresh_trades=not self._live_trade_sync_enabled
            )
            if self._live_trade_sync_enabled:
                self._watch_positions(account)
                if not synced:
                    self._recovery.request(
                        self._get_account_key(account), POSITION_QUIET_SECONDS, True
                    )

    def _watch_positions(self, account: Account) -> None:
        """Check positions again if a deal arrives that they may already include."""
        with self._positions_lock:
            self._unexplained_until[self._get_account_key(account)] = (
                time.monotonic() + UNEXPLAINED_SECONDS
            )

    def _sync_account_positions(
        self, account: Account, refresh_trades: bool = True
    ) -> bool:
        """Sync positions from API for a specific account.

        Args:
            account: Account to sync positions for
            refresh_trades: Whether to query order status for yd_offset

        Returns:
            Whether local positions were replaced
        """
        account_key = self._get_account_key(account)
        for _ in range(MAX_SYNC_ATTEMPTS):
            version = self._position_version(account_key)
            known_deals = (
                self._known_deals(account_key)
                if self._live_trade_sync_enabled
                else set()
            )
            positions = self._query_positions(account, refresh_trades)
            if positions is None:
                return False
            with self._positions_lock:
                if (
                    not self._live_trade_sync_enabled
                    or version == self._position_version(account_key)
                ):
                    missed = known_deals - self._position_deals.get(account_key, set())
                    # Without earlier positions nothing shows what the answer has.
                    first = account_key not in self._position_deals
                    missed_deals = self._missed_deals(account, missed)
                    explained = self._explained(account, missed_deals, positions)
                    if missed and (
                        first
                        or self._changed_books(account, positions) - explained
                        or set(missed_deals) - explained
                    ):
                        # The answer may be older than these deals.
                        self._suspect_positions.add(account_key)
                        self._recovery.request(
                            account_key, POSITION_QUIET_SECONDS, forced=True
                        )
                    if self._live_trade_sync_enabled:
                        self._note_stale_offsets(
                            account, {self._book(p) for p in positions.values()}
                        )
                        self._note_unexplained(account, positions)
                        if self._stale_offsets.get(account_key):
                            self._recovery.request(
                                account_key, POSITION_QUIET_SECONDS, forced=True
                            )
                    self._replace_positions(account, positions, known_deals)
                    logger.info(f"Synced positions from API for account {account_key}")
                    return True
        # Deals kept arriving. Local positions include them; compare again later.
        self._recovery.request(account_key, POSITION_QUIET_SECONDS, forced=True)
        return False

    def _query_positions(
        self, account: Account, refresh_trades: bool, timeout: Optional[int] = None
    ) -> Optional[Positions]:
        """Query an account's positions. Return None if that failed."""
        try:
            if not self._may_query():
                return None
            # Load positions for this account
            positions_pnl = self.api.list_positions(
                account=account, unit=Unit.Common, timeout=timeout or self.timeout
            )
        except Exception as e:
            self._note_failure(e)
            logger.warning(f"Failed to load positions for account {account}: {e}")
            return None
        return self._build_positions(account, positions_pnl, refresh_trades)

    def _build_positions(
        self, account: Account, positions_pnl: list, refresh_trades: bool
    ) -> Positions:
        """Convert queried positions to local ones, including yd offsets."""
        # Determine if this is stock or futures account based on account_type
        account_type = account.account_type
        stock_positions: Dict[Tuple[str, StockOrderCond], StockPosition] = {}
        futures_positions: Dict[str, FuturesPosition] = {}
        if account_type == AccountType.Stock:
            # Load and sum today's trades for this stock account
            trades_sum = self._load_and_sum_today_trades(
                account, refresh_status=refresh_trades
            )
            for pnl in positions_pnl:
                if isinstance(pnl, SjStockPosition):
                    # Calculate yd_offset_quantity
                    yd_offset = self._calculate_yd_offset_for_position(
                        code=pnl.code,
                        cond=pnl.cond,
                        direction=pnl.direction,
                        yd_quantity=pnl.yd_quantity,
                        trades_sum=trades_sum,
                    )
                    stock_positions[(pnl.code, pnl.cond)] = StockPosition(
                        code=pnl.code,
                        direction=pnl.direction,
                        quantity=pnl.quantity,
                        yd_quantity=pnl.yd_quantity,
                        yd_offset_quantity=yd_offset,
                        cond=pnl.cond,
                    )
        elif account_type == AccountType.Future:
            for pnl in positions_pnl:
                if isinstance(pnl, SjFuturePosition):
                    futures_positions[pnl.code] = FuturesPosition(
                        code=pnl.code,
                        direction=pnl.direction,
                        quantity=pnl.quantity,
                    )

            return futures_positions
        return stock_positions

    def _load_and_sum_today_trades(
        self, account: Account, refresh_status: bool = True
    ) -> Dict[Tuple[str, StockOrderCond, Action], int]:
        """Load and sum today's trades by (code, cond, action).

        Args:
            account: Account to load trades for

        Returns:
            Dict mapping (code, cond, action) -> total quantity
        """
        try:
            if self._live_trade_sync_enabled:
                if refresh_status:
                    self._query_trades(account)
                return self._sum_yd_offsets(account)
            if refresh_status:
                self.api.update_status(account)
            all_trades = self.api.list_trades()

            # Sum quantities by (code, cond, action)
            trades_sum: Dict[Tuple[str, StockOrderCond, Action], int] = {}

            for t in all_trades:
                # Check if trade status is filled
                if t.status.status not in [Status.Filled, Status.PartFilled]:
                    continue

                # Check if trade belongs to this account
                try:
                    if (
                        t.order.account.broker_id != account.broker_id
                        or t.order.account.account_id != account.account_id
                    ):
                        continue

                    deal_qty = t.status.deal_quantity
                    if deal_qty <= 0:
                        continue

                    # Only process stock orders (which have order_cond)
                    if not hasattr(t.order, "order_cond"):
                        continue

                    # Key: (code, cond, action)
                    key = (t.contract.code, t.order.order_cond, t.order.action)
                    trades_sum[key] = trades_sum.get(key, 0) + deal_qty

                except AttributeError:
                    continue

            logger.info(
                f"Loaded and summed {len(trades_sum)} trade groups "
                f"for account {account.broker_id}{account.account_id}"
            )
            return trades_sum
        except Exception as e:
            logger.warning(f"Failed to load trades for yd_offset calculation: {e}")
            return {}

    def _sum_yd_offsets(
        self, account: Account, without: AbstractSet[Tuple[str, str]] = frozenset()
    ) -> Dict[Tuple[str, StockOrderCond, Action], int]:
        """Sum today's deals that closed yesterday's positions.

        Like the live updates, cash deals first close what was opened today. Odd
        lots are in shares, so only full thousands of them count. The deals in
        ``without`` are left out, as if they had not been made yet.
        """
        rows = []
        odd: Dict[Tuple[str, StockOrderCond, Action], int] = {}
        order_ids: Dict[int, Set[str]] = {}
        if without:
            with self._trade_lock:
                for (_account_key, order_id), trade in self._trades.items():
                    order_ids.setdefault(id(trade), set()).add(order_id)
        account_key = self._get_account_key(account)
        dealt: Dict[Tuple, Optional[int]] = {}
        unclear = set()
        for trade in self._all_trades(account_key):
            order = trade.order
            if self._get_account_key(order.account) != self._get_account_key(account):
                continue
            lot = self._enum_value(getattr(order, "order_lot", ""))
            quantity = today_quantity(trade)
            if (
                not hasattr(order, "order_cond")
                or not isinstance(quantity, int)
                or quantity <= 0
            ):
                continue
            kind = (self._trade_book(trade), order.action, order.order_cond)
            dealt[kind] = (dealt.get(kind) or 0) + quantity
            if lot in ("Odd", "IntradayOdd"):
                key = (trade.contract.code, order.order_cond, order.action)
                odd[key] = odd.get(key, 0) + quantity
                continue
            deals = [
                (deal.ts, deal_seq(deal.seq).zfill(12), deal.quantity)
                for deal in trade_deals(trade)
                if not is_past_deal(deal)
            ]
            sizes = [size for *_when, size in deals if isinstance(size, int)]
            if len(sizes) != len(deals) or sum(sizes) != quantity:
                deals = [(0.0, "", quantity)]
                if order.order_cond == StockOrderCond.Cash:
                    # Which lots it closed depends on when it was filled.
                    unclear.add(kind)
            elif without:
                # An order ID can be used again, so the Trade is known by its key.
                names = order_ids.get(trade.source, {trade.status.id})
                deals = [
                    (deal.ts, deal_seq(deal.seq).zfill(12), deal.quantity)
                    for deal in trade_deals(trade)
                    if not is_past_deal(deal)
                    and not {(name, deal_seq(deal.seq)) for name in names} & without
                ]
            for ts, seq, size in deals:
                rows.append((ts, seq, trade.contract.code, order, size))

        if not without:
            # Never equal to the known quantity, so they are checked again.
            dealt.update(dict.fromkeys(unclear))
            self._offset_basis.__dict__.setdefault("dealt", {})[account_key] = dealt
        opened: Dict[Tuple[str, Action], int] = {}
        offsets: Dict[Tuple[str, StockOrderCond, Action], int] = {}

        # Reports show fractions of a second and queries may not. Deals of a stock in
        # a second that has both kinds are only told apart by their number.
        def second(row: Tuple) -> Tuple:
            return row[2], row[3].order_cond, row[0] // 1

        whole = {second(row) for row in rows if row[0] == row[0] // 1}

        def when(row: Tuple) -> Tuple:
            return (row[0] // 1 if second(row) in whole else row[0], row[1], row[0])

        for _ts, _seq, code, order, size in sorted(rows, key=when):
            action, cond = order.action, order.order_cond
            closed = 0
            if cond == StockOrderCond.Cash:
                other = Action.Sell if action == Action.Buy else Action.Buy
                closed = min(size, opened.get((code, other), 0))
                opened[(code, other)] = opened.get((code, other), 0) - closed
                opened[(code, action)] = opened.get((code, action), 0) + size
            key = (code, cond, action)
            offsets[key] = offsets.get(key, 0) + size - closed
        for key, shares in odd.items():
            offsets[key] = offsets.get(key, 0) + shares // 1000
        return offsets

    def _calculate_yd_offset_for_position(
        self,
        code: str,
        cond: StockOrderCond,
        direction: Action,
        yd_quantity: int,
        trades_sum: Dict[Tuple[str, StockOrderCond, Action], int],
    ) -> int:
        """Calculate yd_offset_quantity for a single position.

        Args:
            code: Stock code
            cond: Order condition
            direction: Position direction (Buy/Sell)
            yd_quantity: Yesterday's quantity
            trades_sum: Dict mapping (code, cond, action) -> total quantity

        Returns:
            yd_offset_quantity: Amount of yesterday's position offset today
        """
        # If no yesterday position, no offset
        if yd_quantity == 0:
            return 0

        # Find opposite direction trades for this (code, cond)
        opposite_action = Action.Sell if direction == Action.Buy else Action.Buy
        key = (code, cond, opposite_action)

        # Get total opposite direction quantity (default 0 if no trades)
        yd_offset = trades_sum.get(key, 0)
        if self._live_trade_sync_enabled:
            # Selling more than that and buying it back did not use up more.
            yd_offset = min(yd_offset, yd_quantity)

        return yd_offset

    def _in_unstable_period(self, account: Optional[Account] = None) -> bool:
        """Check if account is in unstable period (within sync_threshold after last deal).

        Args:
            account: Account to check. None checks default account.

        Returns:
            True if account had a deal within sync_threshold seconds
        """
        if self.sync_threshold == 0:
            return False

        # Determine account_key
        if account is None:
            default_account = self._get_default_account()
            if default_account is None:
                return False
            account_key = self._get_account_key(default_account)
        else:
            account_key = self._get_account_key(account)

        # Check if account has recent deal
        if account_key not in self._last_deal_time:
            return False

        now = datetime.datetime.now()
        threshold = datetime.timedelta(seconds=self.sync_threshold)
        last_time = self._last_deal_time[account_key]

        return now - last_time < threshold

    def _get_local_positions(
        self, account: Optional[Account] = None
    ) -> Union[List[StockPosition], List[FuturesPosition]]:
        """Get a consistent copy of local positions."""
        with self._positions_lock:
            return self._copy_local_positions(account)

    def _copy_local_positions(
        self, account: Optional[Account] = None
    ) -> Union[List[StockPosition], List[FuturesPosition]]:
        """Get positions from local tracking.

        Returns shallow copies (model_copy()) so callers cannot mutate the
        internal cache and so the returned list is a stable snapshot — the
        deal-callback path mutates the cached objects in place, so handing
        out the live references would let those values shift under callers.

        Args:
            account: Account to filter. None uses default account.

        Returns:
            List of locally tracked positions (independent copies)
        """
        if account is None:
            # When account is None, try to find account with positions
            # First try stock_account
            if (
                hasattr(self.api, "stock_account")
                and self.api.stock_account is not None
            ):
                stock_key = self._get_account_key(self.api.stock_account)
                if stock_key in self._stock_positions:
                    return [
                        pos.model_copy()
                        for pos in self._stock_positions[stock_key].values()
                    ]

            # Then try futopt_account
            if (
                hasattr(self.api, "futopt_account")
                and self.api.futopt_account is not None
            ):
                futopt_key = self._get_account_key(self.api.futopt_account)
                if futopt_key in self._futures_positions:
                    return [
                        pos.model_copy()
                        for pos in self._futures_positions[futopt_key].values()
                    ]

            # No positions found
            return []

        # Specific account provided
        account_key = self._get_account_key(account)
        account_type = account.account_type

        if account_type == AccountType.Stock:
            if account_key in self._stock_positions:
                return [
                    pos.model_copy()
                    for pos in self._stock_positions[account_key].values()
                ]
            return []
        elif account_type == AccountType.Future:
            if account_key in self._futures_positions:
                return [
                    pos.model_copy()
                    for pos in self._futures_positions[account_key].values()
                ]
            return []

        return []

    def sync_from_api(self, account: Optional[Account] = None) -> None:
        """Manually sync positions from API server.

        This method allows you to manually refresh positions from the API,
        useful when you want to ensure positions are in sync with the server.

        Args:
            account: Specific account to sync. If None, syncs all accounts.

        Example:
            >>> # Sync all accounts
            >>> sync.sync_from_api()
            >>>
            >>> # Sync only stock account
            >>> sync.sync_from_api(account=api.stock_account)
        """
        if self._live_trade_sync_enabled:
            self._sync_live_accounts(account)
            return

        for acc in self.api.list_accounts() if account is None else [account]:
            self._sync_account_positions(acc)

    def _sync_live_accounts(self, account: Optional[Account]) -> None:
        """Query Trades and positions now, or as soon as Shioaji reconnects."""
        self._recovery.wait_for_callback()
        if self._recovery_available and not self._recovery.connected:
            logger.warning(
                "Syncing in the background once Shioaji is connected and the session "
                "event callback has returned. If it stopped reconnecting, log in again."
            )
            self._recovery.request_sync(
                None if account is None else self._get_account_key(account)
            )
            return
        recoverable = self._recoverable_accounts()
        failed = set()
        generation = self._recovery.generation
        self._unanswered.found = False
        accounts = self.api.list_accounts() if account is None else [account]
        for index, acc in enumerate(accounts):
            account_key = self._get_account_key(acc)
            again = unanswered = False
            if account_key in recoverable:
                repeat = self._query_trades(acc)
                again = repeat is not False
                if repeat is None:
                    failed.add(account_key)
                    unanswered = True
            last_deal = self._last_deal_monotonic.get(account_key, float("-inf"))
            if not self._cut_off():
                synced = self._sync_account_positions(acc, refresh_trades=False)
                unanswered |= not synced
            if self._cut_off():
                # Asking on would only block the caller longer.
                logger.warning(
                    "Shioaji did not answer; keeping local positions and syncing "
                    "again in the background."
                )
                for rest in accounts[index:]:
                    key = self._get_account_key(rest)
                    failed.add(key)
                    self._recovery.request(key, POSITION_QUIET_SECONDS, True, True)
                break
            again |= time.monotonic() - last_deal < POSITION_SETTLE_SECONDS
            self._watch_positions(acc)
            # Reports were missed since the last sync, and the first answers after a
            # new login may not agree yet, even if they show nothing unusual.
            if self._synced_generation.get(account_key, 0) != generation:
                self._recovery.confirm(account_key)
            self._synced_generation[account_key] = generation
            if again or unanswered:
                self._recovery.request(
                    account_key, POSITION_QUIET_SECONDS, True, unanswered
                )
        self._refresh_trade_references()
        self._replay_reports()
        only = None if account is None else self._get_account_key(account)
        self._discard_unresolved(only, failed)

    def list_positions(
        self,
        account: Optional[Account] = None,
        unit: Unit = Unit.Common,
        timeout: Optional[int] = None,
    ) -> Union[List[StockPosition], List[FuturesPosition]]:
        """Get all current positions.

        Smart sync behavior:
        - If sync_threshold = 0: Always return local positions
        - If sync_threshold > 0:
          - Within N seconds of last deal: Return local positions
          - After N seconds: Query API, compare, and return API positions

        Args:
            account: Account to filter. None uses default stock_account first, then futopt_account if no stock.
            unit: Unit.Common or Unit.Share (for compatibility, not used in real-time tracking)
            timeout: Query timeout in milliseconds (only used when querying API). None uses instance default.

        Returns:
            List of position objects for the specified account type:
            - Stock account: List[StockPosition]
            - Futures account: List[FuturesPosition]
            - None (default): List[StockPosition] from stock_account, or List[FuturesPosition] if no stock
        """
        # Use instance default timeout if not specified
        query_timeout = timeout if timeout is not None else self.timeout

        # sync_threshold = 0: Always use local
        if self.sync_threshold == 0:
            return self._get_local_positions(account)

        # sync_threshold > 0: Check if in unstable period
        if self._in_unstable_period(account):
            logger.debug("In unstable period, using local positions")
            return self._get_local_positions(account)

        # Stable period: Query API and compare
        logger.debug("In stable period, querying API positions")
        return self._query_and_check_positions(account, unit, query_timeout)

    def _query_and_check_positions(
        self,
        account: Optional[Account] = None,
        unit: Unit = Unit.Common,
        timeout: int = 5000,
    ) -> Union[List[StockPosition], List[FuturesPosition]]:
        """Query API positions, return immediately, then compare and update local in background.

        If deals occur during API query, returns local positions instead to ensure freshness.

        Args:
            account: Account to query
            unit: Unit type for query
            timeout: Query timeout in milliseconds

        Returns:
            API positions or local positions (if deals occurred during query)
        """
        # Determine which account to query
        if account is None:
            query_account = self._get_default_account()
            if query_account is None:
                logger.warning("No default account available")
                return []
        else:
            query_account = account

        # Record last deal time before querying API
        account_key = self._get_account_key(query_account)
        last_deal_before_query = self._last_deal_time.get(account_key)
        version = self._position_version(account_key)

        # Query API
        try:
            if not self._may_query():
                logger.debug("Not connected, using local positions")
                return self._get_local_positions(account)
            api_positions_pnl = self.api.list_positions(
                account=query_account, unit=unit, timeout=timeout
            )
        except Exception as e:
            logger.error(f"Failed to query API positions: {e}, falling back to local")
            return self._get_local_positions(account)

        # Check if deals occurred during API query
        last_deal_after_query = self._last_deal_time.get(account_key)
        if last_deal_after_query != last_deal_before_query:
            # New deals occurred during query - use fresh local positions
            logger.info(
                "Deals occurred during API query, using local positions for freshness"
            )
            return self._get_local_positions(account)

        # No new deals - convert API positions to our format
        result = self._convert_api_positions(api_positions_pnl, query_account)

        # Get local positions NOW before submitting to thread (to avoid race condition)
        local_positions = self._get_local_positions(account)

        if unit != Unit.Common:
            return result  # In shares, but local positions are in lots.

        # Submit background task to compare and sync
        self._executor.submit(
            self._background_check_and_sync,
            query_account,
            api_positions_pnl,
            local_positions,
            version,
        )

        return result

    def _background_check_and_sync(
        self,
        query_account: Account,
        api_positions_pnl: list,
        local_positions: Union[List[StockPosition], List[FuturesPosition]],
        version: Optional[Tuple[int, int]] = None,
    ) -> None:
        """Background thread to compare and sync positions.

        Args:
            query_account: The account that was queried
            api_positions_pnl: API positions result
            local_positions: Local positions snapshot (captured before thread execution)
            version: Position version before the query, to discard outdated answers
        """
        try:
            account_key = self._get_account_key(query_account)
            if self._live_trade_sync_enabled and version is not None:
                self._replace_if_current(query_account, api_positions_pnl, version)
                return
            if query_account.account_type == AccountType.Stock:
                stock_local = [
                    p for p in local_positions if isinstance(p, StockPosition)
                ]
                self._compare_and_sync_stock(
                    api_positions_pnl, stock_local, query_account
                )
            else:
                # For futures, just update local directly from API
                self._update_local_from_api_futures(account_key, api_positions_pnl)
        except Exception as e:
            logger.error(f"Error in background position sync: {e}")

    def _replace_if_current(
        self,
        account: Account,
        api_positions_pnl: list,
        version: Tuple[int, int],
    ) -> None:
        """Apply a smart-sync answer unless a deal or another query came later."""
        account_key = self._get_account_key(account)
        positions = self._build_positions(account, api_positions_pnl, False)
        with self._positions_lock:
            if version != self._position_version(account_key):
                logger.info("Positions changed since the API query; keeping local ones")
            elif self._changed_books(account, positions):
                logger.warning(f"Local positions of {account_key} differed from API")
                changed = self._changed_books(account, positions)
                applied = self._position_deals.setdefault(account_key, set())
                missed = self._known_deals(account_key) - applied
                missed_deals = self._missed_deals(account, missed)
                covered: MissedDeals = {}
                books = set()
                for book in changed:
                    # The answer has the oldest of the missed deals, if any. The
                    # others are still to be counted when their reports come.
                    contained = self._oldest_deals(
                        account, book, missed_deals.get(book, {}), positions
                    )
                    if contained is not None:
                        covered[book] = contained
                        books.add(book)
                    elif book not in missed_deals:
                        books.add(book)
                books = {
                    book
                    for book in books
                    if not self._half_done(
                        account, book, books, missed_deals, positions
                    )
                }
                rest = {
                    book: {
                        deal: quantity
                        for deal, quantity in missed_deals[book].items()
                        if deal not in covered[book]
                    }
                    for book in books & set(missed_deals)
                }
                positions = self._without_offsets(account, positions, rest)
                self._take_answer(account, books, positions, covered)
                if account.account_type == AccountType.Stock:
                    # Check them once the reports of the others have come.
                    self._stale_offsets.setdefault(account_key, set()).update(
                        book for book, deals in rest.items() if deals
                    )
                done = {deal for book in books for deal in covered.get(book, {})}
                # An answer without a deal to explain it may just be late.
                if changed - books or missed - done or books - set(missed_deals):
                    self._suspect_positions.add(account_key)
                    self._recovery.request(
                        account_key, POSITION_QUIET_SECONDS, forced=True
                    )

    def _oldest_deals(
        self,
        account: Account,
        book: Book,
        deals: Dict[Tuple[str, str], int],
        positions: Positions,
    ) -> Optional[Dict[Tuple[str, str], int]]:
        """Return the oldest of these deals that give the answer, or None.

        If several numbers of deals do, the most are taken: those in between cancel
        out, so the lots are right whether or not the answer had them.
        """
        moved = self._moved(account, book, positions)
        items, total, counts = list(deals.items()), 0, []
        for number, (_deal, quantity) in enumerate(items, 1):
            total += quantity
            if total == moved:
                counts.append(number)
        if not counts:
            return None
        count = counts[-1]
        if len(counts) > 1 and account.account_type == AccountType.Stock:
            # Margin and short may differ although their sum does not.
            wanted = self._rows(book, positions)
            states = self._after_each_deal(account, book, items[:count])
            count = next(
                (n for n in reversed(counts) if states[n - 1] == wanted), count
            )
        return dict(items[:count])

    def _rows(self, book: Book, positions: Positions) -> Set[Tuple]:
        return {
            (key, p.direction, p.quantity)
            for key, p in positions.items()
            if self._book(p) == book and p.quantity
        }

    def _after_each_deal(
        self, account: Account, book: Book, deals: List[Tuple[Tuple[str, str], int]]
    ) -> List[Set[Tuple]]:
        """Return what a book would be after each of these deals, changing nothing."""
        account_key = self._get_account_key(account)
        trial = copy.copy(self)
        trial._last_deal_time = {}
        trial._stock_positions = {
            account_key: {
                key: copy.copy(p)
                for key, p in self._stock_positions.get(account_key, {}).items()
                if self._book(p) == book
            }
        }
        with self._trade_lock:
            orders = [
                (self._trades[account_key, order_id].order, abs(quantity))
                for (order_id, _seq), quantity in deals
            ]
        states = []
        for order, quantity in orders:
            trial._update_stock_position(
                account, book[0], order.action, quantity, 0.0, order.order_cond
            )
            states.append(self._rows(book, trial._stock_positions[account_key]))
        return states

    def _without_offsets(
        self, account: Account, positions: Positions, rest: MissedDeals
    ) -> Positions:
        """Return the answer with offsets that leave out the deals it does not have."""
        if account.account_type != AccountType.Stock or not any(rest.values()):
            return positions
        trades_sum = self._sum_yd_offsets(
            account, {deal for deals in rest.values() for deal in deals}
        )
        result: Dict[Tuple[str, StockOrderCond], StockPosition] = {}
        stocks = cast(Dict[Tuple[str, StockOrderCond], StockPosition], positions)
        for row, position in stocks.items():
            position = copy.copy(position)
            if rest.get(self._book(position)):
                position.yd_offset_quantity = self._calculate_yd_offset_for_position(
                    position.code,
                    position.cond,
                    position.direction,
                    position.yd_quantity,
                    trades_sum,
                )
            result[row] = position
        return result

    def _convert_api_positions(
        self, api_positions, account: Account
    ) -> Union[List[StockPosition], List[FuturesPosition]]:
        """Convert API position format to our StockPosition/FuturesPosition format.

        For stock positions, yd_offset_quantity is computed from today's filled
        trades via _load_and_sum_today_trades + _calculate_yd_offset_for_position
        so the immediately returned yd_remaining_quantity is correct even when
        the position is new to local state. This matches the calculation that
        the background sync thread performs and means callers cannot observe a
        misleading yd_offset_quantity=0 transient value.

        Args:
            api_positions: Positions from api.list_positions()
            account: Account (to determine type)

        Returns:
            List of StockPosition or FuturesPosition
        """
        if not api_positions:
            if account.account_type == AccountType.Stock:
                stock_result: List[StockPosition] = []
                return stock_result
            else:
                futures_result: List[FuturesPosition] = []
                return futures_result

        # Process based on account type
        if account.account_type == AccountType.Stock:
            trades_sum = self._load_and_sum_today_trades(account)
            stock_list: List[StockPosition] = []
            for pnl in api_positions:
                if isinstance(pnl, SjStockPosition):
                    yd_offset = self._calculate_yd_offset_for_position(
                        code=pnl.code,
                        cond=pnl.cond,
                        direction=pnl.direction,
                        yd_quantity=pnl.yd_quantity,
                        trades_sum=trades_sum,
                    )
                    pos = StockPosition(
                        code=pnl.code,
                        direction=pnl.direction,
                        quantity=pnl.quantity,
                        yd_quantity=pnl.yd_quantity,
                        yd_offset_quantity=yd_offset,
                        cond=pnl.cond,
                    )
                    stock_list.append(pos)
            return stock_list
        else:
            futures_list: List[FuturesPosition] = []
            for pnl in api_positions:
                if isinstance(pnl, SjFuturePosition):
                    pos = FuturesPosition(
                        code=pnl.code,
                        direction=pnl.direction,
                        quantity=pnl.quantity,
                    )
                    futures_list.append(pos)
            return futures_list

    def _compare_and_sync_stock(
        self, api_positions, local_positions: List[StockPosition], account: Account
    ) -> None:
        """Compare stock positions and sync if inconsistent.

        Args:
            api_positions: Positions from API
            local_positions: Local tracked positions (not used, kept for compatibility)
            account: Account being compared
        """
        account_key = self._get_account_key(account)

        # Build dict from API positions for easy lookup
        api_dict: Dict[Tuple[str, StockOrderCond], SjStockPosition] = {}
        for pnl in api_positions:
            if isinstance(pnl, SjStockPosition):
                key = (pnl.code, pnl.cond)
                api_dict[key] = pnl

        # Get local internal positions directly
        local_dict = self._stock_positions.get(account_key, {})

        # Find inconsistencies
        inconsistencies: List[StockInconsistency] = []

        # Check positions in API but not in local
        for key, api_pos in api_dict.items():
            if key not in local_dict:
                inconsistencies.append(
                    {
                        "type": "missing_local",
                        "code": api_pos.code,
                        "cond": api_pos.cond,
                        "api": api_pos,
                        "local": None,
                    }
                )
            else:
                local_pos = local_dict[key]
                # Compare quantity and yd_quantity
                if (
                    api_pos.quantity != local_pos.quantity
                    or api_pos.yd_quantity != local_pos.yd_quantity
                ):
                    inconsistencies.append(
                        {
                            "type": "mismatch",
                            "code": api_pos.code,
                            "cond": api_pos.cond,
                            "api": api_pos,
                            "local": local_pos,
                        }
                    )

        # Check positions in local but not in API
        for key, local_pos in local_dict.items():
            if key not in api_dict:
                inconsistencies.append(
                    {
                        "type": "missing_api",
                        "code": local_pos.code,
                        "cond": local_pos.cond,
                        "api": None,
                        "local": local_pos,
                    }
                )

        # If inconsistencies found, check if recent deals and log/sync
        if inconsistencies:
            self._handle_inconsistencies_stock(inconsistencies, account, api_dict)

    def _handle_inconsistencies_stock(
        self,
        inconsistencies: List[StockInconsistency],
        account: Account,
        api_dict: Dict[Tuple[str, StockOrderCond], SjStockPosition],
    ) -> None:
        """Handle stock position inconsistencies - log and update local.

        Args:
            inconsistencies: List of inconsistency dicts
            account: Account object
            api_dict: Dict of API positions by (code, cond)
        """
        # Log all inconsistencies
        for inc in inconsistencies:
            if inc["type"] == "mismatch":
                api_pos = inc["api"]
                local_pos = inc["local"]
                assert api_pos is not None and local_pos is not None
                logger.warning(
                    f"Position inconsistency detected for {inc['code']} [{inc['cond']}]: "
                    f"API(qty={api_pos.quantity}, yd={api_pos.yd_quantity}) vs "
                    f"Local(qty={local_pos.quantity}, yd={local_pos.yd_quantity}). "
                    f"Updating local from API."
                )
            elif inc["type"] == "missing_local":
                api_pos = inc["api"]
                assert api_pos is not None
                logger.warning(
                    f"Position {inc['code']} [{inc['cond']}] exists in API but not in local. "
                    f"Adding to local: qty={api_pos.quantity}, yd={api_pos.yd_quantity}"
                )
            elif inc["type"] == "missing_api":
                local_pos = inc["local"]
                assert local_pos is not None
                logger.warning(
                    f"Position {inc['code']} [{inc['cond']}] exists in local but not in API. "
                    f"Removing from local: qty={local_pos.quantity}, yd={local_pos.yd_quantity}"
                )

        # Update local positions from API
        self._update_local_from_api_stock(account, api_dict)

    def _update_local_from_api_stock(
        self,
        account: Account,
        api_dict: Dict[Tuple[str, StockOrderCond], SjStockPosition],
    ) -> None:
        """Update local stock positions from API positions.

        Args:
            account: Account object
            api_dict: Dict of API positions by (code, cond)
        """
        # Get trades_sum to calculate yd_offset_quantity
        trades_sum = self._load_and_sum_today_trades(account)
        account_key = self._get_account_key(account)

        # Clear existing positions for this account
        self._stock_positions[account_key] = {}

        # Rebuild from API with correct yd_offset_quantity
        for (code, cond), api_pos in api_dict.items():
            yd_offset = self._calculate_yd_offset_for_position(
                code=code,
                cond=cond,
                direction=api_pos.direction,
                yd_quantity=api_pos.yd_quantity,
                trades_sum=trades_sum,
            )

            position = StockPosition(
                code=code,
                direction=api_pos.direction,
                quantity=api_pos.quantity,
                yd_quantity=api_pos.yd_quantity,
                yd_offset_quantity=yd_offset,
                cond=cond,
            )
            self._stock_positions[account_key][(code, cond)] = position

        logger.info(f"Updated local stock positions from API for account {account_key}")

    def _update_local_from_api_futures(self, account_key: str, api_positions) -> None:
        """Update local futures positions from API (directly overwrite).

        Args:
            account_key: Account key
            api_positions: List of positions from api.list_positions()
        """
        # Clear and rebuild
        self._futures_positions[account_key] = {}

        for pnl in api_positions:
            if isinstance(pnl, SjFuturePosition):
                position = FuturesPosition(
                    code=pnl.code,
                    direction=pnl.direction,
                    quantity=pnl.quantity,
                )
                self._futures_positions[account_key][pnl.code] = position

        logger.info(
            f"Updated local futures positions from API for account {account_key}"
        )

    def _internal_callback(
        self, state: OrderState, data: Union[StockDeal, FuturesDeal, Dict]
    ) -> None:
        """Internal callback wrapper that chains to user callback.

        Args:
            state: OrderState enum value
            data: Order/deal data dictionary
        """
        if self._closed:
            return

        apply_position = True
        event_data = cast(Dict, data)
        is_combo = self._is_combo_event(state, event_data)
        if self._live_trade_sync_enabled:
            self._observe_report(state, event_data)

        # Project Trade state before positions and the user callback.
        if (
            self._live_trade_sync_enabled
            and not is_combo
            and state
            in (
                OrderState.StockOrder,
                OrderState.FuturesOrder,
            )
        ):
            order_data = event_data
            resolved = self._project_order_event(order_data)
            if resolved:
                self._replay_deferred_deals(self._order_trade_key(order_data))
            if not resolved and self._schedule_new_order_resolution(state, order_data):
                return
            if not resolved:
                self._defer_order_event(state, order_data)
                return
        elif not is_combo and state in (OrderState.StockDeal, OrderState.FuturesDeal):
            deal_data = event_data
            if self._has_deal_identity(deal_data):
                event_key = self._deal_event_key(deal_data)
                with self._trade_lock:
                    apply_position = event_key not in self._seen_deal_events
                    self._seen_deal_events.add(event_key)
                self._project_deal_safely(deal_data)

        # Process position update next.
        if apply_position:
            self._apply_deal_to_positions(state, event_data)

        # Then call user callback if registered.
        self._notify_user_callback(state, data)

    def _project_deal_safely(self, data: Dict) -> None:
        """Project a deal; a malformed one must not reach Shioaji as an error."""
        try:
            self._project_deal_event(data)
        except Exception as e:
            logger.error(f"Failed to project deal {data.get('trade_id')}: {e}")
            account_key = self._deal_event_key(data)[0]
            self._recovery.request(account_key, RECHECK_SECONDS, forced=True)

    @staticmethod
    def _has_deal_identity(data: Dict) -> bool:
        """Return whether a deal report can be told apart from others."""
        needed = ("trade_id", "exchange_seq", "broker_id", "account_id")
        return all(name in data for name in needed)

    def _apply_deal_to_positions(self, state: OrderState, data: Dict) -> None:
        """Apply a deal unless the last position query already contained it."""
        if state not in (OrderState.StockDeal, OrderState.FuturesDeal):
            return
        with self._positions_lock:
            if self._live_trade_sync_enabled and self._has_deal_identity(data):
                account_key = f"{data['broker_id']}{data['account_id']}"
                deal = self._deal_event_key(data)[1:]
                if deal in self._position_deals.get(account_key, set()):
                    if self.sync_threshold > 0:
                        self._last_deal_time[account_key] = datetime.datetime.now()
                    self._recovery.request(account_key, RECHECK_SECONDS, forced=True)
                    return
                self._position_revisions[account_key] = (
                    self._position_revisions.get(account_key, 0) + 1
                )
                now = self._last_deal_monotonic[account_key] = time.monotonic()
                code = data.get("full_code") or data["code"]
                self._last_code_deal.setdefault(account_key, {})[code] = now
                self._position_deals.setdefault(account_key, set()).add(deal)
                if now < self._unexplained_until.get(account_key, 0.0):
                    self._recovery.request(
                        account_key, POSITION_QUIET_SECONDS, forced=True
                    )
            self.on_order_deal_event(state, cast(StockDeal, data))

    def set_order_callback(self, callback: OrderDealCallback) -> None:
        """Set user callback for order deal events.

        This allows users to register their own callback while still
        maintaining automatic position synchronization.

        Args:
            callback: User callback function with signature (state, data) -> None

        Example:
            >>> sync = PositionSync(api)
            >>> def my_callback(state, data):
            ...     print(f"Deal event: {data}")
            >>> sync.set_order_callback(my_callback)
        """
        self._user_callback = callback

    def on_order_deal_event(
        self, state: OrderState, data: Union[StockDeal, FuturesDeal, Dict]
    ) -> None:
        """Callback for order deal events.

        Args:
            state: OrderState enum value
            data: Order/deal data dictionary
        """
        # Handle stock deals
        if state == OrderState.StockDeal:
            self._update_position(cast(StockDeal, data), is_futures=False)
        # Handle futures deals
        elif state == OrderState.FuturesDeal:
            self._update_position(cast(FuturesDeal, data), is_futures=True)

    def _update_position(
        self, deal: Union[StockDeal, FuturesDeal], is_futures: bool = False
    ) -> None:
        """Update position based on deal event.

        Args:
            deal: Deal data from callback
            is_futures: True if futures/options deal, False if stock deal
        """
        # For futures, use full_code to get complete contract code
        # For stocks, use code
        if is_futures:
            code: str = deal.get("full_code") or deal["code"]  # type: ignore[assignment]
        else:
            code = cast(str, deal["code"])

        action = self._normalize_direction(cast(str, deal["action"]))
        quantity = deal.get("quantity", 0)
        price = deal.get("price", 0)
        broker_id = cast(str, deal["broker_id"])
        account_id = cast(str, deal["account_id"])

        # Create AccountDict from deal data
        account: AccountDict = {
            "broker_id": broker_id,
            "account_id": account_id,
        }

        if is_futures:
            self._update_futures_position(account, code, action, quantity, price)
        else:
            order_cond = self._normalize_cond(
                cast(str, deal.get("order_cond", StockOrderCond.Cash))
            )
            self._update_stock_position(
                account, code, action, quantity, price, order_cond
            )

    def _is_day_trading_offset(
        self, code: str, account_key: str, action: Action, order_cond: StockOrderCond
    ) -> Tuple[bool, Optional[StockOrderCond]]:
        """Check if this is a day trading offset transaction.

        Day trading rules:
        - MarginTrading Buy + ShortSelling Sell = offset MarginTrading today's quantity
        - ShortSelling Sell + MarginTrading Buy = offset ShortSelling today's quantity
        - Cash Buy + Cash Sell = offset Cash today's quantity
        - Cash Sell (short) + Cash Buy = offset Cash today's quantity

        Returns:
            (is_day_trading, opposite_cond)
        """
        # MarginTrading + ShortSelling day trading
        if order_cond == StockOrderCond.ShortSelling and action == Action.Sell:
            # Check if there's today's MarginTrading position
            margin_key = (code, StockOrderCond.MarginTrading)
            if margin_key in self._stock_positions.get(account_key, {}):
                margin_pos = self._stock_positions[account_key][margin_key]
                # Today's quantity = quantity - (yd_quantity - yd_offset_quantity)
                yd_remaining = margin_pos.yd_quantity - margin_pos.yd_offset_quantity
                today_qty = margin_pos.quantity - yd_remaining
                if today_qty > 0:
                    return True, StockOrderCond.MarginTrading

        if order_cond == StockOrderCond.MarginTrading and action == Action.Buy:
            # Check if there's today's ShortSelling position
            short_key = (code, StockOrderCond.ShortSelling)
            if short_key in self._stock_positions.get(account_key, {}):
                short_pos = self._stock_positions[account_key][short_key]
                # Today's quantity = quantity - (yd_quantity - yd_offset_quantity)
                yd_remaining = short_pos.yd_quantity - short_pos.yd_offset_quantity
                today_qty = short_pos.quantity - yd_remaining
                if today_qty > 0:
                    return True, StockOrderCond.ShortSelling

        # Cash day trading
        if order_cond == StockOrderCond.Cash:
            cash_key = (code, StockOrderCond.Cash)
            if cash_key in self._stock_positions.get(account_key, {}):
                cash_pos = self._stock_positions[account_key][cash_key]
                # Buy then Sell or Sell then Buy
                if cash_pos.direction != action:
                    # Today's quantity = quantity - (yd_quantity - yd_offset_quantity)
                    yd_remaining = cash_pos.yd_quantity - cash_pos.yd_offset_quantity
                    today_qty = cash_pos.quantity - yd_remaining
                    if today_qty > 0:
                        return True, StockOrderCond.Cash

        return False, None

    def _update_stock_position(
        self,
        account: Union[Account, AccountDict],
        code: str,
        action: Action,
        quantity: int,
        price: float,
        order_cond: StockOrderCond,
    ) -> None:
        """Update stock position.

        Args:
            account: Account object or AccountDict from deal callback
            code: Stock code
            action: Buy or Sell action
            quantity: Trade quantity
            price: Trade price
            order_cond: Order condition (Cash, MarginTrading, ShortSelling)
        """
        account_key = self._get_account_key(account)

        # Initialize account dict if needed
        if account_key not in self._stock_positions:
            self._stock_positions[account_key] = {}

        # Check for day trading offset
        is_day_trading, opposite_cond = self._is_day_trading_offset(
            code, account_key, action, order_cond
        )

        if is_day_trading and opposite_cond:
            # Day trading: offset today's position in opposite condition
            self._process_day_trading_offset(
                account_key, code, quantity, price, order_cond, opposite_cond, action
            )
        else:
            # Normal trading or same-cond offset
            self._process_normal_trading(
                account_key, code, action, quantity, price, order_cond
            )

        # Track deal time for smart sync
        if self.sync_threshold > 0:
            self._last_deal_time[account_key] = datetime.datetime.now()

    def _process_day_trading_offset(
        self,
        account_key: str,
        code: str,
        quantity: int,
        price: float,
        order_cond: StockOrderCond,
        opposite_cond: StockOrderCond,
        action: Action,
    ) -> None:
        """Process day trading offset transaction.

        Day trading offsets today's quantity only.
        Note: yd_quantity and yd_offset_quantity are NOT modified in day trading.
        """
        opposite_key = (code, opposite_cond)
        opposite_pos = self._stock_positions[account_key][opposite_key]

        # Calculate today's quantity: quantity - (yd_quantity - yd_offset_quantity)
        yd_remaining = opposite_pos.yd_quantity - opposite_pos.yd_offset_quantity
        today_qty = opposite_pos.quantity - yd_remaining
        offset_qty = min(quantity, today_qty)
        remaining_qty = quantity - offset_qty

        # Offset today's position (only reduce quantity, yd_quantity & yd_offset_quantity stay unchanged)
        opposite_pos.quantity -= offset_qty
        logger.info(
            f"{code} DAY-TRADE OFFSET {action} {price} x {offset_qty} "
            f"[{order_cond}] offsets [{opposite_cond}] -> {opposite_pos}"
        )

        # Remove if zero
        if opposite_pos.quantity == 0:
            del self._stock_positions[account_key][opposite_key]
            logger.info(f"{code} [{opposite_cond}] REMOVED (day trading closed)")

        # IMPORTANT: Margin/short day trading can ONLY offset today's position, NOT yesterday's position
        # Yesterday's positions can only be closed by same-condition opposite trades:
        # - MarginTrading Buy can only be closed by MarginTrading Sell (資買 → 資賣)
        # - ShortSelling Sell can only be closed by ShortSelling Buy (券賣 → 券買)
        # Therefore, if there's remaining quantity after day trading offset,
        # it should create a NEW position, not offset yesterday's position.
        if remaining_qty > 0 and order_cond == opposite_cond:
            # One cash sell may close today's shares and then yesterday's.
            self._process_normal_trading(
                account_key, code, action, remaining_qty, price, order_cond
            )
        elif remaining_qty > 0:
            self._create_or_update_position(
                account_key, code, action, remaining_qty, price, order_cond
            )

    def _process_normal_trading(
        self,
        account_key: str,
        code: str,
        action: Action,
        quantity: int,
        price: float,
        order_cond: StockOrderCond,
    ) -> None:
        """Process normal trading (non-day-trading).

        For margin/short trading with opposite direction:
        - Can only offset yesterday's position
        - Increase yd_offset_quantity, decrease quantity
        - yd_quantity never changes
        """
        key = (code, order_cond)
        position = self._stock_positions[account_key].get(key)

        if position is None:
            # Create new position
            self._create_or_update_position(
                account_key, code, action, quantity, price, order_cond
            )
        else:
            # Existing position
            if position.direction == action:
                # Same direction: add to position
                position.quantity += quantity
                logger.info(
                    f"{code} ADD {action} {price} x {quantity} [{order_cond}] -> {position}"
                )
            else:
                # Opposite direction: can only offset yesterday's position
                # Calculate yesterday's remaining
                yd_available = position.yd_quantity - position.yd_offset_quantity
                offset_qty = min(quantity, yd_available)

                if offset_qty > 0:
                    # Reduce quantity and increase yd_offset_quantity (yd_quantity never changes)
                    position.quantity -= offset_qty
                    position.yd_offset_quantity += offset_qty
                    logger.info(
                        f"{code} OFFSET YD {action} {price} x {offset_qty} [{order_cond}] -> {position}"
                    )

                    # Remove if zero
                    if position.quantity == 0:
                        del self._stock_positions[account_key][key]
                        logger.info(f"{code} CLOSED [{order_cond}] -> REMOVED")

                        if order_cond == StockOrderCond.Cash and quantity > offset_qty:
                            # Selling more than was held starts a day-trade short.
                            self._create_or_update_position(
                                account_key,
                                code,
                                action,
                                quantity - offset_qty,
                                price,
                                order_cond,
                            )

    def _create_or_update_position(
        self,
        account_key: str,
        code: str,
        action: Action,
        quantity: int,
        price: float,
        order_cond: StockOrderCond,
    ) -> None:
        """Create new position or add to existing."""
        key = (code, order_cond)
        position = self._stock_positions[account_key].get(key)

        if position is None:
            position = StockPosition(
                code=code,
                direction=action,
                quantity=quantity,
                yd_quantity=0,
                yd_offset_quantity=0,  # New position today has no offset
                cond=order_cond,
            )
            self._stock_positions[account_key][key] = position
            logger.info(
                f"{code} NEW {action} {price} x {quantity} [{order_cond}] -> {position}"
            )
        else:
            position.quantity += quantity
            logger.info(
                f"{code} ADD {action} {price} x {quantity} [{order_cond}] -> {position}"
            )

    def _update_futures_position(
        self,
        account: Union[Account, AccountDict],
        code: str,
        action: Action,
        quantity: int,
        price: float,
    ) -> None:
        """Update futures position.

        Args:
            account: Account object or AccountDict from deal callback
            code: Contract code
            action: Buy or Sell action
            quantity: Trade quantity
            price: Trade price
        """
        account_key = self._get_account_key(account)

        # Initialize account dict if needed
        if account_key not in self._futures_positions:
            self._futures_positions[account_key] = {}

        position = self._futures_positions[account_key].get(code)

        if position is None:
            # Create new position
            position = FuturesPosition(
                code=code,
                direction=action,
                quantity=quantity,
            )
            self._futures_positions[account_key][code] = position
            logger.info(f"{code} NEW {action} {price} x {quantity} -> {position}")
        else:
            # Update existing position
            if position.direction == action:
                position.quantity += quantity
            else:
                position.quantity -= quantity

            # Remove if quantity becomes zero
            if position.quantity == 0:
                del self._futures_positions[account_key][code]
                logger.info(f"{code} CLOSED {action} {price} x {quantity} -> REMOVED")
            else:
                logger.info(f"{code} {action} {price} x {quantity} -> {position}")

        # Track deal time for smart sync
        if self.sync_threshold > 0:
            self._last_deal_time[account_key] = datetime.datetime.now()

    def _normalize_direction(self, direction: Union[Action, str]) -> Action:
        """Normalize direction to Action enum.

        Args:
            direction: Action enum or string

        Returns:
            Action enum (Buy or Sell)
        """
        if isinstance(direction, Action):
            return direction
        # Convert string to Action enum/constants. Shioaji 1.5 constants are
        # Rust-backed classes and are not subscriptable like Python Enum.
        normalized = str(direction)
        if normalized.lower() == "buy":
            return Action.Buy
        if normalized.lower() == "sell":
            return Action.Sell
        try:
            return getattr(Action, normalized)
        except AttributeError:
            return Action[normalized]  # type: ignore[index]

    def _normalize_cond(self, cond: Union[StockOrderCond, str]) -> StockOrderCond:
        """Normalize order condition to StockOrderCond enum.

        Args:
            cond: StockOrderCond enum or string

        Returns:
            StockOrderCond enum
        """
        if isinstance(cond, StockOrderCond):
            return cond
        # Convert string to StockOrderCond enum/constants. Shioaji 1.5 constants
        # expose attributes but do not support StockOrderCond["Cash"].
        normalized = str(cond)
        try:
            return getattr(StockOrderCond, normalized)
        except AttributeError:
            pass
        try:
            return StockOrderCond[normalized]  # type: ignore[index]
        except (KeyError, TypeError):
            # Fallback to Cash if invalid
            return StockOrderCond.Cash
