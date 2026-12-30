// Выводы модуля котла. Взяты те, что не меняют режим загрузки платы и не дёргают
// реле при включении. Датчики давления — только ADC1: второй АЦП занят Wi-Fi.
// Сверяет с сайтом tests/test_module_boards.py.
#pragma once
#include <board.h>

#if defined(BOARD_S2MINI)
constexpr int PIN_SENSORS = 16, PIN_PUMP = 18, PIN_FLOW = 39;
constexpr int PIN_FAN[] = {33, 35, 37, 38, 40}, PIN_EXTRA[] = {9, 11, 12}, PIN_PRESSURE[] = {3, 5, 7};
#elif defined(BOARD_ESP32)
constexpr int PIN_SENSORS = 4, PIN_PUMP = 25, PIN_FLOW = 33;
constexpr int PIN_FAN[] = {18, 19, 21, 22, 23}, PIN_EXTRA[] = {26, 27, 32}, PIN_PRESSURE[] = {34, 35, 36};
#elif defined(BOARD_S3)
constexpr int PIN_SENSORS = 8, PIN_PUMP = 14, PIN_FLOW = 18;
constexpr int PIN_FAN[] = {9, 10, 11, 12, 13}, PIN_EXTRA[] = {15, 16, 17}, PIN_PRESSURE[] = {4, 5, 6};
#elif defined(BOARD_C6)
constexpr int PIN_SENSORS = 3, PIN_PUMP = 23, PIN_FLOW = 7;
constexpr int PIN_FAN[] = {18, 19, 20, 21, 22}, PIN_EXTRA[] = {10, 11, 6}, PIN_PRESSURE[] = {0, 1, 2};
#elif defined(BOARD_C5)  // 2, 3, 7 и 25 при загрузке выбирают только SDIO и JTAG
constexpr int PIN_SENSORS = 5, PIN_PUMP = 25, PIN_FLOW = 6;
constexpr int PIN_FAN[] = {8, 9, 10, 23, 24}, PIN_EXTRA[] = {0, 1, 7}, PIN_PRESSURE[] = {2, 3, 4};
#else
#error "Модулю котла на этой плате не хватает выводов"
#endif
