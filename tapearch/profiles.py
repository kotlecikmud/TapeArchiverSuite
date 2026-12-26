"""KCS signal profiles. One 'unit' is one half-cycle of the mark tone."""
from dataclasses import dataclass

MONO, STEREO, CLOCK = "mono", "stereo", "clock"
MODE_NAMES = {MONO: "Mono (classic KCS)",
              STEREO: "Stereo, alternating chunks",
              CLOCK: "Data on left + clock on right"}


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


def custom_profile(space_freq):
    """300-baud style geometry at any frequency (reads recordings of the old script)."""
    return Profile(f"Custom {space_freq:g}/{2 * space_freq:g} Hz", float(space_freq), 4)
