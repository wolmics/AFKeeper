cmake_minimum_required(VERSION 3.14)
project(FollowBot LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# Layout assumed:
#   Botcraft/        <- your clone of adepierre/Botcraft (master)
#   FollowBot/       <- this folder
# Configure with the game version you already use, e.g.:
#   cmake -DBOTCRAFT_GAME_VERSION=26.2 ..
set(BOTCRAFT_DIR "${CMAKE_CURRENT_SOURCE_DIR}/../Botcraft" CACHE PATH "Path to the Botcraft repository")
add_subdirectory(${BOTCRAFT_DIR} ${CMAKE_BINARY_DIR}/botcraft_build)

add_executable(FollowBot src/main.cpp)
target_link_libraries(FollowBot PRIVATE botcraft)

# Run the exe from a folder where you want botcraft_cached_credentials.json
# and followbot_profiles.txt to be stored.
set_target_properties(FollowBot PROPERTIES RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/bin")
