# SMKDS v0.2.0

This release fixes a crash when loading Ghost Valley 1, the third race
of the Mushroom Cup. The compiler now finds two sprite routines reached
through a distance table. The port also supplies missing Bowser Castle
object and course sound callbacks. Both build profiles check the linked
cartridge against the course tables before packaging.

If the game halts, the bottom screen now shows the cup, round, track
and SNES addresses. Please include a photo in your report.

## Upgrading

Replace `SMKDS.nds` and keep your existing `smk.sfc`. The controls and
4 MiB DS and DS Lite requirements are unchanged.

## Installation

Extract **SMKDS-v0.2.0.zip**. Copy **SMKDS.nds** and your own headerless
US version 1.0 ROM named **smk.sfc** into the same directory on a
DLDI-compatible flashcart. The player needs no separate DSP-1 file.
If your launcher omits the cartridge path, put the ROM at the card root.
Select **1P GAME** to start.

The required game dump is 524,288 bytes with SHA-256
`2ada8919688087be60a6a48cace8f877add60c45d2e5d09e2442faa55be62a49`.
The download excludes the game ROM and DSP-1 firmware dumps.

The separate **SMKDS.nds.sha256** covers the ZIP and the extracted
cartridge. With all three files together, run `shasum -a 256 -c SMKDS.nds.sha256`
on macOS or `sha256sum -c SMKDS.nds.sha256` on Linux.

## Verification

The release player ran from a virtual flashcart with only `smk.sfc` on
the card. Tests used the timed melonDS interpreter with JIT off and
4 MiB of RAM. This build still needs a physical DS test.

- The two 50cc Mushroom Cup replays completed Mario Circuit 1 and loaded
  Donut Plains 1. Each matched all 9,296 work RAM checkpoints for its
  camera view and all 1,024 DSP-1 math table words.
- A separate accelerated test selected Donut Plains 1 and advanced lap
  counters in the emulator. The game processed results, advanced to
  Ghost Valley 1 and continued racing. Direct course checks also reached
  racing in rounds three, four and five. A full cup still needs testing.
- Clearing just the `$80:BC93` callback in emulator RAM reproduced the
  original `exit(43947)`. The new error screen identified the jump from
  `$80:C322`. The released cartridge contains the callback.

| Mario Circuit 1 view | Game updates per second | Extra display refreshes |
|---|---:|---:|
| Map | 59.82 | 1 |
| Rear view | 59.78 | 4 |

Timing covers 5,658 updates between game boundaries 1,650 and 7,308.
The rear-view replay pressed X at 1,570. The following 1,988 updates,
including results and loading, averaged 54.36 per second in both runs.

## Limitations

- This is an experimental single-player port. Records and progress are temporary.
- The screenshots show v0.1.0 in melonDS. Earlier hardware tests showed slowdowns in rear view.
- The two 96-line views crop the SNES image. Color windows and some course edges can differ. Other cups and a full playthrough still need testing.

Please include the course, driver, camera view and hardware or emulator
when reporting an issue. Do not attach game or firmware files.
