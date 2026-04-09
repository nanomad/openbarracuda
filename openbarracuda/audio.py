"""Audio sink management via PulseAudio/PipeWire native protocol."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

import pulsectl

log = logging.getLogger(__name__)

CARD_NAME_MATCH = "Razer_Barracuda"
PROFILE_OFF = "off"
# Preferred profiles in priority order — pick the first one that exists on the card.
# Names depend on the ALSA profile set (default vs razer-barracuda.conf).
PREFERRED_PROFILES = [
    "output:analog-stereo-output+input:analog-mono-input",  # razer-barracuda.conf
    "output:analog-stereo+input:mono-fallback",  # default profile set
    "output:analog-stereo",  # output-only fallback
]


class AudioManager:
    """Manages the Razer Barracuda audio card profile."""

    def __init__(self):
        self.pulse = pulsectl.Pulse("openbarracuda")
        self.card_index: int | None = None
        self.card_name: str | None = None
        self._event_task: asyncio.Task | None = None
        self._on_card_added: Callable[[], None] | None = None
        self._on_card_removed: Callable[[], None] | None = None

    def _find_card_obj(self) -> pulsectl.PulseCardInfo | None:
        """Find the card object by index. Returns None if card is gone."""
        if self.card_index is None:
            return None
        try:
            for card in self.pulse.card_list():
                if card.index == self.card_index:
                    return card
        except pulsectl.PulseError:
            pass
        return None

    def find_card(self) -> bool:
        """Find the Razer Barracuda audio card. Returns True if found."""
        try:
            for card in self.pulse.card_list():
                if CARD_NAME_MATCH in card.name:
                    self.card_index = card.index
                    self.card_name = card.name
                    log.info("Found audio card: %s (index %d)", card.name, card.index)
                    return True
        except pulsectl.PulseError as e:
            log.warning("PulseAudio error while finding card: %s", e)
        return False

    def start_watching(
        self,
        on_card_added: Callable[[], None],
        on_card_removed: Callable[[], None],
    ) -> None:
        """Start watching for card add/remove events in a background task."""
        self._on_card_added = on_card_added
        self._on_card_removed = on_card_removed
        self._event_task = asyncio.get_event_loop().create_task(self._watch_events())

    async def _watch_events(self) -> None:
        """Listen for PulseAudio card events and react."""
        try:
            # Dedicated connection — event_listen() blocks the connection.
            pulse_events = pulsectl.Pulse("openbarracuda-events")
        except pulsectl.PulseError as e:
            log.warning("Cannot connect to PulseAudio for events: %s", e)
            return

        last_event: list[pulsectl.PulseEventInfo | None] = [None]

        def _handle_event(ev: pulsectl.PulseEventInfo) -> None:
            if ev.facility == "card":
                last_event[0] = ev
            raise pulsectl.PulseLoopStop()

        try:
            pulse_events.event_mask_set("card")
            pulse_events.event_callback_set(_handle_event)
            while True:
                last_event[0] = None
                await asyncio.to_thread(pulse_events.event_listen)
                ev = last_event[0]
                if ev is None:
                    continue
                # Back on the asyncio thread — safe to use self.pulse.
                if ev.t == "new":
                    if self.find_card() and self._on_card_added:
                        self._on_card_added()
                elif ev.t == "remove" and self.card_index is not None:
                    if self._find_card_obj() is None:
                        log.info("Audio card removed")
                        self.card_index = None
                        self.card_name = None
                        if self._on_card_removed:
                            self._on_card_removed()
        except pulsectl.PulseDisconnected:
            log.info("PulseAudio event connection lost")
        except asyncio.CancelledError:
            pass
        finally:
            pulse_events.close()

    def is_profile_off(self) -> bool:
        """Check if the card profile is currently 'off'."""
        card = self._find_card_obj()
        if card is None:
            return False
        return card.profile_active.name == PROFILE_OFF

    def show_sink(self) -> bool:
        """Enable the audio card (set best available profile)."""
        card = self._find_card_obj()
        if card is None:
            return False
        available = {p.name for p in card.profile_list}
        for profile in PREFERRED_PROFILES:
            if profile in available:
                try:
                    self.pulse.card_profile_set(card, profile)
                    log.info("Audio sink shown (profile: %s)", profile)
                    return True
                except pulsectl.PulseError as e:
                    log.error("Failed to set profile %s: %s", profile, e)
        log.error("No suitable audio profile found")
        return False

    def hide_sink(self) -> bool:
        """Disable the audio card (set profile to off)."""
        card = self._find_card_obj()
        if card is None:
            log.debug("Card already gone, nothing to hide")
            return True
        try:
            self.pulse.card_profile_set(card, PROFILE_OFF)
            log.info("Audio sink hidden")
            return True
        except pulsectl.PulseError as e:
            log.error("Failed to hide sink: %s", e)
            return False

    def close(self) -> None:
        if self._event_task is not None:
            self._event_task.cancel()
        self.pulse.close()
