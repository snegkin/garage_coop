// Выводы модуля «Погода». Батарея — только ADC1. PIN_WAKE будит из сна: своя
// кнопка платы, а у C3, C6 и C5 — отдельная, на GND, по желанию.
// Сверяет с сайтом tests/test_module_boards.py.
#pragma once
#include <board.h>

#if defined(BOARD_S2MINI)
constexpr int PIN_SDA = 33, PIN_SCL = 35, PIN_BATTERY = 7, PIN_WAKE = 0;
#elif defined(BOARD_ESP32)
constexpr int PIN_SDA = 21, PIN_SCL = 22, PIN_BATTERY = 34, PIN_WAKE = 0;
#elif defined(BOARD_S3)
constexpr int PIN_SDA = 8, PIN_SCL = 9, PIN_BATTERY = 4, PIN_WAKE = 0;
#elif defined(BOARD_C3)
constexpr int PIN_SDA = 6, PIN_SCL = 7, PIN_BATTERY = 3, PIN_WAKE = 4;
#elif defined(BOARD_C6)
constexpr int PIN_SDA = 6, PIN_SCL = 7, PIN_BATTERY = 2, PIN_WAKE = 3;
#elif defined(BOARD_C5)
constexpr int PIN_SDA = 23, PIN_SCL = 24, PIN_BATTERY = 4, PIN_WAKE = 5;
#endif
