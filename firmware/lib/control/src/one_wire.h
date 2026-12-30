// Шина 1-Wire без привязки к железу: сброс и передачу до 8 битов, младшим
// вперёд, даёт Line (reset(), write(биты, сколько), read(сколько)), остальное — здесь. Имена — как у библиотеки
// OneWire: она не знает чипов C5 и C6, см. modules/boiler/bus.h.
#pragma once
#include <stdint.h>
#include <string.h>

template <class Line>
class OneWireBus {
 public:
  explicit OneWireBus(int pin) : line_(pin) {}

  bool reset() { return line_.reset(); }

  void write(uint8_t value) { line_.write(value, 8); }

  void read_bytes(uint8_t* out, int count) {
    for (int k = 0; k < count; k++) out[k] = line_.read(8);
  }

  void skip() { write(0xCC); }

  void select(const uint8_t* addr) {
    write(0x55);
    for (int i = 0; i < 8; i++) write(addr[i]);
  }

  void reset_search() {
    last_fork_ = 0;
    done_ = false;
    memset(found_, 0, sizeof found_);
  }

  // Следующий адрес на шине. Все устройства называют очередной бит адреса и
  // его отрицание; где биты расходятся — развилка: сначала идём по нулю, в
  // следующий раз с последней такой развилки — по единице.
  bool search(uint8_t* addr) {
    if (done_ || !line_.reset()) {
      reset_search();
      return false;
    }
    write(0xF0);
    int fork = 0;
    for (int n = 1; n <= 64; n++) {
      uint8_t& byte = found_[(n - 1) / 8];
      const uint8_t mask = 1 << (n - 1) % 8;
      const uint8_t answer = line_.read(2);  // бит и его отрицание
      const bool one = answer & 1, inverse = answer & 2;
      if (one && inverse) {  // никто не ответил
        reset_search();
        return false;
      }
      bool way = one;
      if (one == inverse) {
        way = n < last_fork_ ? byte & mask : n == last_fork_;
        if (!way) fork = n;
      }
      byte = way ? byte | mask : byte & ~mask;
      line_.write(way, 1);
    }
    last_fork_ = fork;
    done_ = fork == 0;
    memcpy(addr, found_, sizeof found_);
    return true;
  }

  static uint8_t crc8(const uint8_t* data, int count) {
    uint8_t crc = 0;
    while (count--) {
      crc ^= *data++;
      for (int i = 0; i < 8; i++) crc = crc & 1 ? crc >> 1 ^ 0x8C : crc >> 1;
    }
    return crc;
  }

 private:
  Line line_;
  uint8_t found_[8] = {};
  int last_fork_ = 0;
  bool done_ = false;
};
