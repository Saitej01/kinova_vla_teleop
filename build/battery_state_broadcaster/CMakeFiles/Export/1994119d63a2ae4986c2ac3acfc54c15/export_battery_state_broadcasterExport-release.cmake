#----------------------------------------------------------------
# Generated CMake target import file for configuration "Release".
#----------------------------------------------------------------

# Commands may need to know the format version.
set(CMAKE_IMPORT_FILE_VERSION 1)

# Import target "battery_state_broadcaster::battery_state_broadcaster" for configuration "Release"
set_property(TARGET battery_state_broadcaster::battery_state_broadcaster APPEND PROPERTY IMPORTED_CONFIGURATIONS RELEASE)
set_target_properties(battery_state_broadcaster::battery_state_broadcaster PROPERTIES
  IMPORTED_LOCATION_RELEASE "${_IMPORT_PREFIX}/lib/libbattery_state_broadcaster.so"
  IMPORTED_SONAME_RELEASE "libbattery_state_broadcaster.so"
  )

list(APPEND _cmake_import_check_targets battery_state_broadcaster::battery_state_broadcaster )
list(APPEND _cmake_import_check_files_for_battery_state_broadcaster::battery_state_broadcaster "${_IMPORT_PREFIX}/lib/libbattery_state_broadcaster.so" )

# Commands beyond this point should not need to know the version.
set(CMAKE_IMPORT_FILE_VERSION)
