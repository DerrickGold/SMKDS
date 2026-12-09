cmake_minimum_required(VERSION 3.16)
project(smk_hle C CXX)
get_filename_component(root "../.." ABSOLUTE)
set(RUNTIME "${root}/snesrecomp-go/runtime" CACHE PATH "snesrecomp-go runtime")
set(rt "${RUNTIME}")
set(BUILD_TESTING OFF CACHE BOOL "")
add_compile_definitions(
    SNESRECOMP_MINIMAL_ACTIVATION_STACK=1
    SNESRECOMP_COMPACT_SHIPPING=1 SNESRECOMP_DSP1_DIRECT_PROJECTION=1
    SNESRECOMP_FAST_BUS=2 SNESRECOMP_FAST_BUS_HIROM_SIZE=0x80000
    SNESRECOMP_FAST_WRAM_CALLS=1 SNESRECOMP_FAST_BUS_DSP1_WORDS=1
    SNESRECOMP_COMPACT_THREADED_RUN=1
    SNESRECOMP_BLOCK_TRACE_MODE=SNESRECOMP_BLOCK_TRACE_LATEST
    SNESRECOMP_TRACE=0 SNESRECOMP_TRACE_RECORDER=0 SNESRECOMP_REVERSE_DEBUG=0
    SNESRECOMP_WATCHDOG=0 SNESRECOMP_COUNT_WATCHDOG_HEADERS=0)
option(REGION_STATE "Compare generated whole loops to their unhooked body and HLE" OFF)
option(GRAPH_STATE "Also compare all state guards together" OFF)
if(GRAPH_STATE)
    if(NOT REGION_STATE)
        message(FATAL_ERROR "GRAPH_STATE requires REGION_STATE")
    endif()
    set_property(SOURCE test.c APPEND PROPERTY COMPILE_DEFINITIONS SMK_CHECK_GRAPH_STATE=1)
endif()
if(REGION_STATE)
    add_compile_definitions(SNESRECOMP_MINIMAL_ENTRY_DIAGNOSTICS=1 SNESRECOMP_REGION_TEST=1)
endif()
add_subdirectory("${rt}" runtime EXCLUDE_FROM_ALL)
file(GLOB banks "${GENERATED}/*.c")
if(NOT banks OR (NOT REGION_STATE AND NOT EXISTS "${GENERATED}/race-layout.json"))
    message(FATAL_ERROR "Pass -DGENERATED=/path/to/race-generated from the stock build")
endif()
if(REGION_STATE)
    set_property(SOURCE ${banks} APPEND PROPERTY COMPILE_DEFINITIONS
        "sr_function_enter_unnamed=TestEnterUnnamed")
endif()
foreach(name IN ITEMS Sprite Project Clip ReadProjection Vector Surface Move Zone Ground Select VramQueue Unchanged Palette Heading Opponent Display ObjectView Camera Walk Handling Pace Grid Scan Karts
        Raster Timers Layout View Hide Depth Pairs Nearby TileDma TilePlan Icon Primary HudTiles HudDigits Clock Perspective Visible Shape)
    set_property(SOURCE ${banks} APPEND PROPERTY COMPILE_DEFINITIONS
        "Smk${name}Ready=Test${name}Ready")
endforeach()
set_property(SOURCE ${banks} APPEND PROPERTY COMPILE_DEFINITIONS "sr_call_indexed=TestIndexed")
add_executable(check_hle test.c "${root}/port/sound_delay.c" "${root}/port/hle/race.c"
    "${rt}/examples/minimal_game/game_module.c" ${banks})
target_link_libraries(check_hle PRIVATE snesrecomp::runtime)
target_include_directories(check_hle PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}" "${rt}/src" "${rt}/examples/minimal_game" "${GENERATED}")
