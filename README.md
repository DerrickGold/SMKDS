# SMKDS

An experimental port of *Super Mario Kart* to the original Nintendo DS and
DS Lite. It runs in 4 MiB of RAM. The top screen shows the race and course
map together. Press **X** to swap the map for a rear view. The lower screen
shows performance and memory use.

[Download v0.2.0](https://github.com/DerrickGold/SMKDS/releases/tag/v0.2.0) · [Release notes](RELEASE.md) · [Build guide](https://github.com/DerrickGold/SMKDS/blob/main/BUILDING.md)

| Title | Driver selection | Mario Circuit 1 |
|:---:|:---:|:---:|
| ![Title screen](screenshots/title.png) | ![Driver selection grid](screenshots/drivers.png) | ![Grand Prix race with the map below](screenshots/race.png) |

[See rear view and the lower performance panel](screenshots/both-screens.png).
These native-resolution screenshots are from v0.1.0 in melonDS. The counters show
emulator performance. Real hardware can run slower, especially with the
rear view active.

**v0.2.0** fixes a crash when the Mushroom Cup advances from Donut
Plains 1 to Ghost Valley 1. To upgrade, replace `SMKDS.nds` and keep
your existing `smk.sfc`.

## Play on a DS

1. Extract **`SMKDS-v0.2.0.zip`** and copy **`SMKDS.nds`** to a DLDI-compatible flashcart.
2. Put your own headerless US v1.0 cartridge dump beside it as **`smk.sfc`**. That’s the only extra file you need to play.
3. Launch **`SMKDS.nds`**, allow time for sound to load, then choose **1P GAME** and **MARIOKART GP**. Only one controller is connected.

Check that `smk.sfc` is **524,288 bytes**. Its SHA-256 should be
`2ada8919688087be60a6a48cace8f877add60c45d2e5d09e2442faa55be62a49`.

If the launcher omits the cartridge path, put `smk.sfc` at the card root.
The copy beside the cartridge takes priority. An emulator needs a DLDI
card mounted with the same file. Opening the release cartridge alone is
insufficient.

## Controls

| DS button | During a race |
|---|---|
| D-pad | Steer |
| B | Accelerate |
| Y | Brake |
| A | Use an item |
| L or R | Hop and drift |
| X | Toggle map and rear view |
| Start | Pause or resume |

## What to expect

- This is a single-player preview. Records and progress do not persist across launches.
- The port crops each half of the SNES picture to 96 lines. The course uses hardware Mode 7 rendering with tile-zero fill at the edges. Some color effects and track edges can differ from the SNES.
- The [release notes](RELEASE.md) describe the tested races and course transitions. Other drivers, later cups and a full playthrough still need testing. An unhandled code path can halt the game.

When [reporting an issue](https://github.com/DerrickGold/SMKDS/issues), include
your DS model and flashcart or emulator, the cup, course, driver and camera
view. A photo of both screens helps. Please keep ROMs and firmware out of
reports.

## Build from source

Install Go 1.27.4 or newer, Python 3.10+, a host C compiler, GNU Make and BlocksDS through
Wonderful. Follow the [build guide](https://github.com/DerrickGold/SMKDS/blob/main/BUILDING.md)
for setup and optional checks.

```sh
git clone --recurse-submodules https://github.com/DerrickGold/SMKDS.git
cd SMKDS
# Put smk.sfc and dsp1.bin in this directory.
make release
```

Plain `make` also creates the cartridge, ZIP and checksum file in
`build/release/`. For a private emulator build, use `make debug`. It
embeds your game ROM. Keep that cartridge private.

[snesrecomp-go](https://github.com/DerrickGold/snesrecomp-go) translates
the game and DSP-1 code to C. A [math generator](https://github.com/DerrickGold/SMKDS/blob/main/tools/dsp1_math.py)
builds the fixed-point tables using formulas. Only source builds need a
DSP-1 dump for translation and verification.

[snesrecomp-nds](https://github.com/DerrickGold/snesrecomp-nds)
provides DS video, sound, input and storage. ARM9 runs the game and prepares
the display. ARM7 runs the SPC700 and mixes audio.

This is an independent fan project. The [MIT license](LICENSE) covers
original port source, tools, tests and documentation. It excludes game
content, firmware, generated game and DSP-1 code and screenshots.
See [notices and credits](NOTICES.md).
