#----------------------------------------------------------------
# Generated CMake target import file for configuration "Release".
#----------------------------------------------------------------

# Commands may need to know the format version.
set(CMAKE_IMPORT_FILE_VERSION 1)

# Import target "motion_primitives_controllers::motion_primitives_controllers" for configuration "Release"
set_property(TARGET motion_primitives_controllers::motion_primitives_controllers APPEND PROPERTY IMPORTED_CONFIGURATIONS RELEASE)
set_target_properties(motion_primitives_controllers::motion_primitives_controllers PROPERTIES
  IMPORTED_LOCATION_RELEASE "${_IMPORT_PREFIX}/lib/libmotion_primitives_controllers.so"
  IMPORTED_SONAME_RELEASE "libmotion_primitives_controllers.so"
  )

list(APPEND _cmake_import_check_targets motion_primitives_controllers::motion_primitives_controllers )
list(APPEND _cmake_import_check_files_for_motion_primitives_controllers::motion_primitives_controllers "${_IMPORT_PREFIX}/lib/libmotion_primitives_controllers.so" )

# Commands beyond this point should not need to know the version.
set(CMAKE_IMPORT_FILE_VERSION)
