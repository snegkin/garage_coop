// Чем отличаются платы: код, светодиод, кнопка, выводы экрана, сон. Плату выбирает сборка
// (platformio.ini), выводы модулей — modules/<вид>/pins.h. Те же коды и выводы
// у сайта — app/module_boards.py.
#pragma once
#include <Arduino.h>
#include <driver/rtc_io.h>
#include <esp_sleep.h>
#include <esp_task_wdt.h>

#if defined(BOARD_S2MINI)  // WeMos (LOLIN) S2 Mini
#define BOARD_CODE "s2mini"
#elif defined(BOARD_ESP32)  // ESP32 DevKit, модуль WROOM-32
#define BOARD_CODE "esp32"
#elif defined(BOARD_S3)  // ESP32-S3-DevKitC-1
#define BOARD_CODE "s3"
#elif defined(BOARD_C3)  // ESP32-C3 SuperMini
#define BOARD_CODE "c3"
#elif defined(BOARD_C6)  // ESP32-C6-DevKitC-1
#define BOARD_CODE "c6"
#elif defined(BOARD_C5)  // ESP32-C5-DevKitC-1
#define BOARD_CODE "c5"
#else
#error "Плата не выбрана: собирать через platformio.ini"
#endif

namespace board {

#if defined(BOARD_S2MINI)
constexpr int LED = 15, BUTTON = 0;
constexpr int SCREEN_SDA = 8, SCREEN_SCL = 10, SCREEN_DC = 13;
constexpr bool LED_RGB = false, LED_ON = HIGH;
#elif defined(BOARD_ESP32)
constexpr int LED = 2, BUTTON = 0;
constexpr int SCREEN_SDA = 13, SCREEN_SCL = 14, SCREEN_DC = 16;
constexpr bool LED_RGB = false, LED_ON = HIGH;
#elif defined(BOARD_S3)
constexpr int LED = 48, BUTTON = 0;  // на платах версии 1.1 светодиод на 38
constexpr int SCREEN_SDA = 1, SCREEN_SCL = 2, SCREEN_DC = 21;
constexpr bool LED_RGB = true, LED_ON = HIGH;
#elif defined(BOARD_C3)
constexpr int LED = 8, BUTTON = 9;
constexpr int SCREEN_SDA = 0, SCREEN_SCL = 1, SCREEN_DC = 10;
constexpr bool LED_RGB = false, LED_ON = LOW;
#elif defined(BOARD_C6)
constexpr int LED = 8, BUTTON = 9;
constexpr int SCREEN_SDA = 18, SCREEN_SCL = 19, SCREEN_DC = 20;
constexpr bool LED_RGB = true, LED_ON = HIGH;
#elif defined(BOARD_C5)
constexpr int LED = 27, BUTTON = 28;
constexpr int SCREEN_SDA = 8, SCREEN_SCL = 9, SCREEN_DC = 10;
constexpr bool LED_RGB = true, LED_ON = HIGH;
#endif

inline void led(bool on) {
  static int8_t shown = -1;
  if (shown == static_cast<int8_t>(on)) return;  // цветной светодиод на каждый вызов получал бы посылку
  shown = on;
  if (!LED_RGB) {
    pinMode(LED, OUTPUT);
    digitalWrite(LED, on ? LED_ON : !LED_ON);
    return;
  }
  const uint8_t level = on ? 12 : 0;
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  rgbLedWrite(LED, 0, level, 0);
#else
  neopixelWrite(LED, 0, level, 0);
#endif
}

// Зависла задача, вызвавшая watchdog(), — перезагрузка.
inline void watchdog(uint32_t seconds) {
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  const esp_task_wdt_config_t config = {.timeout_ms = seconds * 1000, .idle_core_mask = 0, .trigger_panic = true};
  if (esp_task_wdt_reconfigure(&config) != ESP_OK) esp_task_wdt_init(&config);
#else
  esp_task_wdt_init(seconds, true);
#endif
  esp_task_wdt_add(nullptr);
}

// Вывод, замыкание которого на GND будит из глубокого сна. У S2, ESP32 и S3
// это сама кнопка платы; у C3, C6 и C5 она будить не может — нужна отдельная.
inline void releaseWakePin(int pin) {  // после сна вывод занят пробуждением
#if defined(BOARD_C3)
  gpio_hold_dis(static_cast<gpio_num_t>(pin));
#else
  rtc_gpio_deinit(static_cast<gpio_num_t>(pin));
#endif
}

[[noreturn]] inline void deepSleep(int wake_pin, uint32_t seconds) {
  const gpio_num_t pin = static_cast<gpio_num_t>(wake_pin);
#if defined(BOARD_C3)
  esp_deep_sleep_enable_gpio_wakeup(1ull << pin, ESP_GPIO_WAKEUP_GPIO_LOW);  // подтяжку включает сама
#else
  rtc_gpio_init(pin);
  rtc_gpio_set_direction(pin, RTC_GPIO_MODE_INPUT_ONLY);
  rtc_gpio_pulldown_dis(pin);
  rtc_gpio_pullup_en(pin);
  esp_sleep_pd_config(ESP_PD_DOMAIN_RTC_PERIPH, ESP_PD_OPTION_ON);
#if defined(BOARD_C6) || defined(BOARD_C5)
  esp_sleep_enable_ext1_wakeup(1ull << pin, ESP_EXT1_WAKEUP_ANY_LOW);
#else
  esp_sleep_enable_ext0_wakeup(pin, 0);
#endif
#endif
  esp_sleep_enable_timer_wakeup(seconds * 1000000ull);
  esp_deep_sleep_start();
  __builtin_unreachable();
}

}  // namespace board
