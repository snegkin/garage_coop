// Логика твердотопливного котла: циркуляционный насос и ступени
// тепловентилятора по температуре теплоносителя. Без Arduino.
//
// Порядок старшинства: авария → ручной режим → автоматика.
#pragma once
#include "control.h"

namespace boiler {

constexpr int MAX_SPEEDS = 5;
constexpr float SAFETY_HYST = 3;       // °C, снятие перегрева и защиты от замерзания
constexpr float MIN_PULSE_S = 15;      // короче насос не включать и не отключать

enum PumpMode { PUMP_THRESHOLD = 0, PUMP_PID_RELAY = 1, PUMP_PID_PWM = 2 };

struct Config {
  int speeds = 3;  // рабочих скоростей, без «выкл»
  float stage_on[MAX_SPEEDS] = {60, 75, 100, 105, 110};
  float fan_hyst = 3;

  int pump_mode = PUMP_PID_RELAY;
  float pump_target = 55;  // порог включения либо уставка ПИД
  float pump_hyst = 3;
  float kp = 8, ki = 0.02f, kd = 0;
  float pump_window = 180;   // с, окно «реле по проценту»
  float pump_min_fan = 50;   // %, не ниже при работающем вентиляторе

  float overheat = 100;
  float frost = 5;
  int fail_stage = 1;  // скорость вентилятора при отказе датчика
};

struct Manual {
  int fan = -1;   // -1 — авто, иначе скорость
  int pump = -1;  // -1 — авто, 0/1
};

struct Output {
  int fan = 0;          // скорость 0..speeds
  float pump_pct = 0;   // задание насосу, %
  bool pump_on = false; // состояние реле
  bool overheat = false, sensor_fault = false, frost = false;
};

// Неверные настройки не должны остановить защиту — приводим к допустимым.
inline void sanitize(Config& c) {
  using control::clampf;
  if (c.speeds < 1) c.speeds = 1;
  if (c.speeds > MAX_SPEEDS) c.speeds = MAX_SPEEDS;
  c.fan_hyst = clampf(c.fan_hyst, 0.5f, 20);
  for (int i = 0; i < c.speeds; i++) {
    c.stage_on[i] = clampf(c.stage_on[i], 20, 115);
    if (i && c.stage_on[i] < c.stage_on[i - 1]) c.stage_on[i] = c.stage_on[i - 1];
  }
  if (c.pump_mode < PUMP_THRESHOLD || c.pump_mode > PUMP_PID_PWM) c.pump_mode = PUMP_THRESHOLD;
  c.pump_target = clampf(c.pump_target, 20, 90);
  c.pump_hyst = clampf(c.pump_hyst, 0.5f, 20);
  c.kp = clampf(c.kp, 0, 100);
  c.ki = clampf(c.ki, 0, 10);
  c.kd = clampf(c.kd, 0, 1000);
  c.pump_window = clampf(c.pump_window, 60, 900);
  c.pump_min_fan = clampf(c.pump_min_fan, 0, 100);
  c.overheat = clampf(c.overheat, 70, 110);
  c.frost = clampf(c.frost, 0, 15);
  if (c.fail_stage < 0) c.fail_stage = 0;
  if (c.fail_stage > c.speeds) c.fail_stage = c.speeds;
}

class Controller {
 public:
  Output step(const Config& c, const Manual& m, bool valid, float t, float dt) {
    Output o;
    o.sensor_fault = !valid;
    if (valid) {
      o.overheat = overheat_.update(t, c.overheat, SAFETY_HYST);
      frost_ = t <= c.frost || (frost_ && t < c.frost + SAFETY_HYST);
      o.frost = frost_;
      o.fan = stages_.update(t, c.stage_on, c.speeds, c.fan_hyst);
      if (c.pump_mode == PUMP_THRESHOLD)
        o.pump_pct = pump_.update(t, c.pump_target, c.pump_hyst) ? 100 : 0;
      else
        o.pump_pct = pid_.update(t, c.pump_target, c.kp, c.ki, c.kd, dt);
    } else {
      // Температура неизвестна: котёл может быть горячим — гоним воду.
      pid_.reset();
      overheat_.reset();
      frost_ = false;
      o.fan = c.fail_stage;
      stages_.set(c.fail_stage);
      o.pump_pct = 100;
    }

    if (m.fan >= 0) o.fan = m.fan > c.speeds ? c.speeds : m.fan;
    // Без циркуляции калорифер остывает — насос при вентиляторе не ниже минимума.
    if (o.fan > 0 && o.pump_pct < c.pump_min_fan) o.pump_pct = c.pump_min_fan;
    if (m.pump >= 0) o.pump_pct = m.pump ? 100 : 0;

    if (o.overheat) {
      o.fan = c.speeds;
      o.pump_pct = 100;
    }
    if (o.frost) o.pump_pct = 100;

    const bool window = slow_.update(o.pump_pct, c.pump_window, MIN_PULSE_S, dt);
    o.pump_on = c.pump_mode == PUMP_PID_RELAY ? window : o.pump_pct > 0;
    return o;
  }

 private:
  control::Hysteresis overheat_, pump_;
  control::Stages stages_;
  control::Pid pid_;
  control::SlowPwm slow_;
  bool frost_ = false;
};

}  // namespace boiler
