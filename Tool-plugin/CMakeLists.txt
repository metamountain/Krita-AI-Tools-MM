find_package(Qt6 REQUIRED COMPONENTS Network)

qt_add_resources(kritatoolsamselect_SOURCES tool_samselect.qrc)

kis_add_library(kritatoolsamselect MODULE
    KisToolSamSelect.cpp
    SamSelectToolPlugin.cpp
    ${kritatoolsamselect_SOURCES}
)

target_link_libraries(kritatoolsamselect PRIVATE
    kritaui
    kritaflake
    kritaimage
    kritawidgetutils
    Qt6::Network
)

# kis_input_manager.h lives in libs/ui/input, which kritaui does not export
# as a public include directory.
target_include_directories(kritatoolsamselect PRIVATE ${CMAKE_SOURCE_DIR}/libs/ui/input)

install(TARGETS kritatoolsamselect DESTINATION ${KRITA_PLUGIN_INSTALL_DIR})