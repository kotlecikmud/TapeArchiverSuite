# Tape Archiver

Store any file on audio tape as KCS-style audio and get it back bit-for-bit.
PySide6 rewrite of Filip Pawłowski's tape_data_encoder-decoder; KCS framing follows David Beazley's py-kcs.

    pip install -r requirements.txt
    python main.py
    python tests/test_roundtrip.py      # codec tests with simulated tape damage
    python tests/test_planner.py        # multi-tape planning and old map conversion
    python tests/test_layout.py         # head position while reading
    python tests/test_cancel.py         # noise cancelling mode on noisy tape

(On Linux, live audio also needs the PortAudio library.)

## Modes

| Mode | Left | Right | Use |
|---|---|---|---|
| Mono | data | - | classic KCS |
| Stereo | even chunks | odd chunks | about half the tape time |
| Noise cancelling | data | same data, inverted | high noise floor, hum |

With 2 or 3 passes in stereo, a repeated chunk moves to the other channel.

The former *Data on left + clock on right* mode can no longer be written. Tapes recorded with it can still be read.

## Noise cancelling mode
Both channels carry the same signal, R with opposite polarity. The reader takes (L − R) / 2: anything common to
both channels (hum, interference) cancels, while the signal stays. Hiss that differs between the tracks only
partly averages out (about 3 dB). L and R are also read on their own, so a dropout on one channel loses nothing.
The signals are low-pass filtered first, which is where most of the resistance to hiss comes from.
It takes as much tape as Mono (twice that of Stereo) and is detected automatically. If the noise is louder
than the signal, detection can fail: turn it off under **Read from tape** and choose the mode.

* Record and play in stereo. A mono cable, "mono" switch or downmix adds L and R together and leaves silence.
## Map each tape first
On **Tape maps**, enter the label, side, counter type and the start counter, then:
1. Press *Record to tape*. The test signal has no fixed length: press *Stop* when the tape ends.
   The current index and signal time are shown. Reading back gives the side's raw capacity.
2. Rewind to the start counter and press *Read back live*. The map is drawn as the signal is read,
   and the length of the side is taken from the last block heard.
3. Around the middle (while recording or reading back) press *Mark counter* and type the counter.
   Up to four markers. Reading ends by itself after 60 s without a block, or on *Stop*.
4. Enter the end counter.

A reel counter is not linear: it turns more slowly as the take-up reel fills. The curve passes exactly through
what you read off the deck (map ends, markers with time and counter, and start or stop counters entered in the
Archive index) and follows the reel shape in between. A recording's own start counter is kept too, unless a
value you enter contradicts it. Estimates never shape the curve. A marker with only a time or only a counter is a bookmark; *Edit markers* changes them later.
*Counter type* switches a saved map between reel and linear without reading the tape again.

While reading back, the tab shows the same scope, input levels, lock state and speed history as **Read from tape**.

The test signal is always a noise cancelling signal (R is L inverted). Each channel is read on its own, errors are
listed per channel with their times, and the map serves every write mode. Maps made earlier with the
*Noise cancelling map* box ticked stay locked to that mode until mapped again.

Every block of the test signal carries its index, and the map remembers which signal it was read from. When
**Read from tape** hears that signal again (the whole tape, or what is left of it around recordings), the head
cursor goes straight to the right place on the side's map, wherever you started playing. Maps made before this
feature don't remember their signal: map the side again to link it.

The map tells **missing** blocks (red: nothing readable) from **bad CRC or weak** ones (orange: the block was there but
failed its checksum, or was much quieter than usual). Both are avoided, unless you tick *Also write on this side's bad
CRC or weak areas* under **Write to tape**. That is saved per side; keep error correction on when using it. Maps made
before this have only one kind of damage: map the side again.

Missing, bad or weak blocks become damaged areas, kept **separately for the left and right channel** (top and bottom
lane of each tape bar). In stereo mode each track skips only its own damage. Mono needs both
channels good, because the recording is on both.
Maps in an older `tapes.json` are converted automatically (the same damage on L and R); the old file is kept as
`tapes.json.v1.bak`. Map a side again to get independent channels. On **Write to tape**, choose the map and the start counter
(*Next free* fills it in). After generating, the audio is previewed on the map with a yellow outline;
*Play to tape* generates it first if needed. Before every chunk the writer checks that it fits before the next damaged area;
if not, it cuts the chunk: one piece fills the healthy tape that is left, the rest follows after the area (plus the
safety margin), on the other stereo channel, or in the next recording. Carrier tone is sent only where not even a
16-byte piece fits. The deck keeps running. *Largest chunk* is an upper limit: for each file the program picks the size up
to it that needs the least tape (small chunks cost packet overhead, large ones round the parity up further). Recordings
with cut chunks need this version or later to restore. *Next free* and the planner give whole counter numbers.
Maps and used space are kept in `tapes.json`.

Map and write on the same deck. Counter readings are coarse, so keep a margin of a few seconds, and
reset or note the counter at the same physical spot every time. One mapped recording is one WAV on one side.

## Quality over several passes (ACMS)
Map a side again with the same label and start counter and choose **Yes** to add a pass. Every pass is kept.
The side is scored in indices of about 2.8 s: Q = 0.5 mean + 0.3 worst + 0.2 read %, per channel.
Damage found in any pass stays avoided. Rereading the same recording adds less confidence than recording
the signal anew. Tick **Adaptive speed** under *Write to tape* (speed set to 1200 baud) to write each packet at
1200, 600 or 300 baud according to the indices under it. The reader follows the changes by itself.
The free space and capacity shown assume 1200 baud, so less fits on poor tape. A side that lists recordings takes no new pass.

## Quality heatmap
Under each side's tape bar, L and R are coloured by quality (green 100 %, amber 75 %, red 50 % or less, grey not
measured). A red line under a row marks tape the writer avoids. Hover for quality, blocks read, level,
fluctuation, playback level and confidence.

## Version on tape
Every file header (key `v`) and test signal block names the program version that generated it. Recordings and
signals made before 1.5 carry none. A rebuilt map keeps a file's version as `app` in `tapes.json`.

## Rebuilding a deleted map
Enter the old label, side and start counter, press **Rebuild map from tape…**, and play the whole side without
pausing. Test signal gives damage and quality; recordings are listed again with their files. Stretches where
nothing was heard are blocked until you remap them. At the end, enter the counter reading where the last sound
ended. Not recovered: custom speeds, CLK track mode, counter markers.

## Remapping a free range
Select a side, press **Remap free range…** and give the two counters. The signal stops by itself at the end of the
range; stop the deck there, rewind to the first counter and read back. The result is merged into the side:
recordings, markers and damage already marked are kept, and the range gets quality data. A range within 5 s of
a recording is refused.

## Files that do not fit on one side
The recording starts on the selected side, at the start counter. With *Plan across free space* ticked (default), what
does not fit there goes to the other free stretches of that side, then to other mapped sides, in as few recordings as
possible. Leave the counter empty to let the planner choose the place on the selected side.
Each recording is its own WAV (`name_part1of3.wav`, ...) with its own leader and file headers.
Nothing is written before you accept the layout.

### Not enough mapped tape
You can still write what fits (a chunk may be cut in the middle). The rest is saved next to the WAV as
`name.tapejob`, which holds the compressed chunks, so the original files are no longer needed. Record the parts and
answer *Yes* to "Was it recorded?". Then map another tape or side, select it, set the start counter and press
**Continue saved job…**. Repeat until the job is complete; the job file is then deleted and the later WAVs are named
`name_cont2...`. Tape length does not limit the size of a job (the 64 MB limit per file still applies). A
continuation keeps the chunk size, parity and passes; speed and channel mode may differ. With automatic planning off,
only the stretch at your counter is used and everything else waits in the job file.

To restore, play all parts in any order. What has been read of unfinished files is saved every few seconds
(`reading_progress.zip` next to `tapes.json`), so you can close the program and carry on later; *Clean* discards it.
While something is missing, **Read from tape** shows a banner with the tape, side and counter to set next. It needs the
tape maps with the recordings confirmed; on another computer it only says that data is missing.
Error correction rebuilds damaged chunks, not a whole missing part.

## Stopping the deck
The deck keeps erasing after the audio ends. Before each mapped part is played you are told where to start,
where to stop, and which counter you must never pass because an older recording begins there. The instruction
stays on screen with a countdown and turns red for the last 10 s. *Gap kept to existing recordings* (5 s by
default) is your reaction time; raise it if your counter is coarse. The program cannot stop the deck for you.

## The map while writing and reading
While writing, the chunk map is shown in full. **Detach chunk map** moves it into its own window, which can be moved,
resized or maximised and keeps updating; close it or press **Attach chunk map** to put it back.
Every map bar shows the left channel above the right: carrier tone (leader, gaps, waiting out damage, trailer),
headers, data and parity have their own colours. Scroll to zoom, drag to move, double click to open a large view.
With *Follow head when zoomed* the view stays on the cursor; dragging switches it off.

* **Writing:** the cursor moves along the planned blocks, with the counter; blocks not yet played are dim.
* **Reading:** once the file is recognised on a mapped tape, that side's stored map is shown with the head. Damaged
  areas stay red; blocks that fail or are lost turn orange. Unknown tapes are drawn against the audio time.
* Recordings noted before this version get their blocks from the `.timeline.json` beside the WAV, if it is still there.

## Archive index
Each tape is one entry with its sides inside (give both sides the same label). Each side shows its map and, in tape order, its folders and files with their start and stop counters (≈ marks an estimate; double-click to enter the real value). Right-click to edit, remove or restore. Removing frees the space; the details stay (greyed out) until a new\nrecording is confirmed over them. Point at any tape map to see what is there; double-click it for a large view. The first file of a recording
has the start counter you typed; later files in the same recording are estimated from their position
(marked ≈). Double-click a counter to replace it with what your deck really shows.
Files appear on a tape after you answer *Yes* to "Was it recorded?" at the end of *Play to tape*. You are then asked for
the end counter, with the estimate filled in. *OK* saves the number as a real reading, so check it against the deck;
*Cancel* keeps the estimate (≈).

## Recording and restoring
1. **Write to tape**: add files, generate the WAV, press *Play to tape*. Turn off noise reduction (Dolby) and any enhancements on the computer.
2. **Verify**: rewind and play it: **Read from tape** is always listening. Mode and speed are detected from
   the signal (turn detection off for old-script recordings or a custom baud rate).
3. A file is saved only when every chunk has arrived and its SHA-256 matches. If chunks are missing,
   rewind and play that part again without pressing *Clean*; the good chunks are kept.

Level: auto gain is applied in software. It cannot repair input that clips at the sound card.
When recording, start around 0 VU: a hot level flattens the edge spikes first.

## Folders
*Add folder…* archives the whole tree, including empty folders, and restores it under *Restore into*.
Symbolic links are skipped; permissions are not stored. Each file is checked and restored on its own,
so one damaged file does not spoil the rest. Every file costs two header packets, so zip folders
with very many tiny files first.

## One archive
*Pack several files or folders into one compressed archive* joins everything in the list before compressing it, so
files that resemble each other are stored once and each file no longer needs its own headers. The price: nothing can
be restored until the whole archive has been read, and damage beyond what parity repairs loses **all** of it. The
Archive index shows one entry, with the contents in its note. Restoring needs this version or later.

## Error correction
Reed-Solomon parity chunks are added across each file: at least *Error correction %* of its data chunks, rounded up
per group of up to 32 chunks (0 % adds none). A dropout is repaired if it damages no more chunks in a group than that
group has parity, so small files and large chunks survive less: raise the percentage or lower *Largest chunk* for a
bad tape. Headers are sent several times instead. Rebuilt chunks show blue.

*Parity data is written* chooses where it goes: after each file, at the end of each entry (an item of the list:
a file or a folder), or at random places across all input data, so any file's parity may sit among any other
file's chunks.

*Randomize data chunk order* also mixes the data chunks of all files. Each file's header is then written before
its first chunk, every 32 of its chunks, and again at the end of the recording. With "after each file" or "at the
end of each entry", parity follows the last data chunk of that file or entry, wherever it landed.

Both are random but repeatable: the same input gives the same layout. With either one, play the whole recording
before judging what is missing. With shuffled data there is also no time estimate while reading, and removing one
file from the Archive index frees little or no tape, because the others reach across it.

## Contents list
With *Attach the contents list (chunk map)* ticked (default), every recording (every part, too) starts with a list of **all** the files and folders of the job, with their sizes
and chunk counts, and ends with a second copy if there is room. A computer that has never seen the tape can
therefore show the whole tree at once under **Read from tape**: one line per folder and file, with a cell for each
data chunk. The list is written on both tracks in stereo and is cut into small independent packets. Without it
(box unticked, older tapes, or both copies damaged) the tree grows as file headers arrive. Older versions of the program
ignore the list.

## Long recordings and settings
*Max minutes per WAV* splits the output into `name_part1of3.wav`, ... Record them in order and decode
them in any order.
All settings are kept in `config.json` next to `main.py`.

## Waveform
By default the edge spike follows the speed (usual shape up to 1200 baud, fading to a square wave at 2400 and
above). Untick *Tune edge spike to the speed automatically* to set it by hand.

## Progress
While playing, the write tab shows the part, file and chunk being written and the time left. This comes from
`*.wav.timeline.json`, saved beside each WAV; keep the two together. While decoding, the time left is estimated
from the size and chunk count in the file header, so it is approximate.

## Format
8N2 bytes (LSB first) carrying packets:
`A5 5A | version | type | file id (4) | index (2) | total (2) | length (2) | header CRC16 | payload | CRC32`.
Type 3 packets carry parity. A file header packet (name, size, date, SHA-256, compression) is sent at the start, every 32 chunks and at the end.
Compression `auto` picks the smallest of store, zlib, bz2 and lzma.

## Custom speed
*Custom baud rate* takes 75 to 3600 baud and picks the tones itself (mark is twice space). Automatic detection only
knows the preset speeds, so turn it off and enter the same baud rate to read such a recording.

## Old recordings
Choose *Custom baud rate* as the speed and enter the old `ZERO_FREQ` divided by 4 (350 for the default 1400 Hz). These have no checksums.

## Layout
`tapearch/` holds the codec (`modulator`, `demodulator`, `container`, `profiles`), `planner`, `catalog`
and `gui/`.
The archive index is `~/.tape_archiver/catalog.json`.

## License
MIT, Copyright (c) 2025 Filip Pawłowski (kotlecikmud). See LICENSE.
