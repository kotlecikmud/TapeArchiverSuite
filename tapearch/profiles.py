"""KCS signal profiles. One 'unit' is one half-cycle of the mark tone."""
from dataclasses import dataclass

MONO, STEREO, CLOCK, CANCEL = "mono", "stereo", "clock", "cancel"
MODE_NAMES = {MONO: "Mono (classic KCS)",
              STEREO: "Stereo, alternating chunks",
              CLOCK: "Data on left + clock on right",
          CANCEL: "Noise cancelling (same data, right inverted)"}


@dataclass(frozen=True)
class Profile:
    name: str
    space_freq: float   # tone for 0; the mark tone (1) is exactly twice this
    space_cycles: int   # cycles per 0 bit; a 1 bit has twice as many

    @property
    def mark_freq(self):
        return 2 * self.space_freq

    @property
    def baud(self):
        return self.space_freq / self.space_cycles

    @property
    def bit_units(self):
        return 4 * self.space_cycles


PROFILES = [
    Profile("KCS 300 baud (original, 1200/2400 Hz)", 1200, 4),
    Profile("KCS 600 baud (1200/2400 Hz)", 1200, 2),
    Profile("KCS 1200 baud (1200/2400 Hz)", 1200, 1),
    Profile("KCS 2400 baud (2400/4800 Hz, good tape only)", 2400, 1),
]
DEFAULT_PROFILE = 2


MIN_BAUD, MAX_BAUD = 75, 3600


def custom_profile(baud):
    """Any speed: the tones follow from it, and match the presets at 300 to 2400 baud.

    A 0 bit gets enough cycles to keep the space tone near 1200 to 1600 Hz (mark is twice that).
    350 baud gives 1400 / 2800 Hz, which reads recordings of the old script.
    """
    cycles = max(1, round(1200 / baud)) if baud < 200 else 4 if baud <= 400 else 2 if baud <= 800 else 1
    space = float(baud * cycles)
    return Profile(f"Custom {baud:g} baud ({space:g}/{2 * space:g} Hz)", space, cycles)
