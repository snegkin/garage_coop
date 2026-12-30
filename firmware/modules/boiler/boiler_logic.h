// Логика твердотопливного котла: циркуляционные насосы и ступени
// тепловентилятора по температуре теплоносителя. Без Arduino.
// Греет калорифер, батареи или то и другое.
//
// Порядок старшинства: авария → ручной режим → автоматика.
#pragma once
#include <cmath>

#include "control.h"

namespace boiler {

constexpr int MAX_SPEEDS = 5;
constexpr int MAX_EXTRA = 3;  // насосов, кроме основного

enum class Circuit { other, heater, radiators };

struct Config {
  bool has_heater = true;  // есть калорифер; нет — вентилятор всегда выключен
  int speeds = 3;  // рабочих скоростей, без «выкл»
  float stage_on[MAX_SPEEDS] = {60, 75, 100, 105, 110};
  float fan_hyst = 3;
  float fan_down_delay = 180;  // с
  float fan_pause = 0.5f;     // с, «всё отключено» между скоростями
  control::StagePid::Params pid;

  float pump_target = 55;
  float pump_hyst = 3;
  int extra = 0;  // дополнительных насосов
  float extra_on[MAX_EXTRA] = {55, 55, 55};
  Circuit extra_at[MAX_EXTRA] = {Circuit::radiators, Circuit::radiators, Circuit::radiators};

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

  // Датчик на входе калорифера, без него — на подаче батарей (если есть)
  float heater_min = 40;   // °C: холоднее — вентилятор ждёт; 0 — не ждать
  bool flow_check = true;  // следить, доходит ли тепло до входа
  float flow_from = 75;    // °C котла, с которой тепло уже должно доходить
  float flow_gap = 20;     // °C: вход холоднее котла больше чем на столько — протока нет
  float flow_hold = 600;   // с, прежде чем тревожить

  // Замерзание: насосы гоняют воду не постоянно, а по mix_run раз в mix_every
  float mix_every = 1200;  // с; 0 — без перерывов
  float mix_run = 180;     // с

  // Электрический подогрев (ТЭН) — на выходе последнего дополнительного насоса
  bool ten = false;
  float ten_on = 5;        // °C: холоднее — греть
  float ten_off = 6;       // °C: до скольки
  float ten_max = 15;      // °C: у котла не выше, и вручную тоже
  float ten_hold = 3600;   // с: столько греет, а теплее не стало — тревога

  // Датчики давления и протока (по желанию)
  float pressure_low = 0.3f;    // бар: ниже — тревога; 0 — не следить
  float pressure_high = 1.3f;   // бар: выше — тревога; 0 — не следить
  float stall_min = 3;          // л/мин: меньше — протока нет
  float stall_hold = 60;        // с при включённом насосе, прежде чем тревожить
  float filter_clean = 0;       // бар: перепад на чистой сетке фильтра
  float filter_rise = 0.1f;     // бар сверх чистого — пора чистить
};

struct Manual {
  int fan = -1;   // -1 — авто, иначе скорость
  int pump = -1;  // -1 — авто, 0/1
  int extra[MAX_EXTRA] = {-1, -1, -1};
  int ten = -1;   // -1 — авто, 0/1
};

// Что известно о системе, кроме температуры котла.
struct Around {
  float inlet = NAN;    // вход калорифера, а без калорифера — подача батарей; NAN — датчика нет или он молчит
  float coldest = NAN;  // самый холодный датчик на трубах
  bool dry = false;     // утечка или нет протока: ТЭН мог остаться без воды
};

struct Output {
  int fan = 0;          // скорость 0..speeds
  bool pump_on = false;
  bool extra_on[MAX_EXTRA] = {};
  float rate = 0;       // °C/мин
  bool overheat = false, runaway = false, sensor_fault = false, frost = false;
  bool no_flow = false;   // котёл горячий, а тепло от него не доходит
  bool fan_wait = false;  // вентилятор ждёт горячей воды на входе калорифера
  bool heat = false;      // ТЭН включён
  bool ten_fault = false; // ТЭН включён, а теплее не становится
  bool mixing = false;    // холодно: насосы гоняют воду с перерывами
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
  if (c.extra < 0) c.extra = 0;
  if (c.extra > MAX_EXTRA) c.extra = MAX_EXTRA;
  if (c.ten && c.extra == MAX_EXTRA) c.extra--;
  for (float& on : c.extra_on) on = clampf(on, 20, 90);
  c.mix_every = clampf(c.mix_every, 0, 14400);
  c.mix_run = clampf(c.mix_run, 60, 3600);
  c.ten_max = clampf(c.ten_max, -30, 40);
  c.ten_on = clampf(c.ten_on, -35, c.ten_max - 1);
  c.ten_off = clampf(c.ten_off, c.ten_on + 0.5f, c.ten_max);
  c.ten_hold = clampf(c.ten_hold, 600, 14400);
  c.overheat = clampf(c.overheat, 70, 115);
  c.frost = clampf(c.frost, -40, 15);  // минус — для тосола
  if (c.ten && c.frost > c.ten_on - 2) c.frost = c.ten_on - 2;  // пока ТЭН справляется — без тревоги
  c.safety_hyst = clampf(c.safety_hyst, 0.5f, 15);
  c.runaway_rate = clampf(c.runaway_rate, 0.05f, 10);
  c.runaway_hold = clampf(c.runaway_hold, 0, 3600);
  c.draw_drop = clampf(c.draw_drop, 1, 60);
  c.draw_hold = clampf(c.draw_hold, 60, 7200);
  c.heater_min = clampf(c.heater_min, 0, 70);
  c.flow_from = clampf(c.flow_from, 40, 110);
  c.flow_gap = clampf(c.flow_gap, 5, 60);
  c.flow_hold = clampf(c.flow_hold, 60, 3600);
  c.pressure_low = clampf(c.pressure_low, 0, 25);
  c.pressure_high = clampf(c.pressure_high, 0, 25);
  c.stall_min = clampf(c.stall_min, 0.1f, 100);
  c.stall_hold = clampf(c.stall_hold, 10, 900);
  c.filter_clean = clampf(c.filter_clean, 0, 1);
  c.filter_rise = clampf(c.filter_rise, 0.02f, 1);
  c.sensor_timeout = clampf(c.sensor_timeout, 5, 120);
  if (c.fail_stage < 0) c.fail_stage = 0;
  if (c.fail_stage > c.speeds) c.fail_stage = c.speeds;
}

// Датчик 0,5–4,5 В: напряжение -> бар; max — бар при 4,5 В, zero — поправка.
// Чуть ниже нуля не обрезаем: для перепада на фильтре важна и эта разница.
// NAN — обрыв или замыкание.
inline float pressureOf(float volts, float max, float zero) {
  if (!(volts > 0.3f && volts < 4.7f)) return NAN;
  return (volts - 0.5f) / 4 * max + zero;
}

// Давление и проток: только тревоги, насосами и вентилятором не управляют.
class LoopGuard {
 public:
  struct Alarms {
    bool low = false, high = false, sensor = false, stalled = false;
  };

  // bar — первый датчик, по нему пороги; any_lost — молчит любой из датчиков
  void pressure(const Config& c, float bar, bool any_lost, float dt) {
    const bool lost = std::isnan(bar);
    a_.sensor = held(sensor_s_, lost || any_lost, dt, HOLD);
    a_.low = held(low_s_, !lost && c.pressure_low > 0 && bar < c.pressure_low + (a_.low ? BAND : 0), dt, HOLD);
    a_.high = held(high_s_, !lost && c.pressure_high > 0 && bar > c.pressure_high - (a_.high ? BAND : 0), dt, HOLD);
  }
  void flow(const Config& c, bool flowing, bool pump_on, float dt) {
    a_.stalled = held(stall_s_, pump_on && !flowing, dt, c.stall_hold);
  }
  const Alarms& alarms() const { return a_; }
  void reset() { *this = {}; }

 private:
  static constexpr float HOLD = 30, BAND = 0.05f;  // с; бар
  static bool held(float& s, bool bad, float dt, float hold) {
    s = bad ? s + dt : 0;
    return s >= hold;
  }
  Alarms a_;
  float sensor_s_ = 0, low_s_ = 0, high_s_ = 0, stall_s_ = 0;
};

// Засор сетки фильтра по двум датчикам давления, до и после неё. Датчики врут
// друг относительно друга сильнее, чем чистая сетка держит воду, поэтому их
// разницу при стоящих насосах запоминаем и вычитаем.
class FilterWatch {
 public:
  // running — включён основной насос; still — вода стоит, все насосы выключены
  void update(const Config& c, float before, float after, bool running, bool still, float dt) {
    if (std::isnan(before) || std::isnan(after)) {
      still_s_ = run_s_ = bad_s_ = 0;
      dp_ = NAN;
      return;
    }
    const float diff = before - after;
    still_s_ = still ? still_s_ + dt : 0;
    run_s_ = running ? run_s_ + dt : 0;
    if (still_s_ >= SETTLE_STILL && std::fabs(diff) <= ZERO_MAX)
      zero_ = std::isnan(zero_) ? diff : zero_ + (diff - zero_) * control::clampf(dt / SMOOTH, 0, 1);
    if (run_s_ < SETTLE_RUN || std::isnan(zero_)) {  // насос стоит — помним последнее
      bad_s_ = 0;
      return;
    }
    const float now = diff - zero_;
    dp_ = std::isnan(dp_) ? now : dp_ + (now - dp_) * control::clampf(dt / SMOOTH, 0, 1);
    bad_s_ = dp_ > c.filter_clean + c.filter_rise ? bad_s_ + dt : 0;
    if (bad_s_ >= HOLD) dirty_ = true;
    if (dp_ < c.filter_clean + 0.8f * c.filter_rise) dirty_ = false;
  }
  float dp() const { return dp_; }      // бар; NAN — ещё не измерен
  bool dirty() const { return dirty_; }
  float zero() const { return zero_; }  // бар; NAN — насосы ещё не стояли
  void reset(float zero = NAN) {
    *this = {};
    zero_ = zero;
  }

 private:
  static constexpr float SETTLE_STILL = 60, SETTLE_RUN = 30, SMOOTH = 30, HOLD = 300;  // с
  static constexpr float ZERO_MAX = 0.5f;  // бар: больше — уже не погрешность
  float zero_ = NAN, dp_ = NAN, still_s_ = 0, run_s_ = 0, bad_s_ = 0;
  bool dirty_ = false;
};

class Controller {
 public:
  Output step(const Config& c, const Manual& m, bool valid, float t, float dt, const Around& around = {}) {
    const float inlet = around.inlet;
    float low = t;  // самое холодное место системы
    Output o;
    o.sensor_fault = !valid;
    if (valid) {
      if (c.draw_guard) {
        t = draw_.update(t, c.draw_drop, c.draw_hold, dt);
        o.draw = draw_.active();
      }
      overheat_.update(t, c.overheat, c.safety_hyst);
      // С подогревом следим и за трубами: котёл у ТЭНа тёплый, а батарея могла остыть.
      low = c.ten && !std::isnan(around.coldest) && around.coldest < t ? around.coldest : t;
      frost_ = low <= c.frost || (frost_ && low < c.frost + c.safety_hyst);
      const float mix_at = c.ten && c.ten_on > c.frost ? c.ten_on : c.frost;
      chill_ = low <= mix_at || (chill_ && low < mix_at + c.safety_hyst);
      // Первую скорость включает только настоящая температура: опережение на
      // холодном котле остужало бы его на растопке.
      const float ahead = pid_.update(t, c.pid, dt);
      o.fan = stages_.update(t < c.stage_on[0] ? t : ahead, t, c.stage_on, c.speeds, c.fan_hyst, c.fan_down_delay, dt);
      o.rate = pid_.rate_per_min();
      // Уже на полной, а температура идёт за перегрев — вентилятор не справляется.
      // Без калорифера «на полной» — это включённый насос.
      const bool hot = pump_.update(t, c.pump_target, c.pump_hyst);
      full_s_ = (c.has_heater ? o.fan == c.speeds && t >= c.stage_on[0] : hot) ? full_s_ + dt : 0;
      runaway_ = full_s_ > 0 && full_s_ >= c.runaway_hold && o.rate > c.runaway_rate &&
                 t + o.rate * c.pid.lead_s / 60 > c.overheat;
      if (!c.has_heater) o.fan = 0;
      o.pump_on = hot || o.fan > 0;
      // Котёл разгоняется — тепло снимают все контуры.
      for (int i = 0; i < MAX_EXTRA; i++) o.extra_on[i] = extra_[i].update(t, c.extra_on[i], c.pump_hyst) || runaway_;
      // С рабочей температуры котла дуем в любом случае: датчик мог отойти от трубы.
      if (std::isnan(inlet) || inlet >= c.heater_min) cold_ = false;
      else if (inlet < c.heater_min - 3) cold_ = true;
      o.fan_wait = o.fan > 0 && cold_ && t < c.pid.target;
      if (o.fan_wait) o.fan = 0;
    } else {
      // Температура неизвестна, котёл может быть горячим: воду гоним, скорость
      // не снижаем. Перегрев остаётся в силе — датчик мог сгореть именно от него.
      pid_.reset();
      frost_ = runaway_ = cold_ = chill_ = false;
      stages_.raise(c.fail_stage);
      o.fan = !c.has_heater ? 0 : stages_.stage() > c.speeds ? c.speeds : stages_.stage();
      o.pump_on = true;
      for (bool& on : o.extra_on) on = true;
    }
    o.overheat = overheat_.state();
    o.frost = frost_;
    o.runaway = runaway_;

    if (m.fan >= 0 && c.has_heater) o.fan = m.fan > c.speeds ? c.speeds : m.fan;
    if (o.fan > 0) o.pump_on = true;  // без циркуляции калорифер остывает
    if (m.pump >= 0) o.pump_on = m.pump;
    if (o.overheat) o.fan = c.has_heater ? c.speeds : 0;
    heat(c, m, valid && !o.overheat && !around.dry, t, low, dt);
    o.heat = heating_;
    o.ten_fault = ten_fault_;
    // ТЭН греет воду вокруг себя: без прокачки датчик на трубе узнал бы об этом поздно.
    o.mixing = chill_ || heating_;
    mix_s_ = o.mixing ? mix_s_ + dt : 0;
    if (mix_s_ >= c.mix_every) mix_s_ = 0;
    const bool pump_now = o.overheat || (o.mixing && (c.mix_every <= c.mix_run || mix_s_ < c.mix_run));
    if (pump_now) o.pump_on = true;

    // Насосы контура, где стоит датчик входа: стоит хоть один — о протоке судить нельзя.
    bool pumped = o.pump_on;
    for (int i = 0; i < MAX_EXTRA; i++) {
      bool& on = o.extra_on[i];
      if (o.fan > 0 && c.extra_at[i] == Circuit::heater) on = true;
      if (m.extra[i] >= 0) on = m.extra[i];
      if (pump_now) on = true;
      if (i >= c.extra) on = false;
      else if (c.extra_at[i] == (c.has_heater ? Circuit::heater : Circuit::radiators)) pumped &= on;
    }
    if (o.fan > 0 || m.fan >= 0) o.fan_wait = false;

    // Разница температур что-то значит, только пока насос включён.
    const float ease = no_flow_ ? 3 : 0;
    const bool gap = c.flow_check && valid && !std::isnan(inlet) && pumped && t >= c.flow_from - ease &&
                     t - inlet > c.flow_gap - ease;
    gap_s_ = gap ? gap_s_ + dt : 0;
    no_flow_ = gap && (no_flow_ || gap_s_ >= c.flow_hold);
    o.no_flow = no_flow_;
    return o;
  }

 private:
  // Без показаний, при перегреве, утечке и без протока ТЭН не включается никогда, и вручную тоже.
  // Греет, пока не согреется самое холодное место (low), но у котла (t) — не выше ten_max.
  void heat(const Config& c, const Manual& m, bool allowed, float t, float low, float dt) {
    if (allowed) ten_top_.update(t, c.ten_max, 3);
    const bool wanted = m.ten >= 0 ? m.ten == 1 : low <= c.ten_on || (heating_ && low < c.ten_off);
    const bool on = c.ten && allowed && wanted && !ten_top_.state();
    if (!on || !heating_ || t >= ten_from_ + 1) {  // стало теплее на градус — отсчёт заново
      ten_from_ = t;
      ten_s_ = 0;
      ten_fault_ = false;
    } else {
      ten_s_ += dt;
      ten_fault_ = ten_s_ >= c.ten_hold && t <= c.ten_on;
    }
    heating_ = on;
  }

  control::Hysteresis overheat_, ten_top_, pump_, extra_[MAX_EXTRA];
  control::Stages stages_;
  control::StagePid pid_;
  control::DrawGuard draw_;
  float full_s_ = 0, gap_s_ = 0, mix_s_ = 0, ten_s_ = 0, ten_from_ = 0;
  bool chill_ = false, heating_ = false, ten_fault_ = false;
  bool frost_ = false, runaway_ = false, cold_ = false, no_flow_ = false;
};

}  // namespace boiler
