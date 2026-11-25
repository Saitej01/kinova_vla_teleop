# Standalone test (not a ROS package; COLCON_IGNORE keeps colcon away).
# Same Kortex API version as src/ros2_kortex/kortex_driver (2.5.0).
#   cd tests/kortex_speed_rate && cmake -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build
cmake_minimum_required(VERSION 3.14)
project(kortex_speed_rate CXX)
set(CMAKE_CXX_STANDARD 17)

include(FetchContent)
FetchContent_Declare(
  kinova_binary_api
  URL https://artifactory.kinovaapps.com:443/artifactory/generic-public/kortex/API/2.5.0/linux_x86-64_x86_gcc.zip
  URL_HASH MD5=64bd86e7ab8bda90ef1fc7d6a356e080
)
FetchContent_MakeAvailable(kinova_binary_api)

add_definitions(-D_OS_UNIX=1)
find_package(Threads REQUIRED)

add_executable(test_joint_speed_rate test_joint_speed_rate.cpp)
target_include_directories(test_joint_speed_rate SYSTEM PRIVATE
  ${kinova_binary_api_SOURCE_DIR}/include/client
  ${kinova_binary_api_SOURCE_DIR}/include/common
  ${kinova_binary_api_SOURCE_DIR}/include/messages
  ${kinova_binary_api_SOURCE_DIR}/include/client_stubs
  ${kinova_binary_api_SOURCE_DIR}/include)
target_link_libraries(test_joint_speed_rate
  ${kinova_binary_api_SOURCE_DIR}/lib/release/libKortexApiCpp.a Threads::Threads)
