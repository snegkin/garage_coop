// Экран OLED 128×64, если хозяин его подключил: SH1106 (обычно 1,3″) или
// SSD1306 (0,96″), I2C или SPI. Выводы — board::SCREEN_*, без настройки с сайта
// не занимаются. Рисует в своей задаче: loop() не ждёт, пока картинка уйдёт.
#pragma once
#include <Arduino.h>
#include <U8g2lib.h>

#include "screen_layout.h"

class Screen {
 public:
  // type — none, sh1106_i2c, ssd1306_i2c, sh1106_spi, ssd1306_spi; off_min — погасить через столько минут, 0 — никогда
  void configure(const char* type, int off_min, bool flip);
  void show(const screen::Page& page);
  void wake() { woken_ = millis(); }  // нажата кнопка или пришла тревога
  void off();                         // перед сном модуля

 private:
  static void taskEntry(void* self) { static_cast<Screen*>(self)->task(); }
  void task();
  void remove();

  U8G2* display_ = nullptr;
  SemaphoreHandle_t lock_ = nullptr, page_lock_ = nullptr;
  String type_ = "none";
  screen::Page page_;
  bool flip_ = false, changed_ = false, dark_ = false;
  volatile uint32_t off_ms_ = 0, woken_ = 0;
};
