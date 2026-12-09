"""SMK overlay comparison. All instrumentation goes into a disposable build tree."""
from pathlib import Path

from .native import prepare

HERE = Path(__file__).parent
REPLAY_SHA256 = "ac6df7edcb7d4a63afbe2471eba3d32c16f56f1374cf971ed5fa8de3d1be611b"


def _replace(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f"Executor probe needs to be updated for {old!r}")
    return source.replace(old, new)


def instrument(shared):
    # Use the normal live counters. No extra timer interrupt or sampling run.
    arm9 = shared / "arm9"
    trace = arm9 / "hw_trace.c"
    text = trace.read_text()
    marker = "static volatile bool s_exporting;"
    probe = (HERE / "measure.inc").read_text() + "\n" + (HERE / "banks.inc").read_text()
    text = _replace(text, marker, probe + "\n" + marker)
    marker = "    if (s_exporting) return;\n    TraceBlank"
    trace.write_text(_replace(text, marker,
        "    if (flags & SNESDS_TRACE_VIDEO_DEFERRED) ++bench_defer;\n" + marker))

    main = arm9 / "main.c"
    text = _replace(main.read_text(), "    if (!game->boot())",
        "    extern void ABInit(void), ABFrame(unsigned), ABFinish(void);\n"
        "    ABInit();\n    if (!game->boot())")
    text = _replace(text, "        const bool manual_trace",
        "        ABFrame(g_snesds_debug.frames);\n"
        "        if(g_snesds_debug.frames==4200){consoleSetWindow(console,0,0,32,24);ABFinish();}\n"
        "        const bool manual_trace")
    main.write_text(_replace(text, "L+R+SELECT saves trace", "Hardware benchmark"))

    # Keep the same affine row stride, DMA width and ITCM placement on both boots.
    video = arm9 / "video_hw.c"
    text = _replace(video.read_text(),
        '__attribute__((section(".itcm.PrepareMode7Fill"), long_call, noinline))',
        '__attribute__((noinline))')
    text = _replace(text, "    bool filled = false;",
        "    extern bool bench_fill;\n    extern unsigned bench_filled;\n"
        "    unsigned count=0;\n    bool filled = false;")
    line = "        out[10] = 0x001f3f3fu;"
    text = _replace(text, line, line + "\n        if (!bench_fill) continue;")
    text = _replace(text, "        filled = true;", "        ++count;filled = true;")
    marker = "    if (filled && t->use_m7_window)"
    video.write_text(_replace(text, marker, "    bench_filled+=count;\n" + marker))


def add_bindings(project, extra):
    adapter = project / "port/scene_pages.c"
    count = sum(len(page["entries"]) for page in extra)
    code = _replace((HERE / "overlay.inc").read_text(), "BENCH_COUNT", str(count))
    adapter.write_text(adapter.read_text() + code)

