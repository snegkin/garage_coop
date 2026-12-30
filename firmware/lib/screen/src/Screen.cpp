#include "Screen.h"

#include <board.h>

namespace {
struct Guard {
  explicit Guard(SemaphoreHandle_t m) : m_(m) { xSemaphoreTake(m_, portMAX_DELAY); }
  ~Guard() { xSemaphoreGive(m_); }
  SemaphoreHandle_t m_;
};

// CS экрана — на GND, RES — на сброс платы: хватает трёх выводов.
U8G2* create(const String& type, const u8g2_cb_t* rotation) {
  constexpr uint8_t NC = U8X8_PIN_NONE;
  if (type == "sh1106_i2c") return new U8G2_SH1106_128X64_NONAME_F_SW_I2C(rotation, board::SCREEN_SCL, board::SCREEN_SDA, NC);
  if (type == "ssd1306_i2c") return new U8G2_SSD1306_128X64_NONAME_F_SW_I2C(rotation, board::SCREEN_SCL, board::SCREEN_SDA, NC);
  if (type == "sh1106_spi")
    return new U8G2_SH1106_128X64_NONAME_F_4W_SW_SPI(rotation, board::SCREEN_SCL, board::SCREEN_SDA, NC, board::SCREEN_DC, NC);
  if (type == "ssd1306_spi")
    return new U8G2_SSD1306_128X64_NONAME_F_4W_SW_SPI(rotation, board::SCREEN_SCL, board::SCREEN_SDA, NC, board::SCREEN_DC, NC);
  return nullptr;
}
}  // namespace

void Screen::remove() {
  if (!display_) return;
  display_->clearDisplay();
  display_->setPowerSave(1);
  delete display_;
  display_ = nullptr;
  for (int pin : {board::SCREEN_SDA, board::SCREEN_SCL, board::SCREEN_DC}) pinMode(pin, INPUT);
}

void Screen::configure(const char* type, int off_min, bool flip) {
  off_ms_ = static_cast<uint32_t>(constrain(off_min, 0, 1440)) * 60000;
  wake();
  if (type_ == type && flip_ == flip) return;
  type_ = type;
  flip_ = flip;
  if (!lock_) {
    lock_ = xSemaphoreCreateMutex();
    page_lock_ = xSemaphoreCreateMutex();
  }
  {
    Guard guard(lock_);
    remove();
    display_ = create(type_, flip ? U8G2_R2 : U8G2_R0);
    if (!display_) return;
    display_->begin();
    display_->setContrast(120);
    dark_ = false;
    changed_ = true;
  }
  static bool started = false;
  if (!started) started = xTaskCreate(taskEntry, "screen", 4096, this, 1, nullptr) == pdPASS;
}

void Screen::show(const screen::Page& page) {
  if (!display_) return;
  Guard guard(page_lock_);
  if (page == page_) return;
  if (page.alarms > page_.alarms) wake();
  page_ = page;
  changed_ = true;
}

void Screen::off() {
  if (!display_) return;
  Guard guard(lock_);
  display_->setPowerSave(1);
  dark_ = true;
}

void Screen::task() {
  uint32_t shown_turn = 0, shown_shift = 0;
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(200));
    Guard guard(lock_);
    if (!display_) continue;
    const uint32_t now = millis();
    const bool dark = off_ms_ && now - woken_ > off_ms_;
    if (dark != dark_) {
      display_->setPowerSave(dark);
      dark_ = dark;
      changed_ = true;
    }
    if (dark) continue;
    const uint32_t turn = now / 3000, shift = now / 60000 % 4;
    screen::Page page;
    {
      Guard page_guard(page_lock_);
      if (!changed_ && shift == shown_shift && (turn == shown_turn || page_.big.empty() || page_.lines.size() < 2)) continue;
      page = page_;
      changed_ = false;
    }
    shown_turn = turn;
    shown_shift = shift;
    screen::draw(display_->getU8g2(), page, turn, shift);
    display_->sendBuffer();
  }
}
