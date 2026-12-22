// Логика твердотопливного котла: циркуляционный насос и ступени
// тепловентилятора по температуре теплоносителя. Без Arduino.
//
// Порядок старшинства: авария → ручной режим → автоматика.
#pragma once
#include "control.h"

namespace boiler {

constexpr int MAX_SPEEDS = 5;

struct Config {
  int speeds = 3;  // рабочих скоростей, без «выкл»
  float stage_on[MAX_SPEEDS] = {60, 75, 100, 105, 110};
  float fan_hyst = 3;
  float fan_down_delay = 180;  // с
  float fan_pause = 0.5f;     // с, «всё отключено» между скоростями
  control::StagePid::Params pid;

  float pump_target = 55;
  float pump_hyst = 3;

  float overheat = 100;
  float frost = 5;
  float safety_hyst = 3;      // °C, снятие перегрева и защиты от замерзания
  float runaway_rate = 0.2f;  // °C/мин: медленнее — ещё не разгон
  float runaway_hold = 300;   // с на полной скорости, прежде чем тревожить
  float sensor_timeout = 10;  // с

  bool draw_guard = true;     // резкое падение — разбор горячей воды, а не остывание
  float draw_drop = 3;        // °C/мин
  float draw_hold = 1200;     // с
  int fail_stage = 3;  // не ниже этой скорости при отказе датчика
};

struct Manual {
  int fan = -1;   // -1 — авто, иначе скорость
  int pump = -1;  // -1 — авто, 0/1
};

struct Output {
  int fan = 0;          // скорость 0..speeds
  bool pump_on = false;
  float rate = 0;       // °C/мин
  bool overheat = false, runaway = false, sensor_fault = false, frost = false;
  bool draw = false;    // идёт разбор горячей воды, температура удерживается
};

// Неверные настройки не должны остановить защиту — приводим к допустимым.
inline void sanitize(Config& c) {
  using control::clampf;
  if (c.speeds < 1) c.speeds = 1;
  if (c.speeds > MAX_SPEEDS) c.speeds = MAX_SPEEDS;
  c.fan_hyst = clampf(c.fan_hyst, 0.5f, 20);
  c.fan_down_delay = clampf(c.fan_down_delay, 0, 900);
  c.fan_pause = clampf(c.fan_pause, 0.3f, 10);
  c.pid.target = clampf(c.pid.target, 40, 110);
  c.pid.lead_s = clampf(c.pid.lead_s, 0, 3600);
  c.pid.lead_max = clampf(c.pid.lead_max, 0, 40);
  c.pid.ki = clampf(c.pid.ki, 0, 5);
  c.pid.integral_max = clampf(c.pid.integral_max, 0, 40);
  c.pid.tau_s = clampf(c.pid.tau_s, 10, 600);
  for (int i = 0; i < c.speeds; i++) {
    c.stage_on[i] = clampf(c.stage_on[i], 20, 115);
    if (i && c.stage_on[i] < c.stage_on[i - 1]) c.stage_on[i] = c.stage_on[i - 1];
  }
  c.pump_target = clampf(c.pump_target, 20, 90);
  c.pump_hyst = clampf(c.pump_hyst, 0.5f, 20);
  c.overheat = clampf(c.overheat, 70, 115);
  c.frost = clampf(c.frost, 0, 15);
  c.safety_hyst = clampf(c.safety_hyst, 0.5f, 15);
  c.runaway_rate = clampf(c.runaway_rate, 0.05f, 10);
  c.runaway_hold = clampf(c.runaway_hold, 0, 3600);
  c.draw_drop = clampf(c.draw_drop, 1, 60);
  c.draw_hold = clampf(c.draw_hold, 60, 7200);
  c.sensor_timeout = clampf(c.sensor_timeout, 5, 120);
  if (c.fail_stage < 0) c.fail_stage = 0;
  if (c.fail_stage > c.speeds) c.fail_stage = c.speeds;
}

class Controller {
 public:
  Output step(const Config& c, const Manual& m, bool valid, float t, float dt) {
    Output o;
    o.sensor_fault = !valid;
    if (valid) {
      if (c.draw_guard) {
        t = draw_.update(t, c.draw_drop, c.draw_hold, dt);
        o.draw = draw_.active();
      }
      overheat_.update(t, c.overheat, c.safety_hyst);
      frost_ = t <= c.frost || (frost_ && t < c.frost + c.safety_hyst);
      // Первую скорость включает только настоящая температура: опережение на
      // холодном котле остужало бы его на растопке.
      const float ahead = pid_.update(t, c.pid, dt);
      o.fan = stages_.update(t < c.stage_on[0] ? t : ahead, t, c.stage_on, c.speeds, c.fan_hyst, c.fan_down_delay, dt);
      o.rate = pid_.rate_per_min();
      // Уже на полной, а температура идёт за перегрев — вентилятор не справляется.
      full_s_ = o.fan == c.speeds && t >= c.stage_on[0] ? full_s_ + dt : 0;
      runaway_ = full_s_ > 0 && full_s_ >= c.runaway_hold && o.rate > c.runaway_rate &&
                 t + o.rate * c.pid.lead_s / 60 > c.overheat;
      o.pump_on = pump_.update(t, c.pump_target, c.pump_hyst);
    } else {
      // Температура неизвестна, котёл может быть горячим: воду гоним, скорость
      // не снижаем. Перегрев остаётся в силе — датчик мог сгореть именно от него.
      pid_.reset();
      frost_ = runaway_ = false;
      stages_.raise(c.fail_stage);
      o.fan = stages_.stage() > c.speeds ? c.speeds : stages_.stage();
      o.pump_on = true;
    }
    o.overheat = overheat_.state();
    o.frost = frost_;
    o.runaway = runaway_;

    if (m.fan >= 0) o.fan = m.fan > c.speeds ? c.speeds : m.fan;
    if (o.fan > 0) o.pump_on = true;  // без циркуляции калорифер остывает
    if (m.pump >= 0) o.pump_on = m.pump;

    if (o.overheat) {
      o.fan = c.speeds;
      o.pump_on = true;
    }
    if (o.frost) o.pump_on = true;
    return o;
  }

 private:
  control::Hysteresis overheat_, pump_;
  control::Stages stages_;
  control::StagePid pid_;
  control::DrawGuard draw_;
  float full_s_ = 0;
  bool frost_ = false, runaway_ = false;
};

}  // namespace boiler
