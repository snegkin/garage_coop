// Какую из запомненных сетей Wi-Fi пробовать. Чистый C++, без Arduino:
// проверяется на компьютере (firmware/tests/test_net_picker.cpp).
//
// Нет связи — сети пробуются по кругу, начиная с той, что работала. Новую
// сеть, присланную с сайта, модуль пробует сразу (tryNow) и возвращается на
// прежнюю, если через новую сайт не ответил.
#pragma once
#include <cstdint>

class NetPicker {
 public:
  static constexpr uint32_t RETRY_MS = 30 * 1000;       // на одну попытку подключиться
  static constexpr uint32_t TRIAL_MS = 90 * 1000;       // новой сети — дойти до сайта
  static constexpr uint32_t SITE_MS = 12 * 60 * 1000;   // сеть есть, сайта нет; больше самой долгой паузы обмена

  int current() const { return current_; }
  bool trial() const { return trial_; }

  // true — отключиться и подключаться к current()
  bool step(uint32_t now, int count, bool connected) {
    if (!started_) return begin(now);
    if (trial_ && now - trial_since_ >= TRIAL_MS) {
      trial_ = false;
      failed_ = current_;
      current_ = back_;
      return begin(now);
    }
    if (connected) {
      if (!connected_) {
        connected_ = true;
        mark_ = now;
      }
      if (trial_ || count < 2 || now - mark_ < SITE_MS) return false;
    } else {
      if (connected_) return begin(now);  // связь пропала — сначала ту же сеть
      if (now - mark_ < RETRY_MS) return false;
      if (trial_) return begin(now);
    }
    current_ = count > 0 ? (current_ + 1) % count : 0;
    return begin(now);
  }

  void tryNow(int index, uint32_t now) {
    back_ = current_;
    current_ = index;
    trial_ = true;
    trial_since_ = now;
    begin(now);
  }

  // Сайт ответил через current(); её запись переставлена на первое место.
  void reached(uint32_t now) {
    mark_ = now;
    current_ = 0;
    trial_ = false;
  }

  // Номер новой сети, которая не подошла, или -1; один раз.
  int takeFailed() {
    const int index = failed_;
    failed_ = -1;
    return index;
  }

 private:
  bool begin(uint32_t now) {
    started_ = true;
    connected_ = false;
    mark_ = now;
    return true;
  }

  int current_ = 0, back_ = 0, failed_ = -1;
  bool started_ = false, connected_ = false, trial_ = false;
  uint32_t mark_ = 0, trial_since_ = 0;
};
