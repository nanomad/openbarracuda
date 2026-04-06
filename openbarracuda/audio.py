"""Audio sink management via PulseAudio/PipeWire native protocol."""

from __future__ import annotations

import logging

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
        log.warning("Razer Barracuda audio card not found")
        return False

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
        self.pulse.close()
