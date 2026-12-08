"""Data update coordinator for Amazon Orders, with adaptive polling."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    Address,
    AmazonAuth,
    AmazonAuthError,
    AmazonCaptchaError,
    AmazonError,
    AmazonOrdersClient,
    Order,
    Shipment,
    Tracking,
    TrackingEvent,
)
from .const import (
    CAPTCHA_BACKOFF,
    CONF_ACTIVE_INTERVAL,
    CONF_IDLE_INTERVAL,
    CONF_QUIET_END,
    CONF_QUIET_START,
    DEFAULT_ACTIVE_INTERVAL,
    DEFAULT_IDLE_INTERVAL,
    DEFAULT_QUIET_END,
    DEFAULT_QUIET_START,
    DEFAULT_STEPS,
    DOMAIN,
    EVENT_PACKAGE_UPDATE,
    MAX_NEW_TRACKING_PER_UPDATE,
    OUT_FOR_DELIVERY_MIN_STEPS,
    STORAGE_VERSION,
)

_LOGGER = logging.getLogger(__name__)

type AmazonOrdersConfigEntry = ConfigEntry[AmazonOrdersCoordinator]


@dataclass(frozen=True, slots=True)
class Package:
    """A shipment Amazon offers tracking for, with its latest state."""

    key: str
    order_id: str
    placed_text: str | None
    status_text: str | None
    status_detail: str | None
    tracking_url: str
    item_titles: tuple[str, ...]
    tracking: Tracking
    # The address on the orders list, used until the tracking page shows one.
    order_address: Address | None = None

    @property
    def status(self) -> str | None:
        """Return Amazon's state code in lower case, e.g. ``delivered``."""
        code = self.tracking.short_status or self.tracking.last_milestone
        return code.lower() if code else None

    @property
    def step_label(self) -> str | None:
        """Return the name of the current step, in the language of the website."""
        if self.tracking.status_label:
            return self.tracking.status_label
        reached = [step.label for step in self.tracking.milestones if step.reached]
        return reached[-1] if reached else None

    @property
    def step_labels(self) -> list[str]:
        """Return the names of all the steps of the delivery."""
        return [step.label for step in self.tracking.milestones if step.label]

    @property
    def address(self) -> Address | None:
        """Return where the package goes."""
        return self.tracking.address or self.order_address

    @property
    def progress(self) -> int | None:
        """Return how far the whole delivery has gone, in percent.

        Amazon gives the steps reached and how much of the stretch to the next
        step has been covered: 92 % on "Shipped" means almost out for delivery,
        which is about two thirds of the whole way.
        """
        tracking = self.tracking
        if tracking.is_complete:
            return 100
        reached = tracking.milestones_reached
        stretch = tracking.percent_complete
        if reached is None or stretch is None:
            return None
        steps = len(tracking.milestones) or DEFAULT_STEPS
        if reached >= steps:
            return 100
        covered = max(reached - 1, 0) + min(max(stretch, 0), 100) / 100
        return round(covered * 100 / (steps - 1))

    @property
    def last_event(self) -> TrackingEvent | None:
        """Return the most recent event of the tracking history."""
        return self.tracking.events[0] if self.tracking.events else None


@dataclass(frozen=True, slots=True)
class AmazonOrdersData:
    """What the entities show."""

    # Packages not delivered yet, in the order of the orders list (newest first).
    in_transit: tuple[Package, ...] = ()
    last_delivered: Package | None = None
    # Shipments whose tracking page has not been read yet.
    pending: int = 0
    # When Amazon was last read successfully. Quiet hours do not change it.
    read_at: datetime | None = None

    @property
    def next_package(self) -> Package | None:
        """Return the package closest to its delivery."""
        if not self.in_transit:
            return None
        return max(
            self.in_transit,
            key=lambda package: (
                package.tracking.milestones_reached or 0,
                package.tracking.percent_complete or 0,
            ),
        )


def shipment_key(order: Order, shipment: Shipment) -> str:
    """Return what identifies a shipment across updates."""
    query = parse_qs(urlsplit(shipment.tracking_url or "").query)
    shipment_id = (query.get("shipmentId") or [""])[0]
    package_index = (query.get("packageIndex") or ["0"])[0]
    if shipment_id:
        return f"{order.order_id}:{shipment_id}:{package_index}"
    return f"{order.order_id}:{urlsplit(shipment.tracking_url or '').path}"


# Month names in the dates of the tracking history ("mercoledì 8 ottobre").
_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("gennaio", "january"),
            ("febbraio", "february"),
            ("marzo", "march"),
            ("aprile", "april"),
            ("maggio", "may"),
            ("giugno", "june"),
            ("luglio", "july"),
            ("agosto", "august"),
            ("settembre", "september"),
            ("ottobre", "october"),
            ("novembre", "november"),
            ("dicembre", "december"),
        ),
        start=1,
    )
    for name in names
}
# Words the history may use instead of a date, as days before today.
_RELATIVE_DAYS = {"oggi": 0, "today": 0, "ieri": 1, "yesterday": 1}
_DAY_MONTH = re.compile(r"(\d{1,2})\s+([^\W\d_]+)")
_WORD = re.compile(r"[^\W\d_]+")
_HOUR_MINUTE = re.compile(r"(\d{1,2})[:.](\d{2})")


def event_date(text: str | None, today: date) -> date | None:
    """Return the date of a tracking event, e.g. "mercoledì 8 ottobre".

    The page gives no year: it is the latest one that does not put the date in
    the future. "Oggi" and "ieri" count from today. None if the text has no
    date in a language known here (Italian, English).
    """
    for word in _WORD.findall((text or "").lower()):
        if word in _RELATIVE_DAYS:
            return today - timedelta(days=_RELATIVE_DAYS[word])
    match = _DAY_MONTH.search(text or "")
    if match is None:
        return None
    month = _MONTHS.get(match.group(2).lower())
    if month is None:
        return None
    for year in (today.year, today.year - 1):
        try:
            result = date(year, month, int(match.group(1)))
        except ValueError:
            continue
        if result <= today:
            return result
    return None


def _event_minutes(text: str | None) -> int:
    match = _HOUR_MINUTE.search(text or "")
    return int(match.group(1)) * 60 + int(match.group(2)) if match else -1


def latest_delivered(packages: list[Package], today: date) -> Package | None:
    """Return the package delivered most recently.

    The orders list is sorted by order date, and a package ordered earlier can
    arrive later: the date of the latest tracking event decides. Packages
    without a readable date come after the dated ones, in the order of the list.
    """
    best: Package | None = None
    best_key: tuple[date, int] | None = None
    for package in packages:
        event = package.last_event
        day = event_date(event.date_text, today) if event else None
        if day is None:
            if best is None:
                best = package
            continue
        key = (day, _event_minutes(event.time_text))
        if best_key is None or key > best_key:
            best, best_key = package, key
    return best


def in_quiet_hours(now: time, start: time, end: time) -> bool:
    """Return True if ``now`` falls in the quiet hours from ``start`` to ``end``.

    The hours may cross midnight (23:00 to 07:00). Equal times mean no quiet hours.
    """
    if start == end:
        return False
    if start < end:
        return start <= now < end
    return now >= start or now < end


def _parse_time(value: Any, default: str) -> time:
    try:
        return time.fromisoformat(str(value))
    except ValueError:
        return time.fromisoformat(default)


def _tracking_to_dict(tracking: Tracking) -> dict[str, Any]:
    return {
        "order_id": tracking.order_id,
        "shipment_id": tracking.shipment_id,
        "tracking_id": tracking.tracking_id,
        "short_status": tracking.short_status,
        "last_milestone": tracking.last_milestone,
        "milestones_reached": tracking.milestones_reached,
        "percent_complete": tracking.percent_complete,
        "promise_message": tracking.promise_message,
        "carrier": tracking.carrier,
        "timezone": tracking.timezone,
        "seller_fulfilled": tracking.seller_fulfilled,
        "events": [
            [event.date_text, event.time_text, event.message, event.location]
            for event in tracking.events
        ],
    }


def _tracking_from_dict(data: dict[str, Any]) -> Tracking:
    return Tracking(
        order_id=data.get("order_id"),
        shipment_id=data.get("shipment_id"),
        tracking_id=data.get("tracking_id"),
        short_status=data.get("short_status"),
        last_milestone=data.get("last_milestone"),
        milestones_reached=data.get("milestones_reached"),
        percent_complete=data.get("percent_complete"),
        promise_message=data.get("promise_message"),
        carrier=data.get("carrier"),
        timezone=data.get("timezone"),
        seller_fulfilled=data.get("seller_fulfilled"),
        events=tuple(TrackingEvent(*event) for event in data.get("events") or ()),
    )


def _signature(tracking: Tracking) -> tuple[Any, ...]:
    """Return what, when it changes, is worth an event."""
    return (
        tracking.short_status,
        tracking.last_milestone,
        tracking.milestones_reached,
        tracking.percent_complete,
        tracking.promise_message,
    )


class AmazonOrdersCoordinator(DataUpdateCoordinator[AmazonOrdersData]):
    """Reads the orders list and follows each package until it is delivered.

    A delivered package never changes again, so its tracking page is read only
    once: what it said is kept, also across restarts.
    """

    config_entry: AmazonOrdersConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: AmazonOrdersConfigEntry,
        auth: AmazonAuth,
        client: AmazonOrdersClient,
    ) -> None:
        """Initialize."""
        self.auth = auth
        self.client = client
        self.idle_interval = timedelta(
            seconds=entry.options.get(CONF_IDLE_INTERVAL, DEFAULT_IDLE_INTERVAL)
        )
        self.active_interval = timedelta(
            seconds=entry.options.get(CONF_ACTIVE_INTERVAL, DEFAULT_ACTIVE_INTERVAL)
        )
        self.quiet_start = _parse_time(
            entry.options.get(CONF_QUIET_START, DEFAULT_QUIET_START),
            DEFAULT_QUIET_START,
        )
        self.quiet_end = _parse_time(
            entry.options.get(CONF_QUIET_END, DEFAULT_QUIET_END), DEFAULT_QUIET_END
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=self.idle_interval,
        )
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self._delivered: dict[str, Tracking] = {}
        self._in_transit: dict[str, Tracking] = {}
        self._first_update_done = False

    async def _async_setup(self) -> None:
        """Load what is known about the packages already delivered."""
        stored = await self._store.async_load() or {}
        for key, data in (stored.get("delivered") or {}).items():
            try:
                self._delivered[key] = _tracking_from_dict(data)
            except (TypeError, AttributeError):
                continue

    async def async_remove_store(self) -> None:
        """Delete what was stored, when the config entry is removed."""
        await self._store.async_remove()

    def _is_quiet(self) -> bool:
        """Return True if Amazon should be left alone now."""
        return in_quiet_hours(
            dt_util.now().time().replace(tzinfo=None), self.quiet_start, self.quiet_end
        )

    async def _async_update_data(self) -> AmazonOrdersData:
        # In the quiet hours nothing is read, unless a package is out for
        # delivery or some tracking pages are still to be read. The first update
        # always reads, so that entities have data.
        if (
            self.data is not None
            and not self._out_for_delivery(self.data)
            and not self.data.pending
            and self._is_quiet()
        ):
            self.update_interval = self.idle_interval
            return self.data
        try:
            orders = await self.client.async_get_orders()
            data = await self._async_read_packages(orders)
        except AmazonAuthError as err:
            raise ConfigEntryAuthFailed(
                f"Amazon no longer accepts the stored session: {err}"
            ) from err
        except AmazonCaptchaError as err:
            self.update_interval = max(self.idle_interval, CAPTCHA_BACKOFF)
            raise UpdateFailed(f"Amazon answered with a CAPTCHA: {err}") from err
        except AmazonError as err:
            raise UpdateFailed(f"Cannot read the orders from Amazon: {err}") from err

        self.update_interval = (
            self.active_interval
            if self._out_for_delivery(data) or data.pending
            else self.idle_interval
        )
        return data

    @staticmethod
    def _out_for_delivery(data: AmazonOrdersData) -> bool:
        return any(
            (package.tracking.milestones_reached or 0) >= OUT_FOR_DELIVERY_MIN_STEPS
            for package in data.in_transit
        )

    async def _async_read_packages(self, orders: list[Order]) -> AmazonOrdersData:
        in_transit: list[Package] = []
        delivered: list[Package] = []
        still_in_transit: dict[str, Tracking] = {}
        seen: set[str] = set()
        pending = 0
        new_pages = 0
        store_changed = False

        for order in orders:
            for shipment in order.shipments:
                if shipment.tracking_url is None:
                    continue
                key = shipment_key(order, shipment)
                if key in seen:
                    continue
                seen.add(key)

                tracking = self._delivered.get(key)
                previous = self._in_transit.get(key)
                if tracking is None:
                    if previous is None and new_pages >= MAX_NEW_TRACKING_PER_UPDATE:
                        pending += 1
                        continue
                    try:
                        tracking = await self.client.async_get_tracking(
                            shipment.tracking_url
                        )
                    except (AmazonAuthError, AmazonCaptchaError):
                        raise
                    except AmazonError as err:
                        _LOGGER.debug("Cannot read a tracking page: %s", err)
                        if previous is None:
                            pending += 1
                            continue
                        tracking = previous
                    if previous is None:
                        new_pages += 1

                package = Package(
                    key=key,
                    order_id=order.order_id,
                    placed_text=order.placed_text,
                    status_text=shipment.status_text,
                    status_detail=shipment.status_detail,
                    tracking_url=shipment.tracking_url,
                    item_titles=tuple(
                        item.title for item in shipment.items if item.title
                    ),
                    tracking=tracking,
                    order_address=order.address,
                )
                self._fire_event_if_changed(package, previous)

                if tracking.is_complete:
                    if key not in self._delivered:
                        self._delivered[key] = tracking
                        store_changed = True
                    delivered.append(package)
                else:
                    still_in_transit[key] = tracking
                    in_transit.append(package)

        # Forget the packages that left the orders list.
        for key in [key for key in self._delivered if key not in seen]:
            del self._delivered[key]
            store_changed = True
        self._in_transit = still_in_transit
        self._first_update_done = True

        if store_changed:
            await self._store.async_save(
                {
                    "delivered": {
                        key: _tracking_to_dict(tracking)
                        for key, tracking in self._delivered.items()
                    }
                }
            )

        return AmazonOrdersData(
            in_transit=tuple(in_transit),
            last_delivered=latest_delivered(delivered, dt_util.now().date()),
            pending=pending,
            read_at=dt_util.utcnow(),
        )

    def _fire_event_if_changed(
        self, package: Package, previous: Tracking | None
    ) -> None:
        """Fire an event for a new package, a change of state or a delivery.

        Nothing is fired for what the first update finds, nor for packages
        that were already delivered when they were first seen.
        """
        if not self._first_update_done or package.key in self._delivered:
            return
        if previous is None:
            if package.tracking.is_complete:
                return
            kind = "new"
        elif package.tracking.is_complete:
            kind = "delivered" if package.tracking.is_delivered else "picked_up"
        elif _signature(previous) != _signature(package.tracking):
            kind = "update"
        else:
            return

        previous_code = (
            (previous.short_status or previous.last_milestone) if previous else None
        )
        event = package.last_event
        self.hass.bus.async_fire(
            EVENT_PACKAGE_UPDATE,
            {
                "type": kind,
                "order_id": package.order_id,
                "status": package.status,
                "previous_status": previous_code.lower() if previous_code else None,
                "step": package.tracking.milestones_reached,
                "step_label": package.step_label,
                "progress": package.progress,
                "expected": package.tracking.promise_message,
                "carrier": package.tracking.carrier,
                "items": list(package.item_titles),
                "last_event": event.message if event else None,
                "is_delivered": package.tracking.is_delivered,
                "config_entry_id": self.config_entry.entry_id,
            },
        )
