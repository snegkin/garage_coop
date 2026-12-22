// Логика твердотопливного котла: циркуляционный насос и ступени
// тепловентилятора по температуре теплоносителя. Без Arduino.
//
// Порядок старшинства: авария → ручной режим → автоматика.
#pragma once
#include "control.h"

namespace boiler {

constexpr int MAX_SPEEDS = 5;
constexpr float SAFETY_HYST = 3;       // °C, снятие перегрева и защиты от замерзания
constexpr float RUNAWAY_RATE = 0.2f;   // °C/мин: медленнее — ещё не разгон
constexpr float RUNAWAY_HOLD_S = 300;  // столько полной скорости дать, прежде чем тревожить

struct Config {
  int speeds = 3;  // рабочих скоростей, без «выкл»
  float stage_on[MAX_SPEEDS] = {60, 75, 100, 105, 110};
  float fan_hyst = 3;
  float fan_down_delay = 180;  // с
  float work_temp = 90;       // выше неё копится добавка
  float lead = 600;           // с, опережение
  float ki = 0.1f;            // °C/мин на °C

  float pump_target = 55;
  float pump_hyst = 3;

  float overheat = 100;
  float frost = 5;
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
};

// Неверные настройки не должны остановить защиту — приводим к допустимым.
inline void sanitize(Config& c) {
  using control::clampf;
  if (c.speeds < 1) c.speeds = 1;
  if (c.speeds > MAX_SPEEDS) c.speeds = MAX_SPEEDS;
  c.fan_hyst = clampf(c.fan_hyst, 0.5f, 20);
  c.fan_down_delay = clampf(c.fan_down_delay, 0, 900);
  c.work_temp = clampf(c.work_temp, 40, 110);
  c.lead = clampf(c.lead, 0, 1800);
  c.ki = clampf(c.ki, 0, 5);
  for (int i = 0; i < c.speeds; i++) {
    c.stage_on[i] = clampf(c.stage_on[i], 20, 115);
    if (i && c.stage_on[i] < c.stage_on[i - 1]) c.stage_on[i] = c.stage_on[i - 1];
  }
  c.pump_target = clampf(c.pump_target, 20, 90);
  c.pump_hyst = clampf(c.pump_hyst, 0.5f, 20);
  c.overheat = clampf(c.overheat, 70, 115);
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
      overheat_.update(t, c.overheat, SAFETY_HYST);
      frost_ = t <= c.frost || (frost_ && t < c.frost + SAFETY_HYST);
      // Первую скорость включает только настоящая температура: опережение на
      // холодном котле остужало бы его на растопке.
      const float ahead = pid_.update(t, c.work_temp, c.lead, c.ki, dt);
      o.fan = stages_.update(t < c.stage_on[0] ? t : ahead, t, c.stage_on, c.speeds, c.fan_hyst, c.fan_down_delay, dt);
      o.rate = pid_.rate_per_min();
      // Уже на полной, а температура идёт за перегрев — вентилятор не справляется.
      full_s_ = o.fan == c.speeds && t >= c.stage_on[0] ? full_s_ + dt : 0;
      runaway_ = full_s_ >= RUNAWAY_HOLD_S && o.rate > RUNAWAY_RATE &&
                 t + o.rate * c.lead / 60 > c.overheat;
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
  float full_s_ = 0;
  bool frost_ = false, runaway_ = false;
};

}  // namespace boiler
