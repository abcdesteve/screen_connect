cmake_minimum_required(VERSION 3.18)
project(sc_moonlight LANGUAGES C)

set(CMAKE_C_STANDARD 11)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

# Google NDK Prefab OpenSSL 1.1.1+ (provided via app/build.gradle.kts)
find_package(openssl REQUIRED CONFIG)

set(ML_ROOT ${CMAKE_CURRENT_SOURCE_DIR}/moonlight-common-c)

# Bundled ENet from moonlight-common-c
add_subdirectory(${ML_ROOT}/enet enet_build)

# Core streaming sources of moonlight-common-c (excluding Pairing.c which needs expat;
# HTTP/HTTPS pairing is handled cleanly in Kotlin MoonlightStreamEngine)
set(ML_CORE_SOURCES
    ${ML_ROOT}/src/AudioStream.c
    ${ML_ROOT}/src/ByteBuffer.c
    ${ML_ROOT}/src/Connection.c
    ${ML_ROOT}/src/ConnectionTester.c
    ${ML_ROOT}/src/ControlStream.c
    ${ML_ROOT}/src/FakeCallbacks.c
    ${ML_ROOT}/src/InputStream.c
    ${ML_ROOT}/src/LinkedBlockingQueue.c
    ${ML_ROOT}/src/Misc.c
    ${ML_ROOT}/src/Platform.c
    ${ML_ROOT}/src/PlatformCrypto.c
    ${ML_ROOT}/src/PlatformSockets.c
    ${ML_ROOT}/src/RecorderCallbacks.c
    ${ML_ROOT}/src/RtpAudioQueue.c
    ${ML_ROOT}/src/RtpVideoQueue.c
    ${ML_ROOT}/src/RtspConnection.c
    ${ML_ROOT}/src/RtspParser.c
    ${ML_ROOT}/src/SdpGenerator.c
    ${ML_ROOT}/src/SimpleStun.c
    ${ML_ROOT}/src/VideoDepacketizer.c
    ${ML_ROOT}/src/VideoFormats.c
    ${ML_ROOT}/src/VideoStream.c
    ${ML_ROOT}/nanors/rs.c
    ${ML_ROOT}/nanors/deps/obl/oblas_common.c
    ${ML_ROOT}/nanors/deps/obl/oblas_lite.c
)

add_library(sc_moonlight SHARED
    ${ML_CORE_SOURCES}
    ${CMAKE_CURRENT_SOURCE_DIR}/moonlight_jni.c
)

target_include_directories(sc_moonlight PRIVATE
    ${ML_ROOT}/src
    ${ML_ROOT}/enet/include
    ${ML_ROOT}/nanors
    ${ML_ROOT}/nanors/deps
    ${ML_ROOT}/nanors/deps/obl
)

target_compile_definitions(sc_moonlight PRIVATE
    HAS_SOCKLEN_T
    NDEBUG
)

target_compile_options(sc_moonlight PRIVATE
    -Wno-unused-parameter
    -Wno-sign-compare
    -Wno-deprecated-declarations
)

target_link_libraries(sc_moonlight PRIVATE
    enet
    openssl::ssl
    openssl::crypto
    log
)
