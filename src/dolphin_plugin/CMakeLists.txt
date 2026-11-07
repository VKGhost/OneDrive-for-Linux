cmake_minimum_required(VERSION 3.22)
project(onedrive_dolphin_plugins VERSION 26.189.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_AUTOMOC ON)

find_package(Qt6 REQUIRED COMPONENTS Core Gui Widgets DBus)
find_package(KF6CoreAddons REQUIRED)
find_package(KF6KIO REQUIRED)

# 1. Dolphin Overlay Icon Plugin (KOverlayIconPlugin)
add_library(onedriveoverlayplugin MODULE onedriveoverlayplugin.cpp)
target_link_libraries(onedriveoverlayplugin
    PRIVATE
        Qt6::Core
        Qt6::DBus
        KF6::CoreAddons
        KF6::KIOCore
)
set_target_properties(onedriveoverlayplugin PROPERTIES
    LIBRARY_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/kf6/overlayicon"
    PREFIX ""
)

# 2. Dolphin Context-Menu Action Plugin (KAbstractFileItemActionPlugin)
add_library(onedriveitemactionplugin MODULE onedriveitemactionplugin.cpp)
target_link_libraries(onedriveitemactionplugin
    PRIVATE
        Qt6::Core
        Qt6::Gui
        Qt6::Widgets
        Qt6::DBus
        KF6::CoreAddons
        KF6::KIOCore
        KF6::KIOWidgets
)
set_target_properties(onedriveitemactionplugin PROPERTIES
    LIBRARY_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/kf6/kfileitemaction"
    PREFIX ""
)

install(TARGETS onedriveoverlayplugin DESTINATION lib/qt6/plugins/kf6/overlayicon)
install(TARGETS onedriveitemactionplugin DESTINATION lib/qt6/plugins/kf6/kfileitemaction)
