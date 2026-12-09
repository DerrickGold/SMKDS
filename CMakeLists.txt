cmake_minimum_required(VERSION 3.20)
project(SMKDS LANGUAGES C CXX)

set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
  set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()

# Use the same pinned compiler and runtime for desktop and DS builds.
set(SNESRECOMP_GO_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/snesrecomp-go"
    CACHE PATH "snesrecomp-go with DSP-1 support")
set(SMK_GEN_DIR "${CMAKE_CURRENT_SOURCE_DIR}/build/gen" CACHE PATH "Generated C from tools/smk regen")
if(NOT EXISTS "${SNESRECOMP_GO_ROOT}/runtime/src/snes/dsp1.h")
  message(FATAL_ERROR "No snesrecomp-go runtime with DSP-1 support at ${SNESRECOMP_GO_ROOT}")
endif()

# Bring-up configuration: trace, watchdog and dispatch instrumentation on, IPO off.
# -DSMK_SHIPPING=ON builds the generator's compact shipping profile instead (tools/smk
# shipping): no trace, so no discovery, but it is the code the DS build runs and this is
# where its output can be compared with the bring-up build's.
option(SMK_SHIPPING "Build shipping-profile generated code with tracing off" OFF)
set(BUILD_TESTING OFF CACHE BOOL "" FORCE)
set(SNESRECOMP_ENABLE_IPO OFF CACHE BOOL "" FORCE)
if(SMK_SHIPPING)
  set(SNESRECOMP_ENABLE_TRACE OFF CACHE BOOL "" FORCE)
else()
  set(SNESRECOMP_ENABLE_TRACE ON CACHE BOOL "" FORCE)
endif()
add_subdirectory("${SNESRECOMP_GO_ROOT}/runtime" runtime)
if(SMK_SHIPPING)
  target_compile_definitions(snesrecomp_runtime PUBLIC SNESRECOMP_COMPACT_SHIPPING=1)
else()
  target_compile_definitions(snesrecomp_runtime PUBLIC
    SNESRECOMP_WATCHDOG=1 SNESRECOMP_TRACE=1 SNESRECOMP_SEMANTIC_DISPATCH_TRACE=1)
endif()
# The bus specialisation the DS build uses, here so the desktop reference can check it:
# -DSMK_FAST_BUS=0 builds the general bus for comparison. The ROM is a 512 KiB HiROM image
# held whole.
set(SMK_FAST_BUS 2 CACHE STRING "SNESRECOMP_FAST_BUS level for the runtime and generated code")
if(SMK_FAST_BUS)
  target_compile_definitions(snesrecomp_runtime PUBLIC
    SNESRECOMP_FAST_BUS=${SMK_FAST_BUS} SNESRECOMP_FAST_BUS_HIROM_SIZE=0x80000)
endif()

file(GLOB SMK_GEN_SOURCES CONFIGURE_DEPENDS "${SMK_GEN_DIR}/*.c")
if(NOT SMK_GEN_SOURCES)
  message(FATAL_ERROR "No generated C in ${SMK_GEN_DIR}; run tools/smk regen first")
endif()
add_library(smk_generated STATIC ${SMK_GEN_SOURCES})
target_include_directories(smk_generated PRIVATE "${SMK_GEN_DIR}" recomp)
target_link_libraries(smk_generated PUBLIC snesrecomp_runtime)

add_executable(SMKHeadless src/main.c port/sound_delay.c)
target_include_directories(SMKHeadless PRIVATE "${SMK_GEN_DIR}" recomp "${SNESRECOMP_GO_ROOT}/runtime/src")
target_link_libraries(SMKHeadless PRIVATE smk_generated snesrecomp_runtime)
target_compile_options(SMKHeadless PRIVATE -Wall -Wextra)
set_property(TARGET SMKHeadless PROPERTY LINKER_LANGUAGE CXX)

# The same adapter with a window, keyboard/controller input and audio, when SDL2 is installed.
find_package(PkgConfig QUIET)
if(PkgConfig_FOUND)
  pkg_check_modules(SMK_SDL2 QUIET IMPORTED_TARGET sdl2)
endif()
if(TARGET PkgConfig::SMK_SDL2)
  add_executable(SMKPlay src/main.c port/sound_delay.c)
  target_compile_definitions(SMKPlay PRIVATE SMK_WINDOW=1)
  target_include_directories(SMKPlay PRIVATE "${SMK_GEN_DIR}" recomp "${SNESRECOMP_GO_ROOT}/runtime/src")
  target_link_libraries(SMKPlay PRIVATE smk_generated snesrecomp_runtime PkgConfig::SMK_SDL2)
  target_compile_options(SMKPlay PRIVATE -Wall -Wextra)
  set_property(TARGET SMKPlay PROPERTY LINKER_LANGUAGE CXX)
endif()
