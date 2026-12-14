cmake_minimum_required(VERSION 3.20)
project(cmb_single_module_proto LANGUAGES CXX)

find_package(Threads REQUIRED)
find_package(Python3 COMPONENTS Interpreter REQUIRED)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

add_library(common_lib
    common/frame.cpp
    common/crc32.cpp
    common/capture_writer.cpp
    common/capture_reader.cpp
    common/logger.cpp
    common/metrics.cpp
    common/latency_stats.cpp
)

target_include_directories(common_lib PUBLIC
    ${CMAKE_CURRENT_SOURCE_DIR}
)

add_executable(sender
    sender/main.cpp
    sender/data_simulator.cpp
    sender/frame_encoder.cpp
    sender/tcp_sender.cpp
)
target_link_libraries(sender PRIVATE common_lib Threads::Threads)

add_executable(receiver
    receiver/main.cpp
    receiver/capture_queue.cpp
    receiver/frame_parser.cpp
    receiver/loss_detector.cpp
    receiver/tcp_receiver.cpp
)
target_link_libraries(receiver PRIVATE common_lib Threads::Threads)

if(WIN32)
    target_link_libraries(sender PRIVATE ws2_32)
    target_link_libraries(receiver PRIVATE ws2_32)
endif()

add_executable(frame_tests
    tests/frame_tests.cpp
)
target_link_libraries(frame_tests PRIVATE common_lib)

add_executable(stats_tests
    tests/stats_tests.cpp
    receiver/loss_detector.cpp
)
target_link_libraries(stats_tests PRIVATE common_lib)

add_executable(parser_tests
    tests/parser_tests.cpp
    receiver/frame_parser.cpp
)
target_link_libraries(parser_tests PRIVATE common_lib)

add_executable(frame_compare
    tools/frame_check/frame_compare.cpp
)
target_link_libraries(frame_compare PRIVATE common_lib)

add_executable(frame_gen
    tools/frame_check/frame_gen.cpp
    sender/data_simulator.cpp
)
target_link_libraries(frame_gen PRIVATE common_lib)

add_executable(storage_tests
    tests/storage_tests.cpp
    sender/data_simulator.cpp
)
target_link_libraries(storage_tests PRIVATE common_lib)

add_executable(local_smoke_tests
    tests/local_smoke_tests.cpp
    sender/data_simulator.cpp
    sender/frame_encoder.cpp
    sender/tcp_sender.cpp
    receiver/frame_parser.cpp
    receiver/tcp_receiver.cpp
)
target_link_libraries(local_smoke_tests PRIVATE common_lib Threads::Threads)

if(WIN32)
    target_link_libraries(local_smoke_tests PRIVATE ws2_32)
endif()

add_executable(local_process_smoke
    tests/local_process_smoke.cpp
)
target_link_libraries(local_process_smoke PRIVATE common_lib Threads::Threads)

if(WIN32)
    target_link_libraries(local_process_smoke PRIVATE ws2_32)
endif()

enable_testing()

function(enable_test_assertions target)
    if(MSVC)
        target_compile_options(${target} PRIVATE /UNDEBUG)
    else()
        target_compile_options(${target} PRIVATE -UNDEBUG)
    endif()
endfunction()

enable_test_assertions(frame_tests)
enable_test_assertions(stats_tests)
enable_test_assertions(parser_tests)
enable_test_assertions(storage_tests)
enable_test_assertions(local_smoke_tests)
enable_test_assertions(local_process_smoke)

add_test(NAME frame_tests COMMAND frame_tests)
add_test(NAME stats_tests COMMAND stats_tests)
add_test(NAME parser_tests COMMAND parser_tests)
add_test(NAME storage_tests COMMAND storage_tests)
add_test(NAME local_smoke_tests COMMAND local_smoke_tests)
add_test(NAME local_process_smoke COMMAND local_process_smoke)
add_test(NAME multi_host_tests COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tools/test_run_multi_host.py)
add_test(NAME modules_19_rehearsal COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tools/test_19_modules.py ${CMAKE_CURRENT_BINARY_DIR})
add_test(NAME multi_local_smoke_19 COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tools/run_multi_local_smoke.py --build-dir ${CMAKE_CURRENT_BINARY_DIR} --frames 100 --output ${CMAKE_CURRENT_BINARY_DIR}/multi-local-smoke)
add_test(NAME frame_check_tests COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tools/frame_check/test_frame_check.py ${CMAKE_CURRENT_BINARY_DIR})
add_test(NAME frame_compare_fault_injection COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tools/frame_check/fault_injection_test.py ${CMAKE_CURRENT_BINARY_DIR})
