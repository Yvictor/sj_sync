"""What is known about one order, merged from reports and queries."""

import datetime
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set, Tuple

from .shioaji_compat import Deal, Status, Trade

# Reports up to this long after the first query may already be part of it.
CLOCK_MARGIN_SECONDS = 1.0

# After this long an answer with an earlier price means that it was changed back.
PRICE_SETTLE_SECONDS = 10.0

_RANK = {"Inactive": 0, "PendingSubmit": 1, "PreSubmitted": 2, "Submitted": 3}
_RANK["PartFilled"] = 4


def deal_seq(value: object) -> str:
    """Normalize a deal sequence; queries zero-pad what reports may not."""
    text = str(value)
    return text.lstrip("0") or "0" if text.isdigit() else text


def trade_deals(trade: Trade) -> List[Deal]:
    """Return the deals of a Trade, which Shioaji leaves as None at first."""
    deals = trade.status.deals
    return list(deals) if isinstance(deals, (list, tuple)) else []


def _day_of(moment: datetime.datetime) -> datetime.date:
    taipei = datetime.timezone(datetime.timedelta(hours=8))
    shifted = moment.astimezone(taipei) - datetime.timedelta(hours=6, minutes=40)
    return shifted.date()


def trading_day() -> datetime.date:
    """Return the day that reports received now belong to.

    The night session ends at 05:00 and the servers start a new day before 08:00.
    """
    return _day_of(datetime.datetime.now(datetime.timezone.utc))


def is_past_deal(deal: Deal) -> bool:
    """Return whether a deal is from an earlier day.

    Shioaji keeps the Trades of earlier days while a program runs overnight.
    """
    ts = deal.ts
    if not isinstance(ts, (int, float)) or not 1e9 < ts < 1e11:
        return False  # Not a time in seconds, so assume it is of today.
    moment = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    return _day_of(moment) < trading_day()


def trade_snapshot(trade: Trade) -> Any:
    """Return a copy of what a Trade shows now.

    Shioaji replaces the status whenever a query returns, so its quantity and its
    deals must come from the same object.
    """
    order, status = trade.order, trade.status
    deals = status.deals
    return SimpleNamespace(
        source=id(trade),
        order=order,
        contract=trade.contract,
        status=SimpleNamespace(
            id=getattr(status, "id", None),
            deal_quantity=status.deal_quantity,
            deals=list(deals) if isinstance(deals, (list, tuple)) else [],
        ),
    )


def today_quantity(trade: Trade) -> int:
    """Return how much of a Trade was filled today."""
    quantity = trade.status.deal_quantity
    if not isinstance(quantity, int):
        return 0
    past = sum(
        deal.quantity
        for deal in trade_deals(trade)
        if isinstance(deal.quantity, int) and is_past_deal(deal)
    )
    return max(quantity - past, 0)


def order_number(value: object) -> str:
    """Return a comparable order number, or nothing if it is not assigned yet."""
    text = value[:5] if isinstance(value, str) else ""
    return "" if text == "00000" else text


class OrderIdentity:
    """What is known about an order besides its ID, which can be used again."""

    def __init__(self, number: str, side: str, code: str) -> None:
        self.number = number
        self.side = side
        # Only for stocks: a futures report names the month behind TXFR1.
        self.code = code
        # Whether a New report on a later day showed another order like this.
        self.superseded = False

    def conflicts(self, other: "OrderIdentity") -> bool:
        """Return whether both describe different orders."""
        return any(
            mine and theirs and mine != theirs
            for mine, theirs in (
                (self.number, other.number),
                (self.side, other.side),
                (self.code, other.code),
            )
        )

    def learn(self, other: "OrderIdentity") -> None:
        """Fill in what was unknown."""
        self.number = self.number or other.number
        self.side = self.side or other.side
        self.code = self.code or other.code


def _number(value: Any) -> int:
    return value if isinstance(value, int) else 0


def _rank(status: Any) -> int:
    return _RANK.get(str(getattr(status, "value", status)), -1)


class TradeLedger:
    """Facts about one order that a late or incomplete source cannot undo.

    Shioaji replaces ``trade.status`` whenever a query returns, possibly with data
    older than the reports. The Trade is therefore always written from here and
    never incremented in place.
    """

    def __init__(self, trade: Trade, known_cancel: bool = True) -> None:
        self.deals: Dict[str, Deal] = {}
        self.deal_quantity = 0
        self.cancel_queried = 0
        # Cancelled quantity whose reports came before this ledger existed.
        self.cancel_base = _number(trade.status.cancel_quantity) if known_cancel else 0
        self.cancel_reported = 0
        self._created = time.time()
        self._written: Any = None  # The status object last written here
        self._answer: Any = None  # A status from a query that lacked nothing
        self._ordered = 0
        self.day = trading_day()
        self.new_reported = False
        self.unclear_cancel = False
        self.terminal: Any = None
        self.progress: Any = None
        # Reported fields with the version of the report that set them.
        self.fields: Dict[str, Tuple[int, Any]] = {}
        self.version = 0
        # Prices that a later report replaced; an old answer can bring them back.
        self._old_prices: Set[float] = set()
        self._price_reported = float("-inf")
        self.absorb(trade)

    @property
    def cancel_quantity(self) -> int:
        """Return the cancelled quantity seen by either source."""
        return max(self.cancel_queried, self.cancel_base + self.cancel_reported)

    def ordered(self, trade: Trade) -> int:
        """Return the submitted quantity, before any reduction."""
        quantity = _number(getattr(trade.order, "quantity", 0))
        self._ordered = max(self._ordered, quantity)
        return self._ordered or _number(trade.status.order_quantity)

    def _listed(self) -> int:
        return sum(deal.quantity for deal in self.deals.values())

    def touch(self) -> None:
        """Record that a report changed this order."""
        self.version += 1
        self.day = trading_day()

    @property
    def is_from_another_day(self) -> bool:
        """Return whether a report now must be for another order with this ID.

        An order that waits for the next day has no deals and is not finished.
        """
        return self.day != trading_day() and bool(self.deals or self.terminal)

    def set_fields(self, fields: Dict[str, Any]) -> None:
        """Remember fields of the current report."""
        if fields.get("modified_price"):
            if "modified_price" in self.fields:
                self._old_prices.add(self.fields["modified_price"][1])
            self._old_prices.discard(fields["modified_price"])
            self._price_reported = time.monotonic()
        self.fields.update((k, (self.version, v)) for k, v in fields.items())

    def _has_old_price(self, status: Any) -> bool:
        """Return whether a status shows a price that was changed since."""
        return (
            status.modified_price in self._old_prices
            and time.monotonic() - self._price_reported < PRICE_SETTLE_SECONDS
        )

    def is_overwritten(self, trade: Trade) -> bool:
        """Return whether a query replaced the status that was written last."""
        return trade.status is not self._written

    def add_deal(self, trade: Trade, deal: Deal) -> bool:
        """Add a reported deal once. Return whether the server must be asked."""
        seq = deal_seq(deal.seq)
        if seq in self.deals:
            return False
        self._answer = None
        listed, ordered = self._listed(), self.ordered(trade)
        if self.deal_quantity and ordered and listed + deal.quantity > ordered:
            return True  # Already counted under a sequence we cannot match.
        # A quantity without its deals probably includes this one.
        unlisted = self.deal_quantity > listed
        self.deals[seq] = deal
        self.deal_quantity = max(self.deal_quantity, self._listed())
        return unlisted

    def add_cancel(self, quantity: int, exchange_ts: float) -> bool:
        """Add a reported cancel. Return whether the server must be asked.

        Report and query times are never compared to decide what is new: queries
        only have seconds, so a report from the same second would count twice.
        """
        if exchange_ts <= self._created + CLOCK_MARGIN_SECONDS:
            self.cancel_base = 0  # The first query may already include this one.
        unclear = self.cancel_queried > self.cancel_base + self.cancel_reported
        self.cancel_reported += quantity
        self.unclear_cancel |= unclear
        self._answer = None
        return unclear

    @staticmethod
    def _finer(queried: Deal, reported: Optional[Deal]) -> Deal:
        """Return the reported deal if a query only shows the second of its time."""
        if (
            reported is not None
            and isinstance(queried.ts, (int, float))
            and isinstance(reported.ts, (int, float))
            and queried.ts == reported.ts // 1
            and queried.quantity == reported.quantity
        ):
            return reported
        return queried

    def absorb(self, trade: Trade) -> None:
        """Learn from the Trade as it is now."""
        status = trade.status
        queried = {deal_seq(deal.seq): deal for deal in trade_deals(trade)}
        new = sum(seq not in self.deals for seq in queried)
        merged = {
            seq: self._finer(deal, self.deals.get(seq)) for seq, deal in queried.items()
        }
        for seq, deal in self.deals.items():
            merged.setdefault(seq, deal)
        total = sum(deal.quantity for deal in merged.values())
        ordered = self.ordered(trade)
        if new and len(merged) > len(queried) and ordered and total > ordered:
            # Both sources describe the same deals under different sequences.
            queried_total = sum(deal.quantity for deal in queried.values())
            merged = queried if queried_total >= self._listed() else dict(self.deals)
        self.deals = merged
        self.deal_quantity = max(
            self.deal_quantity, _number(status.deal_quantity), self._listed()
        )
        self.cancel_queried = max(self.cancel_queried, _number(status.cancel_quantity))
        if status.status in (Status.Filled, Status.Cancelled):
            # A Filled concluded here from quantities is not a confirmed one.
            if status is not self._written:
                self.terminal = status.status
        elif _rank(status.status) > _rank(self.progress):
            self.progress = status.status

    def disagrees(self, trade: Trade) -> bool:
        """Return whether a query answer lacks something already known."""
        queried = {deal_seq(deal.seq) for deal in trade_deals(trade)}
        status = trade.status
        return (
            self._has_old_price(status)
            or not queried.issuperset(self.deals)
            or _number(status.deal_quantity) < self.deal_quantity
            or _number(status.cancel_quantity) < self.cancel_quantity
            or (self.terminal is not None and status.status != self.terminal)
        )

    def incomplete(self, trade: Trade) -> bool:
        """Return whether some quantity is still unaccounted for."""
        return self.unclear_cancel or (
            self.terminal == Status.Cancelled
            and self.deal_quantity + self.cancel_quantity < self.ordered(trade)
        )

    def learn_answer(self, trade: Trade, version: int) -> None:
        """Merge a query answer that was requested at ``version``."""
        if version == self.version and not self.disagrees(trade):
            self._answer = trade.status
        self.unclear_cancel &= _number(trade.status.cancel_quantity) <= (
            self.cancel_queried
        )
        self.absorb(trade)
        self.write(trade, since=version)

    def write(self, trade: Trade, since: Optional[int] = None) -> None:
        """Write the merged state to a Trade.

        Args:
            trade: Trade to update
            since: Also write fields reported after this version
        """
        for _ in range(5):
            status = trade.status
            self._write_status(trade, status, self.version if since is None else since)
            if trade.status is status:
                return
            self.absorb(trade)  # A query replaced the status meanwhile.

    def _write_status(self, trade: Trade, status: Any, since: int) -> None:
        if self.deals:
            status.deals = list(self.deals.values())
        status.deal_quantity = self.deal_quantity
        status.cancel_quantity = self.cancel_quantity
        price_lost = "modified_price" in self.fields and (
            not status.modified_price or self._has_old_price(status)
        )
        for name, (version, value) in self.fields.items():
            if version > since or (price_lost and name.startswith("modified_")):
                setattr(status, name, value)

        concluded = self._written is status and status.status == Status.Filled
        self._written = status
        # Reports carry the remaining quantity for stocks but the reduced quantity
        # for futures, so only the submitted quantity can tell what is left.
        target = self.ordered(trade) - self.cancel_quantity
        if self.deal_quantity:
            self.progress = Status.PartFilled
        if self.terminal is not None:
            status.status = self.terminal
        elif status.status == Status.Failed:
            return
        elif status is self._answer:
            return
        elif self.deal_quantity and self.deal_quantity >= target:
            status.status = Status.Filled
        elif concluded:
            status.status = self.progress
        elif _rank(self.progress) > _rank(status.status):
            status.status = self.progress
