# SMKDS v0.1.0

This first experimental release brings single-player *Super Mario Kart*
to the original 4 MiB Nintendo DS and DS Lite. Both race views share the
top screen. **X** switches between the course map and the rear view.
The bottom screen shows timing and memory use.

## Installation

Extract **SMKDS-v0.1.0.zip**. Copy **SMKDS.nds** and your own headerless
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

## Test coverage and limitations

The release cartridge ran from a virtual flashcart in the timed melonDS
interpreter with 4 MiB of RAM and JIT off. The only supplied game file was
`smk.sfc`. Koopa Troopa completed Mario Circuit 1 in the 50cc Mushroom Cup
and reached results in both runs. Each run matched its own reference for
all 9,296 work RAM checkpoints and all 1,024 DSP-1 table words in ARM9 RAM.

| View | Game updates per second | Extra display refreshes |
|---|---:|---:|
| Map | 59.82 | 1 |
| Rear view | 59.79 | 3 |

These emulator measurements cover the same 5,658 updates between game
boundaries 1,650 and 7,308. The second replay pressed X at 1,570. The
window excludes startup and results. The following 1,988 updates,
including the transition, averaged 54.46 updates per second in both runs.

- The screenshots show melonDS. This version has yet to be verified on a physical DS. Earlier hardware tests showed slowdowns in rear view.
- One controller is supported. Records and progress are temporary.
- The two 96-line views crop the SNES image. Color windows and some course edges can differ. Other cups and a full playthrough still need testing.

Please include the course, driver, camera view and hardware or emulator
when reporting an issue. Do not attach game or firmware files.
