// Шина датчиков DS18B20. Библиотека OneWire не поддерживает C5 и C6 — там
// времена держит RMT: прерывания Wi-Fi им не мешают, и запрещать их не нужно.
#pragma once
#include <board.h>

#if defined(BOARD_C5) || defined(BOARD_C6)
#include <driver/rmt_rx.h>
#include <driver/rmt_tx.h>
#include <one_wire.h>

// Приём и передача — на одном выводе с открытым стоком; времена (мкс) и порядок
// включения каналов — как в компоненте onewire_bus от Espressif.
class Line {
 public:
  explicit Line(int pin) : pin_(static_cast<gpio_num_t>(pin)) {}

  bool reset() {
    if (!begin() || !digitalRead(pin_)) return false;  // замыкание или нет резистора к 3V3
    symbols_[0] = symbol(500, 480);
    if (exchange(1, 1000) < 2) return false;  // свой импульс и ответ датчиков
    const rmt_symbol_word_t &own = received_[0], &answer = received_[1];
    return own.level1 ? own.duration1 > 15 && answer.duration0 > 60 : own.duration0 > 15 && answer.duration1 > 60;
  }

  void write(uint8_t value, int count) {
    if (!begin()) return;
    for (int i = 0; i < count; i++) symbols_[i] = value >> i & 1 ? symbol(2, 65) : symbol(62, 5);
    send(count);
  }

  // Не ответил — единицы, как на пустой шине.
  uint8_t read(int count) {
    const uint8_t ones = (1 << count) - 1;
    if (!begin()) return ones;
    for (int i = 0; i < count; i++) symbols_[i] = symbol(2, 65);
    if (exchange(count, 200) < count) return ones;
    uint8_t out = 0;
    for (int i = 0; i < count; i++) out |= (received_[i].duration0 <= 15) << i;  // дольше держит датчик — это ноль
    return out;
  }

 private:
  static constexpr uint32_t TICKS_PER_S = 1000000;
  static constexpr int BLOCK = 48;

  static rmt_symbol_word_t symbol(uint16_t low, uint16_t high) {
    rmt_symbol_word_t s = {};
    s.duration0 = low;
    s.level1 = 1;
    s.duration1 = high;
    return s;
  }

  static bool IRAM_ATTR onReceived(rmt_channel_handle_t, const rmt_rx_done_event_data_t* event, void* self) {
    BaseType_t woken = pdFALSE;
    const uint32_t count = event->num_symbols;
    xQueueOverwriteFromISR(static_cast<Line*>(self)->done_, &count, &woken);
    return woken;
  }

  bool begin() {
    if (state_ != State::unknown) return state_ == State::ready;
    state_ = State::failed;
    done_ = xQueueCreate(1, sizeof(uint32_t));
    rmt_rx_channel_config_t rx = {};
    rx.gpio_num = pin_;
    rx.clk_src = RMT_CLK_SRC_DEFAULT;
    rx.resolution_hz = TICKS_PER_S;
    rx.mem_block_symbols = BLOCK;
    rmt_tx_channel_config_t tx = {};
    tx.gpio_num = pin_;
    tx.clk_src = RMT_CLK_SRC_DEFAULT;
    tx.resolution_hz = TICKS_PER_S;
    tx.mem_block_symbols = BLOCK;
    tx.trans_queue_depth = 1;
    tx.flags.io_loop_back = true;
    tx.flags.io_od_mode = true;
    tx.flags.init_level = 1;
    const rmt_copy_encoder_config_t copy = {};
    rmt_rx_event_callbacks_t callbacks = {};
    callbacks.on_recv_done = onReceived;
    if (!done_ || rmt_new_copy_encoder(&copy, &encoder_) != ESP_OK || rmt_new_rx_channel(&rx, &rx_) != ESP_OK ||
        rmt_new_tx_channel(&tx, &tx_) != ESP_OK || rmt_rx_register_event_callbacks(rx_, &callbacks, this) != ESP_OK ||
        rmt_enable(rx_) != ESP_OK || rmt_enable(tx_) != ESP_OK) {
      Serial.println("1-Wire: RMT не запустился");
      return false;
    }
    state_ = State::ready;
    symbols_[0] = symbol(1, 0);  // отпустить шину
    symbols_[0].level0 = 1;
    send(1);
    delayMicroseconds(10);
    return true;
  }

  bool send(int count) {
    rmt_transmit_config_t config = {};
    config.flags.eot_level = 1;
    return rmt_transmit(tx_, encoder_, symbols_, count * sizeof symbols_[0], &config) == ESP_OK &&
           rmt_tx_wait_all_done(tx_, 50) == ESP_OK;
  }

  // Передать и записать, что было на шине, пока она не затихнет на idle_us. Сколько импульсов принято.
  int exchange(int count, uint32_t idle_us) {
    xQueueReset(done_);
    rmt_receive_config_t config = {};
    config.signal_range_min_ns = 1000;
    config.signal_range_max_ns = idle_us * 1000;
    uint32_t got = 0;
    if (rmt_receive(rx_, received_, sizeof received_, &config) == ESP_OK && send(count) &&
        xQueueReceive(done_, &got, pdMS_TO_TICKS(50)) == pdTRUE)
      return got;
    rmt_disable(rx_);  // приём так и не закончился — начать заново
    rmt_enable(rx_);
    return 0;
  }

  enum class State { unknown, ready, failed } state_ = State::unknown;
  gpio_num_t pin_;
  QueueHandle_t done_ = nullptr;
  rmt_channel_handle_t rx_ = nullptr, tx_ = nullptr;
  rmt_encoder_handle_t encoder_ = nullptr;
  rmt_symbol_word_t symbols_[8], received_[16];
};
using OneWire = OneWireBus<Line>;
#else
#include <OneWire.h>
#endif
