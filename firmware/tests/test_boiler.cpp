// Проверка логики на компьютере: g++ -std=c++17 (запускает tests/test_firmware_logic.py).
#include <cmath>
#include <cstdio>

#include "../modules/boiler/boiler_logic.h"

static int failed = 0;
#define CHECK(cond) \
  do { if (!(cond)) { printf("%s:%d: %s\n", __FILE__, __LINE__, #cond); failed++; } } while (0)

using namespace boiler;

static Output hold(Controller& k, const Config& c, float t, int seconds, Manual m = {}, bool valid = true) {
  Output o;
  for (int i = 0; i < seconds; i++) o = k.step(c, m, valid, t, 1);
  return o;
}

static void stages() {
  Config c;
  Controller k;
  CHECK(hold(k, c, 59.9f, 1).fan == 0);
  CHECK(hold(k, c, 60, 1).fan == 1);
  CHECK(hold(k, c, 57.1f, 1).fan == 1);  // внутри гистерезиса
  CHECK(hold(k, c, 56.9f, 1).fan == 0);
  CHECK(hold(k, c, 59, 1).fan == 0);     // обратно — только по порогу
  CHECK(hold(k, c, 75, 1).fan == 2);
  CHECK(hold(k, c, 72.5f, 1).fan == 2);
  CHECK(hold(k, c, 71.9f, 1).fan == 1);
  CHECK(hold(k, c, 100, 1).fan == 3);
  CHECK(hold(k, c, 20, 1).fan == 0);     // резкое падение — сразу на «выкл»
  c.speeds = 1;
  CHECK(hold(k, c, 90, 1).fan == 1);
  c.speeds = 5;
  CHECK(hold(k, c, 112, 1).fan == 5);
  c.speeds = 2;                          // скоростей стало меньше на ходу
  CHECK(hold(k, c, 90, 1).fan == 2);
}

static void pump_threshold() {
  Config c;
  c.pump_mode = PUMP_THRESHOLD;
  Controller k;
  CHECK(!hold(k, c, 54, 1).pump_on);
  CHECK(hold(k, c, 55, 1).pump_on);
  CHECK(hold(k, c, 52.5f, 1).pump_on);
  CHECK(!hold(k, c, 51.9f, 1).pump_on);
}

static void pump_pid() {
  Config c;
  c.speeds = 1;
  c.stage_on[0] = 115;  // вентилятор не мешает
  Controller k;
  CHECK(hold(k, c, 40, 600).pump_pct == 0);
  Output o = hold(k, c, 58, 1);          // после холода интеграл не «должен»
  CHECK(o.pump_pct > 23 && o.pump_pct < 26);
  CHECK(hold(k, c, 58, 300).pump_pct > o.pump_pct + 10);  // интеграл дожимает
  CHECK(hold(k, c, 80, 3600).pump_pct == 100);
  CHECK(hold(k, c, 45, 1).pump_pct < 100);  // и не застревает на 100 %
  CHECK(hold(k, c, 45, 600).pump_pct == 0);

  // реле: доля включённого времени равна заданию
  Controller r;
  c.ki = 0;
  int on = 0, switches = 0;
  bool prev = false;
  for (int i = 0; i < 1800; i++) {
    bool now = r.step(c, {}, true, 60, 1).pump_on;  // 8 * 5 = 40 %
    on += now;
    switches += now != prev;
    prev = now;
  }
  CHECK(std::abs(on - 720) < 15);
  CHECK(switches <= 21);
  c.kp = 1;  // 5 % от 180 с = 9 с: короче минимального импульса
  Controller s;
  for (int i = 0; i < 400; i++) CHECK(!s.step(c, {}, true, 60, 1).pump_on);
}

static void pump_follows_fan() {
  Config c;
  c.pump_target = 80;  // уставка насоса выше порога вентилятора
  Controller k;
  Output o = hold(k, c, 65, 1);
  CHECK(o.fan == 1 && o.pump_pct == 50);
}

static void safety() {
  Config c;
  Controller k;
  Manual off{0, 0};
  Output o = hold(k, c, 90, 1, off);
  CHECK(o.fan == 0 && !o.pump_on);       // ручной режим слушается…
  o = hold(k, c, 100, 1, off);
  CHECK(o.overheat && o.fan == 3 && o.pump_on);  // …но не при перегреве
  CHECK(hold(k, c, 97.5f, 1, off).overheat);
  o = hold(k, c, 96.9f, 1, off);
  CHECK(!o.overheat && o.fan == 0);

  o = hold(k, c, 0, 1, {}, false);
  CHECK(o.sensor_fault && o.fan == 1 && o.pump_on && o.pump_pct == 100);

  Controller f;
  o = hold(f, c, 4, 1, off);
  CHECK(o.frost && o.pump_on && o.fan == 0);
  CHECK(hold(f, c, 7, 1, off).frost);
  CHECK(!hold(f, c, 8.5f, 1, off).frost);

  Manual max{9, 1};                      // скорость больше, чем есть
  CHECK(hold(f, c, 20, 1, max).fan == 3);
}

static void sensor_filter() {
  control::SensorFilter s;
  CHECK(!s.valid());
  s.update(85, 1);
  CHECK(!s.valid());                     // значение после включения датчика
  s.update(40, 1);
  CHECK(s.valid());
  s.update(85, 1);
  CHECK(s.valid() && s.value() == 40);   // скачок на 85 — не верим
  s.update(84.5f, 1);
  s.update(85, 1);
  CHECK(s.value() == 85);                // настоящие 85
  for (int i = 0; i < 9; i++) s.update(-127, 1);
  CHECK(s.valid());
  s.update(NAN, 1);
  CHECK(!s.valid());
  s.update(60, 1);
  CHECK(s.valid());
}

static void bad_config() {
  Config c;
  c.speeds = 40;
  c.stage_on[1] = 10;
  c.fail_stage = 9;
  c.pump_mode = 7;
  c.overheat = 500;
  c.fan_hyst = -4;
  sanitize(c);
  CHECK(c.speeds == 5 && c.stage_on[1] >= c.stage_on[0] && c.fail_stage == 5);
  CHECK(c.pump_mode == PUMP_THRESHOLD && c.overheat == 110 && c.fan_hyst > 0);
}

int main() {
  stages();
  pump_threshold();
  pump_pid();
  pump_follows_fan();
  safety();
  sensor_filter();
  bad_config();
  printf(failed ? "FAILED: %d\n" : "OK\n", failed);
  return failed != 0;
}
