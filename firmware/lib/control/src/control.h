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
// порогу. Вниз — когда down_delay секунд подряд и value ниже порога ступени на
// band, и actual (настоящая температура) на band ниже той, при которой ступень
// включили: иначе, включившись с опережением, она тут же отключалась бы.
class Stages {
 public:
  static constexpr int MAX = 8;
  int update(float value, float actual, const float* on, int count, float band, float down_delay, float dt) {
    if (stage_ > count) stage_ = count;
    while (stage_ < count && value >= on[stage_]) {
      entry_[stage_] = actual < on[stage_] ? actual : on[stage_];
      stage_++;
    }
    int lower = stage_;
    while (lower > 0 && value < on[lower - 1] - band && actual < entry_[lower - 1] - band) lower--;
    if (lower == stage_) {
      below_s_ = 0;
    } else if ((below_s_ += dt) >= down_delay) {
      stage_ = lower;
      below_s_ = 0;
    }
    return stage_;
  }
  int stage() const { return stage_; }
  void raise(int stage) {
    while (stage_ < stage && stage_ < MAX) entry_[stage_++] = 1000;  // снизить можно сразу по порогу
  }

 private:
  int stage_ = 0;
  float below_s_ = 0;
  float entry_[MAX] = {};
};

// ПИД для ступенчатой нагрузки: выход — расчётная температура, по которой
// выбирается ступень. П — сама температура, Д — куда она придёт через lead_s
// секунд при нынешней скорости роста, И — добавка, пока она держится выше
// рабочей. При остывании Д не работает: раньше времени скорость не сбрасываем.
class StagePid {
 public:
  struct Params {
    float target = 90;       // рабочая температура, °C
    float lead_s = 600;      // опережение
    float lead_max = 15;     // °C, скачок от включения насоса — ещё не разгон
    float ki = 0.1f;         // °C добавки в минуту на каждый °C выше target
    float integral_max = 20; // °C
    float tau_s = 120;       // сглаживание: рост — десятые доли °C/мин, шаг DS18B20 — 0,06 °C
  };

  float update(float t, const Params& p, float dt) {
    if (!primed_) {
      slow_ = t;
      primed_ = true;
    }
    slow_ += (t - slow_) * clampf(dt / p.tau_s, 0, 1);
    rate_ = (t - slow_) / p.tau_s;
    integral_ = clampf(integral_ + p.ki * (t - p.target) * dt / 60, 0, p.integral_max);
    return t + clampf(rate_ * p.lead_s, 0, p.lead_max) + integral_;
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

// Датчик стоит в змеевике ГВС: при разборе горячей воды он остывает, а котёл —
// нет. Падение быстрее drop °C/мин считаем разбором и держим температуру,
// которая была до него, пока датчик не прогреется обратно либо не пройдёт
// hold_s с последнего падения. Настоящее остывание котла медленное и проходит.
class DrawGuard {
 public:
  float update(float t, float drop, float hold_s, float dt) {
    if (!primed_) {
      slow_ = t;
      primed_ = true;
    }
    slow_ += (t - slow_) * clampf(dt / TAU_S, 0, 1);
    if ((slow_ - t) / TAU_S * 60 > drop) {
      if (!active_) held_ = slow_;
      active_ = true;
      left_s_ = hold_s;
    } else if (active_ && ((left_s_ -= dt) <= 0 || t >= held_ - 1)) {
      active_ = false;
    }
    return active_ && held_ > t ? held_ : t;
  }
  bool active() const { return active_; }

 private:
  static constexpr float TAU_S = 30;
  float slow_ = 0, held_ = 0, left_s_ = 0;
  bool primed_ = false, active_ = false;
};

// Отсев недостоверных показаний DS18B20: обрыв (-127), мусор и «85,0» —
// значение после сброса питания датчика. Настоящие 85,0 °C принимаются, если
// прошлое показание было рядом. Датчик неисправен, если достоверных
// показаний нет дольше timeout_s.
class SensorFilter {
 public:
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
  bool valid(float timeout_s = 10) const { return seen_ && silent_s_ < timeout_s; }
  float value() const { return value_; }

 private:
  float value_ = 0;
  float silent_s_ = 0;
  bool seen_ = false;
};

}  // namespace control
