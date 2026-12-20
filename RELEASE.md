# SMKDS v0.3.0

The race now fills the **top screen** on the original Nintendo DS and DS
Lite. The course map runs on the **touchscreen**. Press **X** to check
behind you, then press it again to bring back the map.

## What's new

- **Dual is the default.** The forward and rear cameras show more sky and road while keeping the karts at their original proportions. Course-specific scenery extends the horizon, including Rainbow Road's stars and Bowser Castle's arches.
- **Race Options** is available from the title screen. Tap the lower view during a race to change the HUD, adjust volume, switch layouts, check performance or turn off the lower screen. Press Start first to pause. Tap a dark screen to wake it.
- **Single** puts both original views on the top screen. Choose **Return to dual views** to switch back.
- **1P Game** is the only player-count option. The game can no longer get stuck waiting for a second controller.
- **A loading bar** tracks the initial audio transfer. The ARM7 mixer silences the stuck note during sound loading and restores the selected volume when playback resumes.
- **Race fixes** remove the black strip in the rear camera and a brief sprite flash during the countdown. If the game halts, the lower screen automatically shows diagnostics, even if it was turned off.

## Install or upgrade

Extract **SMKDS-v0.3.0.zip**. Copy **SMKDS.nds** and your own headerless
US v1.0 game dump named **smk.sfc** into the same directory on a
DLDI-compatible flashcart. If you're upgrading, replace just `SMKDS.nds`.
If your launcher omits the cartridge path, put `smk.sfc` at the card root.

The game dump must be 524,288 bytes with SHA-256
`2ada8919688087be60a6a48cace8f877add60c45d2e5d09e2442faa55be62a49`.
The download excludes the game ROM and DSP-1 firmware dumps. You only
need the DSP-1 file when building from source.

The separate **SMKDS.nds.sha256** covers the ZIP and the extracted
cartridge. With all three files together, run `shasum -a 256 -c SMKDS.nds.sha256`
on macOS or `sha256sum -c SMKDS.nds.sha256` on Linux.

## Verification

The dual-screen development build was tested on a physical DS.
The external-ROM release player ran on a virtual flashcart in melonDS
with 4 MiB of RAM, timed ARM9 caches and the JIT disabled.

The release build checked 1,024 DSP-1 math table entries and all 99
sprite slots, six object states and 36 sound slots in the course tables.

Two 50cc Mushroom Cup runs completed Mario Circuit 1 and loaded
Donut Plains 1. Both used the live 1P menu. After it closed, each run
matched all 9,042 reference memory samples for its camera view, from
game frame 255 through 9,296.

| Lower screen | Game updates per second | Extra display refreshes |
|---|---:|---:|
| Course map | 59.83 | 0 |
| Rear view | 59.82 | 1 |

These emulator measurements cover 5,658 updates on Mario Circuit 1
between frames 1,650 and 7,308. The rear-view run pressed X at frame
1,570. The next 1,988 updates, including results and loading, averaged
54.43 per second in both runs. Hardware timing varies by flashcart.

A separate touchscreen run checked Modern UI, volume, Single layout,
screen off, wake and returning to dual views.

## Limitations

This is a single-player preview. Settings, records and progress reset
on restart. The longer view does not change collisions or how far away
objects appear. Other cups and a full playthrough still need testing.

If you encounter a problem, report the course, driver, camera, screen
layout and hardware or emulator. A photo of the lower screen helps
diagnose a halt. Please do not attach game or firmware files.
