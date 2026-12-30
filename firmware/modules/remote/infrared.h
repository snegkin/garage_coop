// Передача и приём ИК-посылок. Передаёт RMT — сам держит длительности и
// несущую; принимает прерывание: посылка кондиционера в память RMT не входит.
#pragma once
#include <Arduino.h>
#include <ir_code.h>
#include <soc/soc_caps.h>

#if ESP_ARDUINO_VERSION_MAJOR >= 3
#include <driver/rmt_tx.h>

class IrSender {
 public:
  explicit IrSender(int pin) : pin_(pin) {}

  bool send(const ir_code::Pulses& pulses, uint32_t carrier_hz) {
    if (pulses.empty() || !begin()) return false;
    rmt_carrier_config_t carrier = {};
    carrier.frequency_hz = carrier_hz;
    carrier.duty_cycle = 0.33f;
    if (rmt_apply_carrier(channel_, &carrier) != ESP_OK) return false;
    const std::vector<uint32_t> symbols = ir_code::symbols(pulses);  // раскладка — как у rmt_symbol_word_t
    static_assert(sizeof(rmt_symbol_word_t) == sizeof(uint32_t), "RMT");
    const rmt_transmit_config_t config = {};
    return rmt_transmit(channel_, encoder_, symbols.data(), symbols.size() * sizeof(uint32_t), &config) == ESP_OK &&
           rmt_tx_wait_all_done(channel_, 5000) == ESP_OK;
  }

 private:
  bool begin() {
    if (ready_) return true;
    if (!channel_) {
      rmt_tx_channel_config_t config = {};
      config.gpio_num = static_cast<gpio_num_t>(pin_);
      config.clk_src = RMT_CLK_SRC_DEFAULT;
      config.resolution_hz = 1000000;
      config.mem_block_symbols = SOC_RMT_MEM_WORDS_PER_CHANNEL;
      config.trans_queue_depth = 1;
      if (rmt_new_tx_channel(&config, &channel_) != ESP_OK) return false;
    }
    const rmt_copy_encoder_config_t copy = {};
    if (!encoder_ && rmt_new_copy_encoder(&copy, &encoder_) != ESP_OK) return false;
    return ready_ = rmt_enable(channel_) == ESP_OK;
  }

  int pin_;
  bool ready_ = false;
  rmt_channel_handle_t channel_ = nullptr;
  rmt_encoder_handle_t encoder_ = nullptr;
};

#else  // Arduino 2 — у RMT прежний драйвер
#include <driver/rmt.h>

class IrSender {
 public:
  explicit IrSender(int pin) : pin_(pin) {}

  bool send(const ir_code::Pulses& pulses, uint32_t carrier_hz) {
    if (pulses.empty()) return false;
    rmt_config_t config = RMT_DEFAULT_CONFIG_TX(static_cast<gpio_num_t>(pin_), RMT_CHANNEL_0);
    config.clk_div = 80;  // 1 мкс
    config.tx_config.carrier_en = true;
    config.tx_config.carrier_freq_hz = carrier_hz;
    config.tx_config.idle_output_en = true;
    if (rmt_config(&config) != ESP_OK) return false;
    if (!ready_ && rmt_driver_install(RMT_CHANNEL_0, 0, 0) != ESP_OK) return false;
    ready_ = true;
    const std::vector<uint32_t> symbols = ir_code::symbols(pulses);  // раскладка — как у rmt_item32_t
    static_assert(sizeof(rmt_item32_t) == sizeof(uint32_t), "RMT");
    return rmt_write_items(RMT_CHANNEL_0, reinterpret_cast<const rmt_item32_t*>(symbols.data()), symbols.size(), false) == ESP_OK &&
           rmt_wait_tx_done(RMT_CHANNEL_0, pdMS_TO_TICKS(5000)) == ESP_OK;
  }

 private:
  int pin_;
  bool ready_ = false;
};
#endif

class IrReceiver {
 public:
  explicit IrReceiver(int pin) : pin_(pin) {}

  void start() {
    stop();
    count_ = 0;
    attachInterruptArg(pin_, onEdge, this, CHANGE);
    listening_ = true;
  }

  void stop() {
    if (listening_) detachInterrupt(pin_);
    listening_ = false;
  }

  // Посылка кончилась (тишина дольше любой паузы внутри неё) или память полна.
  bool take(ir_code::Pulses& out) {
    const size_t count = count_;
    if (!listening_ || !count || (count < SIZE && micros() - last_ < SILENCE_US)) return false;
    stop();
    out.assign(pulses_, pulses_ + count - 1);
    return true;
  }

 private:
  static constexpr size_t SIZE = ir_code::MAX_PULSES + 1;
  static constexpr uint32_t SILENCE_US = 50000;

  static void onEdge(void* self);

  int pin_;
  bool listening_ = false;
  volatile uint32_t count_ = 0, last_ = 0;  // фронтов принято и время последнего
  uint16_t pulses_[SIZE];
};

// Не внутри класса: у встроенных функций IRAM_ATTR на S2, S3 и ESP32 не собирается.
void IRAM_ATTR IrReceiver::onEdge(void* self) {
  IrReceiver& r = *static_cast<IrReceiver*>(self);
  const uint32_t now = micros(), count = r.count_, length = now - r.last_;
  if (count >= SIZE) return;
  if (count) r.pulses_[count - 1] = static_cast<uint16_t>(length < 60000 ? length : 60000);
  r.last_ = now;
  r.count_ = count + 1;
}
