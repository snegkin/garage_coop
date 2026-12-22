// Кирпичики управления, общие для всех модулей. Чистый C++ без Arduino —
// проверяются на компьютере (firmware/tests, запускает pytest).
#pragma once
#include <stdint.h>

namespace control {

inline float clampf(float v, float lo, float hi) { return v < lo ? lo : (v > hi ? hi : v); }

// Включение при value >= on, отключение при value < on - band.
class Hysteresis {
 public:
  bool update(float value, float on, float band) {
    if (value >= on) state_ = true;
    else if (value < on - band) state_ = false;
    return state_;
  }
  bool state() const { return state_; }
  void reset() { state_ = false; }

 private:
  bool state_ = false;
};

// Номер ступени 0..count по возрастающим порогам on[]. Вверх — сразу по
// порогу. Вниз — когда значение держится ниже порога ступени на band не
// меньше down_delay секунд подряд.
class Stages {
 public:
  int update(float value, const float* on, int count, float band, float down_delay, float dt) {
    if (stage_ > count) stage_ = count;
    while (stage_ < count && value >= on[stage_]) stage_++;
    int lower = stage_;
    while (lower > 0 && value < on[lower - 1] - band) lower--;
    if (lower == stage_) {
      below_s_ = 0;
    } else if ((below_s_ += dt) >= down_delay) {
      stage_ = lower;
      below_s_ = 0;
    }
    return stage_;
  }
  int stage() const { return stage_; }
  void raise(int stage) { if (stage > stage_) stage_ = stage; }

 private:
  int stage_ = 0;
  float below_s_ = 0;
};

// ПИД для ступенчатой нагрузки: выход — расчётная температура, по которой
// выбирается ступень. П — сама температура, Д — куда она придёт через lead_s
// секунд при нынешней скорости роста, И — добавка, пока она держится выше
// рабочей. При остывании Д не работает: раньше времени скорость не сбрасываем.
class StagePid {
 public:
  static constexpr float RATE_TAU_S = 30;   // сглаживание: шаг DS18B20 — 0,06 °C
  static constexpr float MAX_LEAD = 40;     // °C
  static constexpr float MAX_INTEGRAL = 20; // °C

  // ki — °C добавки в минуту на каждый °C выше target
  float update(float t, float target, float lead_s, float ki, float dt) {
    if (!primed_) {
      slow_ = t;
      primed_ = true;
    }
    slow_ += (t - slow_) * clampf(dt / RATE_TAU_S, 0, 1);
    rate_ = (t - slow_) / RATE_TAU_S;
    integral_ = clampf(integral_ + ki * (t - target) * dt / 60, 0, MAX_INTEGRAL);
    return t + clampf(rate_ * lead_s, 0, MAX_LEAD) + integral_;
  }
  float rate_per_min() const { return rate_ * 60; }
  void reset() {
    primed_ = false;
    rate_ = integral_ = 0;
  }

 private:
  float slow_ = 0, rate_ = 0, integral_ = 0;
  bool primed_ = false;
};

// Отсев недостоверных показаний DS18B20: обрыв (-127), мусор и «85,0» —
// значение после сброса питания датчика. Настоящие 85,0 °C принимаются, если
// прошлое показание было рядом. Датчик неисправен после FAULT_AFTER_S без
// достоверных показаний.
class SensorFilter {
 public:
  static constexpr float FAULT_AFTER_S = 10;
  void update(float raw, float dt) {
    bool ok = raw > -55 && raw <= 125;  // 125 — предел датчика, а не ошибка; NaN даёт false
    if (ok && raw == 85.0f && !(seen_ && value_ > 75 && value_ < 95)) ok = false;
    if (ok) {
      value_ = raw;
      seen_ = true;
      silent_s_ = 0;
    } else if (silent_s_ < 1e6f) {
      silent_s_ += dt;
    }
  }
  bool valid() const { return seen_ && silent_s_ < FAULT_AFTER_S; }
  float value() const { return value_; }

 private:
  float value_ = 0;
  float silent_s_ = 0;
  bool seen_ = false;
};

}  // namespace control
