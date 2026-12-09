# Building SMKDS

The two supported builds target a retail DS or DS Lite with 4 MiB of main
RAM. Run Make from this project’s root. Each build writes under `build/`
in this checkout, including its Go cache, generated sources and scratch files.

## Setup

1. Install GNU Make, Bash, a host C11 compiler available as `cc`, Python 3.10 or later, Go 1.27.4 or later, and the BlocksDS SDK with Wonderful’s ARM toolchain. The default root is `/opt/wonderful`. Set `WONDERFUL_TOOLCHAIN` before invoking Make if it lives elsewhere.
2. Run `git submodule update --init --recursive`. The gitlinks select the tested [compiler](https://github.com/DerrickGold/snesrecomp-go/tree/952fe290143322944280f86c4df008bee9acb548) and [DS platform](https://github.com/DerrickGold/snesrecomp-nds/tree/f819ea845e1ae32be29eb2d5af13db3bc8e9fe0e).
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

## What runs where

- **ARM9** runs the translated game, native DSP-1 command routines and guarded race and display helpers. Compact instruction records stay resident. The loader streams ROM data and swaps title, menu and results code through three 24 KiB slots.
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
in the checkout. In the v0.1.0 build, the final generation pass reported 812 unresolved
indirect sites and four variants over the decode budget. These counts
describe the generated source before the final link. They do not measure
how often a player reaches those paths. An unhandled entry can stop
execution because there is no fallback CPU interpreter.

## Checks and release files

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

For release, `tools/release` checks the retail memory layout and external
ROM path, verifies the packed instructions and scene archive in NitroFS,
and rejects embedded dumps and diagnostic builds. It packages an explicit
list of files. The shareable artifacts are `SMKDS-v0.1.0.zip` and
`SMKDS.nds.sha256`. Verify them together with the cartridge.

```sh
cd build/release
shasum -a 256 -c SMKDS.nds.sha256
unzip -t SMKDS-v0.1.0.zip
```
