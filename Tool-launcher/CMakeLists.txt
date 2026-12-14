qt_add_resources(kritatoolsamselect_SOURCES tool_samselect.qrc)

kis_add_library(kritatoolsamselect MODULE
    SamSelectToolPlugin.cpp
    ${kritatoolsamselect_SOURCES}
)

target_link_libraries(kritatoolsamselect PRIVATE kritaui kritawidgetutils)

install(TARGETS kritatoolsamselect DESTINATION ${KRITA_PLUGIN_INSTALL_DIR})