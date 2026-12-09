# Notices and credits

Copyright © 2026 Derrick Gold. The original SMKDS port source, build
tools, tests and documentation are available under the [MIT license](LICENSE).
That grant excludes game ROMs, DSP-1 firmware, code derived from either,
artwork, music, trademarks and screenshots. Super Mario Kart and the game material
shown in the screenshots belong to Nintendo and their respective rights
holders. This project is independent of Nintendo.

The playable cartridge includes translated game logic and DSP-1 routines.
Players supply the game ROM. Developers also supply a DSP-1 image when
building from source. The math generator calculates fixed-point tables and
models chip-specific behavior. The license excludes the underlying game
and firmware. Requiring a ROM does not grant rights to redistribute game
code or assets.

## Software included in the build

- [snesrecomp-go](https://github.com/DerrickGold/snesrecomp-go) and
  [snesrecomp-nds](https://github.com/DerrickGold/snesrecomp-nds) provide
  the portable runtime and DS platform. Original work in both projects
  is copyright © 2026 Derrick Gold, MIT.
- The S-DSP audio implementation and tables, the uPD77C25 core used
  for DSP-1 and related program helpers include work from
  [Snaggletooth](https://github.com/etroimcasso/Snaggletooth),
  copyright © 2026 Eric Tomasso, MIT.
- [BlocksDS](https://blocksds.skylyrac.net/) supplies libnds and FatFs.
  The shared platform adapts linker files from the SDK. The SDK and
  platform source files retain their own notices.
- The Wonderful ARM toolchain supplies the C library. The included
  [Picolibc notices](licenses/COPYING.picolibc) come from
  [the tested toolchain revision](https://codeberg.org/WonderfulToolchain/wf-picolibc/src/commit/770d868896622d726129fa99168d5d20160d0f55/COPYING.picolibc).
  See also [libnds](licenses/libnds.txt) and [FatFs](licenses/FatFs.txt).

The release archive collects these license texts in `licenses/`.
In a source checkout, see the pinned
[portable runtime notices](https://github.com/DerrickGold/snesrecomp-go/blob/952fe290143322944280f86c4df008bee9acb548/THIRD_PARTY_NOTICES.md)
and [platform notices](https://github.com/DerrickGold/snesrecomp-nds/blob/f819ea845e1ae32be29eb2d5af13db3bc8e9fe0e/THIRD_PARTY_NOTICES.md).
The screenshots were taken with melonDS. The emulator is distributed separately.
