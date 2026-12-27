cmake_minimum_required(VERSION 3.14)
project(BotServer LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# Layout assumed:
#   Botcraft/        <- clone of adepierre/Botcraft
#   BotServer/       <- this folder
#
# Configure with the game version you already use, e.g.:
#   cmake -DBOTCRAFT_GAME_VERSION=26.2 -S BotServer -B BotServer/build
if (NOT DEFINED BOTCRAFT_GAME_VERSION)
    set(BOTCRAFT_GAME_VERSION "26.2" CACHE STRING "Minecraft version" FORCE)
endif()

set(BOTCRAFT_DIR "${CMAKE_CURRENT_SOURCE_DIR}/../Botcraft" CACHE PATH "Path to the Botcraft repository")

# Reuse the clone's existing Assets folder instead of letting Botcraft put
# them in this project's source dir.
if (NOT DEFINED BOTCRAFT_OUTPUT_DIR)
    set(BOTCRAFT_OUTPUT_DIR "${BOTCRAFT_DIR}" CACHE PATH "Botcraft output/asset directory" FORCE)
endif()

# Reuse dependencies that were already built inside the Botcraft clone.
# Botcraft builds these in-source, so a second out-of-source configure of the
# same source tree would otherwise fail.
if (NOT DEFINED ZLIB_INCLUDE_DIR AND EXISTS "${BOTCRAFT_DIR}/3rdparty/zlib/install/include/zlib.h")
    set(ZLIB_INCLUDE_DIR "${BOTCRAFT_DIR}/3rdparty/zlib/install/include" CACHE PATH "zlib include directory")
endif()
if (NOT DEFINED ZLIB_LIBRARY_RELEASE)
    file(GLOB _zlib_libraries "${BOTCRAFT_DIR}/3rdparty/zlib/install/lib/*.lib")
    if (_zlib_libraries)
        list(GET _zlib_libraries 0 _zlib_library)
        set(ZLIB_LIBRARY_RELEASE "${_zlib_library}" CACHE FILEPATH "zlib library")
        set(ZLIB_LIBRARY_DEBUG "${_zlib_library}" CACHE FILEPATH "zlib library (debug)")
    endif()
endif()
if (NOT DEFINED OPENSSL_ROOT_DIR AND EXISTS "C:/Program Files/OpenSSL-Win64/include/openssl/ssl.h")
    set(OPENSSL_ROOT_DIR "C:/Program Files/OpenSSL-Win64" CACHE PATH "OpenSSL root directory")
endif()

# We only need the library, not the examples/doc.
set(BOTCRAFT_BUILD_EXAMPLES OFF CACHE BOOL "" FORCE)
set(BOTCRAFT_BUILD_TESTS OFF CACHE BOOL "" FORCE)
set(BOTCRAFT_BUILD_DOC OFF CACHE BOOL "" FORCE)
set(BOTCRAFT_USE_OPENGL_GUI OFF CACHE BOOL "" FORCE)

add_subdirectory(${BOTCRAFT_DIR} ${CMAKE_BINARY_DIR}/botcraft_build)

add_executable(BotServer
    src/main.cpp
    src/WebSocketServer.cpp
    src/BotInstance.cpp
    src/BotRegistry.cpp
    src/BotAuth.cpp
)

target_include_directories(BotServer PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/third_party
    ${BOTCRAFT_DIR}/botcraft/private_include
    ${BOTCRAFT_DIR}/3rdparty/asio/asio/include
)

target_compile_definitions(BotServer PRIVATE
    ASIO_STANDALONE
    BOTCRAFT_MC_VERSION="${BOTCRAFT_GAME_VERSION}"
)

# Authentifier's class layout depends on this private Botcraft define.
if (BOTCRAFT_ENCRYPTION)
    target_compile_definitions(BotServer PRIVATE USE_ENCRYPTION=1)
endif()
if (WIN32)
    target_compile_definitions(BotServer PRIVATE _WIN32_WINNT=0x0601 NOMINMAX WIN32_LEAN_AND_MEAN)
endif()

find_package(OpenSSL REQUIRED COMPONENTS SSL Crypto)
target_link_libraries(BotServer PRIVATE botcraft OpenSSL::SSL OpenSSL::Crypto)

set_target_properties(BotServer PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/bin"
)
if (MSVC)
    # Botcraft and ProtocolCraft are built with the static CRT; match it so
    # std::string / shared_ptr never cross mismatched heaps.
    set_target_properties(BotServer PROPERTIES MSVC_RUNTIME_LIBRARY "MultiThreaded")
endif()

# botcraft.dll and protocolCraft.dll must be next to the server executable.
add_custom_command(TARGET BotServer POST_BUILD
    COMMAND ${CMAKE_COMMAND} -E copy_if_different
        "$<TARGET_FILE:botcraft>" "$<TARGET_FILE_DIR:BotServer>"
    COMMAND ${CMAKE_COMMAND} -E copy_if_different
        "$<TARGET_FILE:protocolCraft>" "$<TARGET_FILE_DIR:BotServer>"
)
