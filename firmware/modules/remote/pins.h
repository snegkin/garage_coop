// Выводы модуля «Пульт»: ИК-светодиод — через транзистор, приёмник — напрямую.
// Сверяет с сайтом tests/test_module_boards.py.
#pragma once
#include <board.h>

#if defined(BOARD_S2MINI)
constexpr int PIN_IR_LED = 33, PIN_IR_RECEIVER = 35;
#elif defined(BOARD_ESP32)
constexpr int PIN_IR_LED = 25, PIN_IR_RECEIVER = 33;
#elif defined(BOARD_S3)
constexpr int PIN_IR_LED = 8, PIN_IR_RECEIVER = 9;
#elif defined(BOARD_C3)
constexpr int PIN_IR_LED = 6, PIN_IR_RECEIVER = 7;
#elif defined(BOARD_C6)
constexpr int PIN_IR_LED = 6, PIN_IR_RECEIVER = 7;
#elif defined(BOARD_C5)
constexpr int PIN_IR_LED = 23, PIN_IR_RECEIVER = 24;
#endif
