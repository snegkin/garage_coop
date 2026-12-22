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
// порогу, вниз — когда температура опустилась ниже порога ступени на band.
class Stages {
 public:
  int update(float value, const float* on, int count, float band) {
    if (stage_ > count) stage_ = count;
    while (stage_ < count && value >= on[stage_]) stage_++;
    while (stage_ > 0 && value < on[stage_ - 1] - band) stage_--;
    return stage_;
  }
  void set(int stage) { stage_ = stage; }

 private:
  int stage_ = 0;
};

// ПИД «на охлаждение»: выход 0..100 % растёт, когда температура выше
// уставки. Производная — по измерению (смена уставки не даёт скачка),
// интеграл не копится, когда выход уже упёрся в предел.
class Pid {
 public:
  float update(float value, float target, float kp, float ki, float kd, float dt) {
    const float error = value - target;
    float d = 0;
    if (primed_ && dt > 0) d = (value - prev_) / dt;
    prev_ = value;
    primed_ = true;
    const float base = kp * error + kd * d;
    const float next = clampf(integral_ + ki * error * dt, 0, 100);
    const float raw = base + next;
    const bool windup = (raw > 100 && error > 0) || (raw < 0 && error < 0);
    if (!windup || next < integral_) integral_ = next;
    return clampf(base + integral_, 0, 100);
  }
  void reset() { integral_ = 0; primed_ = false; }

 private:
  float integral_ = 0;
  float prev_ = 0;
  bool primed_ = false;
};

// Процент мощности через обычное реле: включено pct % времени каждого окна.
// Импульсы и паузы короче min_s не делаются — беречь реле и насос.
class SlowPwm {
 public:
  bool update(float pct, float window_s, float min_s, float dt) {
    pos_ += dt;
    if (pos_ >= window_s) pos_ = 0;
    float on_s = clampf(pct, 0, 100) / 100 * window_s;
    if (on_s < min_s) on_s = 0;
    if (window_s - on_s < min_s) on_s = window_s;
    return pos_ < on_s;
  }

 private:
  float pos_ = 0;
};

// Отсев недостоверных показаний DS18B20: обрыв (-127), мусор и «85,0» —
// значение после сброса питания датчика. Настоящие 85,0 °C принимаются, если
// прошлое показание было рядом. Датчик неисправен после FAULT_AFTER_S без
// достоверных показаний.
class SensorFilter {
 public:
  static constexpr float FAULT_AFTER_S = 10;
  void update(float raw, float dt) {
    bool ok = raw > -55 && raw < 125;  // NaN здесь тоже даёт false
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
