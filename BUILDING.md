# Building SMKDS

The two supported builds target a retail DS or DS Lite with 4 MiB of main
RAM. Run Make from this project’s root. Each build writes under `build/`
in this checkout, including its Go cache, generated sources and scratch files.

## Setup

1. Install GNU Make, Bash, a host C11 compiler available as `cc`, Python 3.10 or later, Go 1.27.4 or later, and the BlocksDS SDK with Wonderful’s ARM toolchain. The default root is `/opt/wonderful`. Set `WONDERFUL_TOOLCHAIN` before invoking Make if it lives elsewhere.
2. Run `git submodule update --init --recursive`. The gitlinks select the tested [compiler](https://github.com/DerrickGold/snesrecomp-go/tree/1e2d28abc35482dd224443dc5d8549fff5703e76) and [DS platform](https://github.com/DerrickGold/snesrecomp-nds/tree/f819ea845e1ae32be29eb2d5af13db3bc8e9fe0e).
3. Place your own `smk.sfc` and `dsp1.bin` at the project root. The build checks both files before generation.

| Input | Size | SHA-256 |
|---|---:|---|
| `smk.sfc` (US 1.0, headerless) | 524,288 bytes | `2ada8919688087be60a6a48cace8f877add60c45d2e5d09e2442faa55be62a49` |
| `dsp1.bin` (DSP-1, little endian) | 8,192 bytes | `91e87d11e1c30d172556bed2211cce2efa94ba595f58c5d264809ef4d363a97b` |

## Build and run

| Command | Result |
|---|---|
| `make release` or `make` | External-ROM player, ZIP and SHA-256 list under `build/release/`. |
| `make debug` | Private `build/debug/SMKDS.nds` with the game ROM embedded. |
| `make run MELONDS=/path/to/melonds-stock` | Build debug and launch the custom timed melonDS interpreter. |
| `make clean` | Remove Make outputs, the local Go cache and temporary build files. |
| `make rebuild` | Clean, then build release. |
| `make help` | List controls, including the job count and compiler experiments. |

`JOBS=4` limits parallel compilation. The stock build uses multiple links
to plan memory usage. Follow `build/release/build.log` or
`build/debug/build.log` to see the individual phases. If a link fails,
check the log before using any older output in the same directory.

You can also open the debug cartridge in a DS emulator directly.
`make run` requires a custom runner with `--ram 0 --no-jit --arm9-cache timed`.
For the release cartridge, mount a DLDI card with
`smk.sfc` at its root. Use the release image to check the actual loading path.

## Experimental race LCDs

The default remains `RACE_LCD=single`. The opt-in hardware layouts require
the standalone platform with split LCD support. The pinned platform still
builds the single-screen cartridge. From the SMKDS root, run

```sh
SMK_UPSTREAM="$PWD/.." make debug RACE_LCD=dual
```

Select 1P GAME and a Grand Prix. The top LCD carries the forward camera
and HUD. X switches the bottom LCD between the course map and rear view.
The game handles the button through its usual input path. Menus and
results use the ordinary top view. The dual build offers live statistics
through Debug. The crop comparison leaves statistics disabled.

### Dual-screen scenery

Only the full-height forward and rear cameras use the extended sky.
The course map, Single setting, cropped comparison, menus and results
keep their original layout. The horizon remains at row 68. The sky uses
a short tiled gradient above the existing panorama. Two native tile
layers let the scenery keep its original size and horizontal scroll.

| Scenery | Forward lift in pixels | Rear lift in pixels |
|---|---:|---:|
| Koopa Beach clouds | 10 | 16 |
| Ghost Valley ghosts | 17 | 22 |
| Choco Island clouds | 16 | 22 |
| Mario Circuit clouds | 10 | 16 |
| Donut Plains clouds | 9 | 16 |
| Rainbow Road stars | 22 | 26 |
| Vanilla Lake snowbanks | 0 | 0 |
| Bowser Castle arches | 36 | 36 |

`port/race_sky.h` selects the palette and offsets from the course ID.
Rainbow Road stays blue above the stars and fades toward the road.
Bowser Castle keeps the 14-pixel stone band at the top. The straight
pillars extend over the orange sky. Their bases and the mountains
remain at their original heights.
For the three themes that mix clouds with scenery, the port separates
them in display memory. It uses the lower half of the paired text map
and four spare character slots for Choco Island's masked clouds.
The game still owns its original maps, graphics and palettes.

### Startup

The normal build shows a top-screen loading bar during the initial audio
transfer. It follows the upload cursor as the ARM7 acknowledges packets.
The scalar and automatic upload experiments bypass the manual progress
callback. Stock packet uploads use the platform's guarded multibyte IPL
handshake where available. Other transfers keep their usual polling path.

With the standalone DS mixer at `cf85b2e`, the logo can stay quiet
while the next sound bank loads. ARM7 processes the sound commands
throughout the transfer and restores volume once it has a full mixer tick.

Live DS play has one controller. The title's player-count panel shows
only **1P GAME**. Press B or Start to confirm. Up, Down and Select work
again on the next panel. Embedded test recordings keep the original
menu and inputs so their reference memory checks stay reproducible.

### Touch controls in the dual build

Race Options appears below the title and selection screens. Choose the
layout, HUD and volume before starting. During a race, tap anywhere on
the map or rear view to reopen the menu. The race continues while the
menu is open, so pause with Start first if needed.

| Control | Result |
|---|---|
| Modern UI | Moves the item to the upper left and the lives and coin counters to the lower left of the forward view. Time and position stay on the right. Works in both layouts. |
| Screen layout | Single uses the two original 96-row crops on top and keeps Race Options below. Dual restores the full-height forward camera and leaves the panel open. |
| Volume | Tap − or + to adjust the ARM7 mixer from 0 (mute) to 10 (full). Hold either button to repeat. |
| Debug | Shows live frame, processor, audio and memory statistics. Tap once to return to Race Options. |
| Screen off | Blanks the bottom LCD and switches off its backlight. Tap once to wake it. The top layout stays selected. |
| Back to views | Available during races only. Shows the current map or rear view below. In Single, Return to dual views restores Dual in one tap. |

X remains the game's camera control, including while the panel is open.
The initial settings are Dual, Modern UI off and full volume. Settings
last until reset. The game save and recording format are unchanged.
Debug and Screen off stay selected across a race transition until tapped.
A fatal error restores the console automatically, even from Screen off.

### Build choices

The `single` build is the original control. To change layouts on the
touchscreen, build `dual` and choose Single in Race Options.

| `RACE_LCD` | Screen layout | ARM7 sample banks |
|---|---|---|
| `single` | Existing two 96-row crops on top, stats below | C and D |
| `vram` | Same picture and panel, test the new bank assignment | D |
| `dual` | Native-size forward and rear cameras, projected course map and square markers | D |
| `crop` | Rows 4–99 and 116–211, each doubled | D |

In the dual layout the horizon is at LCD row 68. The original 32-row
scenery band ends just above it. The timer and item slot sit near the
top edge. The counters and position sit near the bottom edge. The
game's backdrop fills the extra sky. Rows 68–151 use the original
perspective at native scale. The port extends the same projection for
40 more foreground rows. The added road does not expand the game's
object range or change collisions. The port admits kart, countdown
and rescue parts into the extra sky while excluding parked entries
and splash effects. Other objects retain their source clipping.

The dual build selects `rom-rrip` for the 54-slot ROM cache. This
requires the standalone platform with `SNESDS_ROM_RRIP` support. The
other layouts retain `rom-index` (LRU). The scene builder accepts
`--experimental-runtime-layout rom-index` for a dual-screen control.
Check `scene_profile.runtime_layout` in the build manifest. Both layouts
use 4 KiB pages. Changing the layout in Race Options leaves the cache
policy alone.

The embedded dual build also uses the checkpoint range observed on
earlier laps to schedule finish reads on lap five. It tries one 4 KiB
page at a time while waiting for VBlank, up to two for the map and four
for the rear camera. External ROM builds skip this optimization because
storage latency depends on the card.

These settings leave the guest compiler, HLE, IRQ timing, ARM7 input
and tile-zero fill in the stock configuration. Look for
`features.race_lcd` and `features.video_flags` in the build manifest.
Use the same recording and both camera checks below for every comparison.
The experimental layouts need physical DS testing before release.

## What runs where

- **ARM9** runs the translated game, native DSP-1 command routines and guarded race and display helpers. Compact instruction records stay resident. The loader streams ROM data and swaps title, menu and results code through three slots of up to 24 KiB each. The build sizes them in 1 KiB steps after linking, reserving the declared startup heap (including save RAM) plus 12 KiB for file I/O, replay and allocator overhead. Only reference and scene sizing links defer the shared heap check. After resizing, the scene builder checks the final ELF and every linked scene image before publishing the cartridge. See `linked_memory.boot_heap`, `linked_memory.heap_after_boot_budget`, `scene_pages.slot_capacity` and `scene_pages.largest_page` in `SMKDS.build.json` for the measured layout.
- **ARM7** runs the SPC700, decodes audio samples and handles input. The boot upload uses batching. Gameplay keeps synchronized port accesses.
- **Video** uses the indexed renderer with scanline effects. The stock build enables tile-zero fill when the game requests it. If a scanline requires more windows than the DS provides, the renderer preserves the tint first.
- **DSP-1** commands run as native arithmetic on ARM9. The firmware dump is a private build input. The release player only reads `smk.sfc`.

### Generate the DSP-1 math independently

Both Make targets run [tools/dsp1_math.py](tools/dsp1_math.py) automatically.
To inspect just its C output without a ROM, firmware, SDK or submodules, run
`python3 tools/dsp1_math.py`. The standalone command writes to standard output.

The generator computes reciprocal seeds, square roots, a quarter-wave
sine table, inverse cosine and the projection polynomials. It expands the
symmetry of the wave at startup and builds the scale and matrix selectors
using the chip's addressing rules. ARM9 then uses ordinary indexed loads.
The root samples use eight fractional guard bits before truncation. Scale
slot 60 reproduces the wide-normalization behavior of the supported chip.
Those choices model this revision. They make no claim about how the
original manufacturer produced its tables.

The build compiles this initializer for the host and compares all 1,024
words, in little-endian order, with the final 2 KiB of the supplied image.
A difference stops generation. The scene builder replaces the pinned
translator's constant initializer in a temporary copy. The original output
and the dependencies stay untouched. The archive checker also rejects the
original program dump and complete raw data region.

### Defaults and experiments

Both targets use `GUEST_OPT=O2 DROP_UNREACHED=1 FIT=1 TILE0_REPEAT=1`
with the native game hooks and manual startup upload. The compiler applies
guest optimizations before packing. The DS `fit` tool uses the program
report, trial ELF, relocations and linker map to choose fast-memory
placement. The final link checks those limits. `SMKDS.build.json` records
the policy, memory usage, hashes and code-page sizes for the actual build.
The symbol map beside the cartridge is for local testing.

| Override | Purpose |
|---|---|
| `GUEST_OPT=O3` | Try additional loop and fill optimizations. |
| `DROP_UNREACHED=0` | Retain additional CPU-width variants for dispatch diagnosis. |
| `FIT=0` | Disable automatic fast-memory placement. |
| `TILE0_REPEAT=0` | Compare the renderer without out-of-bounds tile fill. |
| `make debug GAME_HLE=0` | Disable hand-written race replacements and use scalar startup transfers. DSP-1 device acceleration stays on. |
| `make debug SCRIPT_CALLS=auto` | Exercise compiler discovery in place of the hand-written rear-view additions. Use `SCRIPT_CALLS=1` for the configured comparison. |

Some experimental combinations exceed the retail memory budget. The
`observed/` files are dispatch targets used during generation. Keep them
in the checkout. The final generation pass in `build/release/build.log`
reports unresolved indirect sites and variants over the decode budget.
The v0.2.0 release logged 834 unresolved indirect sites and four
over-budget variants. These are static counts. They do not measure how
often a player reaches those paths. An unhandled entry can stop execution
because there is no fallback CPU interpreter.

## Checks and release files

Both targets also check the linked ARM9 dispatch table against the US ROM.
The `course_dispatch` section in `SMKDS.build.json` counts 99 sprite slots,
six object states and 36 sound slots. These tables include destinations
that the first-race replay never reaches. The check requires a 16-bit
accumulator and index entry for each callback. It does not cover every
indirect jump in the game.

If the player halts, capture the bottom screen before restarting. The
source and target are SNES addresses. The address printed after `exit`
is the DS error handler. For example, the Ghost Valley sprite selector
at `$80:C322` can jump to `$80:BC93` inside a shared routine. The pinned
compiler follows the distance table to discover both `$80:BC93` and
`$80:BC0F`. Keep the separate Bowser Castle object entries in
`recomp/bank80.cfg` and the sound tables in `recomp/bank84.cfg`.
The final cartridge check covers all three groups regardless of how
the compiler discovered each target.

The host checks below need no game or firmware files.

```sh
python3 -B -m unittest discover -s tests -p 'test_*.py'
go test ./tools/release
```

With the original private Grand Prix input recording and the calibrated
interpreter, run the optional regression check on `make debug`. It checks
9,296 ordered work RAM samples. The recording is separate from this repository.

```sh
python3 tools/check_stock_race.py --runner /path/to/melonds-stock --recording /path/to/race-finish.rec
python3 tools/check_stock_race.py --runner /path/to/melonds-stock --recording /path/to/race-finish.rec --rear-view
```

### Course transition regression

The first-race recording ends in Donut Plains 1. To exercise the reported
failure, run 50cc Mushroom Cup through round two, qualify, and continue
through results. Verify that Ghost Valley 1 reaches the starting grid
and racers move after the countdown. Check Bowser Castle 1 and the last
race separately. Use the release cartridge with an external ROM.

For a shorter emulator check, select round index 1 at the course resolver
(`$81:EC47`) by setting WRAM `$0152` before it reads the index. Advance
the human lap byte `$10C1` to `$84` just before crossing the line. Once
the player finishes, advance the other karts' lap bytes at intervals of
`$100`. Allow results and the next course to run normally. Verify that
`$0152` changes from 1 to 2 and `$0124` changes from `$13` to `$10`.
These adjustments belong only in the emulator. Keep both recorded
camera comparisons free of course and lap adjustments.

### Packaging

For release, `tools/release` checks the retail memory layout and external
ROM path, verifies the packed instructions and scene archive in NitroFS,
and rejects embedded dumps and diagnostic builds. It packages an explicit
list of files. The shareable artifacts are `SMKDS-v0.2.0.zip` and
`SMKDS.nds.sha256`. Verify them together with the cartridge.

```sh
cd build/release
shasum -a 256 -c SMKDS.nds.sha256
unzip -t SMKDS-v0.2.0.zip
```
