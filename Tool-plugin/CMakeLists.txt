find_package(Qt6 REQUIRED COMPONENTS Network)

qt_add_resources(kritatoolsamselect_SOURCES tool_samselect.qrc)

# kis_tool_select_base.h (the native selection tool base this plugin inherits)
# includes kis_selection_modifier_mapper.h from plugins/tools/selectiontools,
# whose implementation is compiled only into kritaselectiontools.dll and is
# NOT exported from it. Compile a local copy of the mapper instead: its
# Q_GLOBAL_STATIC singleton is per-DLL, so there is no clash with the copy
# inside kritaselectiontools.dll.
set(kritatoolsamselect_EXTERNAL_SOURCES
    ${CMAKE_SOURCE_DIR}/plugins/tools/selectiontools/kis_selection_modifier_mapper.cc
)

kis_add_library(kritatoolsamselect MODULE
    AiServerConfig.cpp
    KisToolSamSelect.cpp
    KisToolRemoveBg.cpp
    SamSelectToolPlugin.cpp
    ${kritatoolsamselect_EXTERNAL_SOURCES}
    ${kritatoolsamselect_SOURCES}
)

target_link_libraries(kritatoolsamselect PRIVATE
    kritaui
    kritaflake
    kritaimage
    kritawidgetutils
    Qt6::Network
)

target_include_directories(kritatoolsamselect PRIVATE
    ${CMAKE_SOURCE_DIR}/plugins/tools/selectiontools
)

install(TARGETS kritatoolsamselect DESTINATION ${KRITA_PLUGIN_INSTALL_DIR})