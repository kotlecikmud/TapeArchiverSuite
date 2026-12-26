# Tape Archiver

Store any file on audio tape as KCS-style audio and get it back bit-for-bit.
PySide6 rewrite of Filip Pawłowski's tape_data_encoder-decoder; KCS framing follows David Beazley's py-kcs.

    pip install -r requirements.txt
    python main.py
    python tests/test_roundtrip.py      # codec tests with simulated tape damage

(On Linux, live audio also needs the PortAudio library.)

## Modes

| Mode | Left | Right | Use |
|---|---|---|---|
| Mono | data | - | classic KCS |
| Stereo | even chunks | odd chunks | about half the tape time |
| Data + clock | data | clock at the space tone | unstable or very wrong tape speed |

With 2 or 3 passes in stereo, a repeated chunk moves to the other channel.

## Map each tape first
On **Tape maps**, enter the label, side, counter type and the start counter, then:
1. Press *Record to tape*. The test signal has no fixed length: press *Stop* when the tape ends.
   The current sector ID and signal time are shown. Reading back gives the side's raw capacity.
2. Rewind to the start counter and press *Read back live*. The map is drawn as the signal is read,
   and the length of the side is taken from the last block heard.
3. Around the middle (while recording or reading back) press *Mark counter* and type the counter.
   Up to four markers. Reading ends by itself after 60 s without a block, or on *Stop*.
4. Enter the end counter.

A reel counter is not linear: it turns more slowly as the take-up reel fills. The readings are used to
fit that curve. A marker with only a time or only a counter is a bookmark; *Edit markers* changes them later.
*Counter type* switches a saved map between reel and linear without reading the tape again.

Missing or weak blocks become damaged areas. On **Write to tape**, choose the map and the start counter
(*Next free* fills it in). Before every chunk the writer checks that it fits before the next damaged area;
if not, it sends carrier tone until the area (plus the safety margin) has passed. The deck keeps running.
Maps and used space are kept in `tapes.json`.

Map and write on the same deck. Counter readings are coarse, so keep a margin of a few seconds, and
reset or note the counter at the same physical spot every time. One mapped recording is one WAV on one side.

## Archive index
Each tape is one entry with its sides inside (give both sides the same label). Each side lists its files, damaged areas and free space in tape order. The first file of a recording
has the start counter you typed; later files in the same recording are estimated from their position
(marked ≈). Double-click a counter to replace it with what your deck really shows.
Files appear on a tape after you answer *Yes* to "Was it recorded?" at the end of *Play to tape*.

## Recording and restoring
1. **Write to tape**: add files, generate the WAV, press *Play to tape*. Turn off noise reduction (Dolby) and any enhancements on the computer.
2. **Verify**: rewind and press *Listen live* under **Read from tape**. Mode and speed are detected from
   the signal (turn detection off for old-script recordings or custom frequencies).
3. A file is saved only when every chunk has arrived and its SHA-256 matches. If chunks are missing,
   rewind and play that part again without pressing *New session*; the good chunks are kept.

Level: auto gain is applied in software. It cannot repair input that clips at the sound card.
When recording, start around 0 VU: a hot level flattens the edge spikes first.

## Folders
*Add folder…* archives the whole tree, including empty folders, and restores it under *Restore into*.
Symbolic links are skipped; permissions are not stored. Each file is checked and restored on its own,
so one damaged file does not spoil the rest. Every file costs two header packets, so zip folders
with very many tiny files first.

## Error correction
Reed-Solomon parity chunks are added across the file. *Dead zone to survive* sets how long a silent or
quiet gap can be rebuilt, and *Error correction %* sets how much damage in total (per group of up to
32 chunks). Several gaps need enough parity to cover all of them. Rebuilt chunks show blue.

## Long recordings and settings
*Max minutes per WAV* splits the output into `name_part1of3.wav`, ... Record them in order and decode
them in one session: don't press *New session* or close the program between parts.
All settings are kept in `config.json` next to `main.py`.

## Progress
While playing, the write tab shows the part, file and chunk being written and the time left. This comes from
`*.wav.timeline.json`, saved beside each WAV; keep the two together. While decoding, the time left is estimated
from the size and chunk count in the file header, so it is approximate.

## Format
8N2 bytes (LSB first) carrying packets:
`A5 5A | version | type | file id (4) | index (2) | total (2) | length (2) | header CRC16 | payload | CRC32`.
Type 3 packets carry parity. A file header packet (name, size, date, SHA-256, compression) is sent at the start, every 32 chunks and at the end.
Compression `auto` picks the smallest of store, zlib, bz2 and lzma.

## Old recordings
Choose *Custom frequency* and enter the old `ZERO_FREQ` (default 1400). These have no checksums.
Old image `.bin` files still open under **Tools**.

## Layout
`tapearch/` holds the codec (`modulator`, `demodulator`, `container`, `profiles`), `catalog`, `tools` and `gui/`.
The archive index is `~/.tape_archiver/catalog.json`.

## License
MIT, Copyright (c) 2025 Filip Pawłowski (kotlecikmud). See LICENSE.
