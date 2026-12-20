# SMKDS

Play *Super Mario Kart* on an original Nintendo DS or DS Lite with 4 MiB
of RAM. **v0.3.0** gives the race the entire top screen. Press **X** to
switch the lower screen between the course map and a live rear view.

[Releases](https://github.com/DerrickGold/SMKDS/releases) · [What's new in v0.3.0](RELEASE.md) · [Build guide](https://github.com/DerrickGold/SMKDS/blob/main/BUILDING.md)

| Course map | Rear view with Modern UI | Race Options |
|:---:|:---:|:---:|
| ![Donut Plains 1 above the course map and driver markers](screenshots/race.png) | ![Mario Circuit 1 with the forward and rear cameras on separate screens](screenshots/both-screens.png) | ![The touch panel below the race with Modern UI enabled](screenshots/options.png) |

<details>
<summary>Title, driver selection and Single layout</summary>

| 1P Game | Driver selection | Single layout |
|:---:|:---:|:---:|
| ![The title menu with 1P Game selected](screenshots/title.png) | ![Driver selection with Race Options below](screenshots/drivers.png) | ![Both views on the top screen with controls below](screenshots/single.png) |

</details>

Captured in melonDS from the v0.3.0 release player. Each image shows both
256 × 192 screens at native resolution.

## Play on a DS

**Upgrading?** Replace `SMKDS.nds` and keep your existing `smk.sfc`.

1. Extract `SMKDS-v0.3.0.zip` and copy **`SMKDS.nds`** to a DLDI-compatible flashcart.
2. Put your own headerless US v1.0 game dump beside it as **`smk.sfc`**. This is the only additional file needed to play.
3. Launch `SMKDS.nds`. Allow time for audio to load, then press **B** or **Start** to confirm **1P GAME**.

If the launcher omits the cartridge path, put `smk.sfc` at the card root.
The copy beside the cartridge takes priority. In an emulator, mount a
DLDI card containing the same file.

<details>
<summary>Check your game dump</summary>

The file should be 524,288 bytes. Its SHA-256 should be
`2ada8919688087be60a6a48cace8f877add60c45d2e5d09e2442faa55be62a49`.

</details>

## Controls

| DS button | During a race |
|---|---|
| D-pad | Steer |
| B | Accelerate |
| Y | Brake |
| A | Use an item |
| L or R | Hop and drift |
| X | Switch between the course map and rear view |
| Start | Pause or resume |

### Race Options

Set up the lower screen before a race, or tap the map or rear view to
open the panel while driving. **Opening the panel does not pause the race.**
Press Start first if you want to stop.

- **Modern UI** moves the item box to the upper left and the lives and coins to the lower left.
- **Screen layout** switches between Dual and Single. Single puts both views on the top screen, as in v0.2.0.
- **Volume** adjusts ARM7 audio from 0 to 10. Hold either button to repeat.
- **Debug** shows live performance and memory statistics. **Screen off** turns off the lower LCD and backlight. Tap the screen to return from either mode.
- **Back to views** restores the map or rear view during a race. From Single, tap **Return to dual views**.

## Compatibility

This is an experimental single-player port. Settings, records and progress
last until reset. The extended view preserves sprite proportions, but
objects can still appear at the original draw distance. Some effects and
track edges can differ from the SNES game. See the [release notes](RELEASE.md)
for test coverage.

When [reporting an issue](https://github.com/DerrickGold/SMKDS/issues),
include your DS model and flashcart or emulator, the cup, course, driver
and camera view. If the game halts, a photo of the lower screen helps.
Please keep ROMs and firmware out of reports.

## Build from source

Install Go 1.27.4 or newer, Python 3.10+, a host C compiler, GNU Make and
BlocksDS through Wonderful. Follow the [build guide](https://github.com/DerrickGold/SMKDS/blob/main/BUILDING.md)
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
