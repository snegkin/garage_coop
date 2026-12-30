// Проверка логики на компьютере: g++ -std=c++17 (запускает tests/test_firmware_logic.py).
#include <algorithm>
#include <cmath>
#include <cstdio>

#include "../modules/boiler/boiler_logic.h"

static int failed = 0;
#define CHECK(cond) \
  do { if (!(cond)) { printf("%s:%d: %s\n", __FILE__, __LINE__, #cond); failed++; } } while (0)

using namespace boiler;

static Around at(float inlet) {
  Around a;
  a.inlet = inlet;
  return a;
}

static Output hold(Controller& k, const Config& c, float t, int seconds, Manual m = {}, bool valid = true) {
  Output o;
  for (int i = 0; i < seconds; i++) o = k.step(c, m, valid, t, 1);
  return o;
}

// Только пороги и гистерезис, без ПИД.
static Config plain() {
  Config c;
  c.pid.lead_s = c.pid.ki = c.fan_down_delay = 0;
  c.draw_guard = false;
  return c;
}

static void stages() {
  Config c = plain();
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
  CHECK(hold(k, c, 20, 1).fan == 0);
  c.speeds = 1;
  CHECK(hold(k, c, 90, 1).fan == 1);
  c.speeds = 5;
  CHECK(hold(k, c, 112, 1).fan == 5);
  c.speeds = 2;                          // скоростей стало меньше на ходу
  CHECK(hold(k, c, 90, 1).fan == 2);
}

static void down_delay() {
  Config c = plain();
  c.fan_down_delay = 60;
  Controller k;
  CHECK(hold(k, c, 80, 1).fan == 2);
  CHECK(hold(k, c, 70, 59).fan == 2);
  CHECK(hold(k, c, 74, 1).fan == 2);     // вернулась в гистерезис — отсчёт заново
  CHECK(hold(k, c, 70, 59).fan == 2);
  CHECK(hold(k, c, 70, 1).fan == 1);
  CHECK(hold(k, c, 80, 1).fan == 2);     // вверх — без задержки
}

// Температура, при которой включается полная скорость, если греть по rate °C/мин.
static float full_speed_at(const Config& c, float rate) {
  Controller k;
  for (float t = 30; t < 130; t += rate / 60)
    if (k.step(c, {}, true, std::round(t * 16) / 16, 1).fan == c.speeds) return t;
  return 999;
}

static void lead() {
  Config c;
  c.pid.ki = 0;
  CHECK(std::abs(full_speed_at(c, 0.7f) - 93) < 1);  // 100 − 0,7 °C/мин × 10 мин
  CHECK(std::abs(full_speed_at(c, 0.35f) - 96.5f) < 1);
  CHECK(std::abs(full_speed_at(c, 1.5f) - 85) < 1);  // быстрый для этого котла рост
  CHECK(std::abs(full_speed_at(c, 5) - 85) < 1);     // опережение не больше 15 °C
  Controller k;                                    // холодный котёл не обдуваем
  for (float t = 20; t < 59.9f; t += 0.15f) CHECK(k.step(c, {}, true, t, 1).fan == 0);
  Controller s;                                    // дрожание показаний — не разгон
  hold(s, c, 74, 300);
  for (int i = 0; i < 600; i++) CHECK(s.step(c, {}, true, 74 + (i % 2) * 0.0625f, 1).fan == 1);
}

static void integral() {
  Config c;
  c.draw_guard = false;
  Controller k;
  CHECK(hold(k, c, 95, 60).fan == 2);
  CHECK(hold(k, c, 95, 900).fan == 3);             // долго выше рабочей — добавить
  CHECK(hold(k, c, 85, 900).fan == 2);             // вернулась — снизить
}

// Грубая модель котла: разгорелся до heat °C/мин, вентилятор снимает тепло.
// Возвращает наибольшую температуру.
static float peak(const Config& c, float heat, int& switches) {
  const float cooling[] = {0, 0.4f, 0.8f, 1.6f};   // °C/мин при 90 °C
  Controller k;
  float t = 55, top = 0, fire = 0.5f;
  int prev = 0;
  switches = 0;
  for (int i = 0; i < 8 * 3600; i++) {
    fire += (heat - fire) / 3600;
    const int fan = k.step(c, {}, true, std::round(t * 16) / 16, 1).fan;
    switches += fan != prev;
    prev = fan;
    t += (fire - cooling[fan] * (t - 20) / 70) / 60;
    if (t > top) top = t;
  }
  return top;
}

static void boiler_model() {
  Config c;
  c.overheat = 115;                                // чтобы сравнить сам ПИД
  Config p = plain();
  p.overheat = 115;
  int sw_with, sw_without;
  const float with = peak(c, 1.4f, sw_with), without = peak(p, 1.4f, sw_without);
  printf("пик: пороги %.1f (%d перекл.), с опережением %.1f (%d) за 8 ч\n", without, sw_without, with, sw_with);
  CHECK(with < 97 && with < without - 3 && sw_with <= sw_without);
}

static void runaway() {
  Config c;
  Controller k;
  bool early = false;
  for (float t = 60; t < 99; t += 0.7f / 60) {
    const bool now = k.step(c, {}, true, t, 1).runaway;
    CHECK(!(now && t < 94));                       // полной скорости сначала дать поработать
    early |= now;
  }
  CHECK(early);                                    // ещё до перегрева
  CHECK(!hold(k, c, 95, 600).runaway);
  c.runaway_rate = 2;                              // порог тревоги настраивается
  Controller q;
  for (float t = 60; t < 99; t += 0.7f / 60) CHECK(!q.step(c, {}, true, t, 1).runaway);
}

// Котёл 95 °C; открыли горячую воду — датчик в змеевике падает до 40 °C.
static void hot_water_draw() {
  Config c;
  c.pid.ki = 0;
  c.stage_on[2] = 90;
  Controller k;
  CHECK(hold(k, c, 95, 300).fan == 3);
  float t = 95;
  for (; t > 40; t -= 0.5f) CHECK(k.step(c, {}, true, t, 1).fan == 3);
  Output o = hold(k, c, 40, 900);                  // моются 15 минут
  CHECK(o.draw && o.fan == 3 && o.pump_on);
  bool alarm = false;
  for (; t < 95; t += 0.2f) alarm |= k.step(c, {}, true, t, 1).runaway;  // змеевик прогрелся
  CHECK(!alarm);                                   // это не разгон
  o = hold(k, c, 95, 60);
  CHECK(!o.draw && o.fan == 3);

  Controller hot;                                  // перегрев разбором воды не снимается
  hold(hot, c, 104, 60);
  CHECK(hold(hot, c, 60, 600).overheat);

  Controller out;                                  // дрова прогорели: 1,5 °C/мин — верим
  hold(out, c, 95, 300);
  for (t = 95; t > 40; t -= 1.5f / 60) o = out.step(c, {}, true, t, 1);
  CHECK(!o.draw && o.fan == 0 && !o.pump_on);
  Controller late;                                 // упало и не вернулось — когда-то поверить
  hold(late, c, 95, 300);
  CHECK(hold(late, c, 40, 1000).fan == 3);
  CHECK(hold(late, c, 40, 1000).fan == 0);
}

static void pump() {
  Config c = plain();
  Controller k;
  CHECK(!hold(k, c, 54, 1).pump_on);
  CHECK(hold(k, c, 55, 1).pump_on);
  CHECK(hold(k, c, 52.5f, 1).pump_on);
  CHECK(!hold(k, c, 51.9f, 1).pump_on);
  c.pump_target = 80;                              // уставка выше порога вентилятора
  Output o = hold(k, c, 65, 1);
  CHECK(o.fan == 1 && o.pump_on);
}

static void safety() {
  Config c = plain();
  Controller k;
  Manual off{0, 0};
  Output o = hold(k, c, 90, 1, off);
  CHECK(o.fan == 0 && !o.pump_on);       // ручной режим слушается…
  o = hold(k, c, 100, 1, off);
  CHECK(o.overheat && o.fan == 3 && o.pump_on);  // …но не при перегреве
  CHECK(hold(k, c, 97.5f, 1, off).overheat);
  o = hold(k, c, 96.9f, 1, off);
  CHECK(!o.overheat && o.fan == 0);

  Controller f;
  o = hold(f, c, 4, 1, off);
  CHECK(o.frost && o.pump_on && o.fan == 0);
  CHECK(hold(f, c, 7, 1, off).frost);
  CHECK(!hold(f, c, 8.5f, 1, off).frost);

  c.frost = -20;  // тосол
  sanitize(c);
  Controller antifreeze;
  CHECK(!hold(antifreeze, c, -10, 1, off).frost && hold(antifreeze, c, -21, 1, off).pump_on);

  Manual max{9, 1};                      // скорость больше, чем есть
  CHECK(hold(f, c, 20, 1, max).fan == 3);
}

static void sensor_lost() {
  Config c;
  Controller cold;
  Output o = hold(cold, c, 0, 1, {}, false);
  CHECK(o.sensor_fault && o.fan == 3 && o.pump_on);
  c.fail_stage = 1;
  Controller warm;
  hold(warm, c, 80, 10);
  CHECK(hold(warm, c, 0, 600, {}, false).fan == 2);   // скорость не снижаем
  Controller hot;                                     // датчик сгорел от перегрева
  hold(hot, c, 118, 10);
  o = hold(hot, c, 0, 600, Manual{0, 0}, false);
  CHECK(o.overheat && o.fan == 3 && o.pump_on);
  c.draw_guard = false;
  CHECK(!hold(hot, c, 70, 600).overheat);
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
  s.update(125, 1);
  CHECK(s.value() == 125);               // предел шкалы — это горячо, а не обрыв
  for (int i = 0; i < 9; i++) s.update(-127, 1);
  CHECK(s.valid());
  s.update(NAN, 1);
  CHECK(!s.valid());
  s.update(60, 1);
  CHECK(s.valid());
}

static Output with_inlet(Controller& k, const Config& c, float t, float in, int seconds, Manual m = {}) {
  Output o;
  for (int i = 0; i < seconds; i++) o = k.step(c, m, true, t, 1, at(in));
  return o;
}

static void heater_inlet() {
  Config c = plain();
  Controller k;
  Output o = with_inlet(k, c, 70, 25, 5);
  CHECK(o.fan == 0 && o.fan_wait && o.pump_on);      // воду гоним, холодным не дуем
  o = with_inlet(k, c, 70, 40, 1);
  CHECK(o.fan == 1 && !o.fan_wait);
  CHECK(with_inlet(k, c, 70, 38, 1).fan == 1);       // внутри гистерезиса
  CHECK(with_inlet(k, c, 70, 36, 1).fan == 0);
  CHECK(with_inlet(k, c, 70, NAN, 1).fan == 1);      // датчик молчит — как без него
  CHECK(with_inlet(k, c, 91, 20, 1).fan == 2);       // котёл выше рабочей — дуем всё равно
  Manual m;
  m.fan = 2;
  o = with_inlet(k, c, 70, 20, 1, m);
  CHECK(o.fan == 2 && !o.fan_wait);
  c.overheat = 80;                                   // перегрев ниже рабочей температуры
  o = with_inlet(k, c, 82, 20, 1);
  CHECK(o.fan == 3 && o.overheat && !o.fan_wait);
  c.heater_min = 0;
  Controller always;
  CHECK(with_inlet(always, c, 65, 5, 1).fan == 1);
}

static void no_flow() {
  Config c = plain();
  Controller k;
  CHECK(!with_inlet(k, c, 74, 30, 3000).no_flow);    // котёл ещё не прогрелся
  CHECK(!with_inlet(k, c, 80, 30, 599).no_flow);
  CHECK(with_inlet(k, c, 80, 30, 1).no_flow);
  CHECK(with_inlet(k, c, 80, 62, 1).no_flow);        // разница 18 — ещё не отпустило
  CHECK(!with_inlet(k, c, 80, 64, 1).no_flow);
  CHECK(!with_inlet(k, c, 80, 62, 3000).no_flow);    // остывание по дороге — не авария
  CHECK(!with_inlet(k, c, 80, NAN, 3000).no_flow);
  Manual off;
  off.pump = 0;
  CHECK(!with_inlet(k, c, 80, 30, 3000, off).no_flow);  // насос выключили сами
  c.flow_check = false;
  CHECK(!with_inlet(k, c, 80, 30, 3000).no_flow);
}

static void radiators_only() {
  Config c = plain();
  c.has_heater = false;
  c.extra = 2;
  c.extra_on[1] = 70;
  Controller k;
  Output o = hold(k, c, 54, 1);
  CHECK(!o.pump_on && !o.extra_on[0]);
  o = hold(k, c, 65, 1);
  CHECK(o.fan == 0 && o.pump_on && o.extra_on[0] && !o.extra_on[1]);
  CHECK(hold(k, c, 70, 1).extra_on[1]);
  CHECK(hold(k, c, 67.5f, 1).extra_on[1] && !hold(k, c, 66.9f, 1).extra_on[1]);
  CHECK(!hold(k, c, 90, 1).extra_on[2]);              // третьего нет
  Manual m{2, -1, {0, 0, 1}};
  o = hold(k, c, 90, 1, m);
  CHECK(o.fan == 0 && o.pump_on && !o.extra_on[0] && !o.extra_on[1] && !o.extra_on[2]);
  o = hold(k, c, 101, 1, m);                          // перегрев — все насосы
  CHECK(o.overheat && o.fan == 0 && o.extra_on[0] && o.extra_on[1]);
  Controller f;
  CHECK(hold(f, c, 4, 1, m).extra_on[1]);             // замерзание
  Controller lost;
  o = hold(lost, c, 0, 600, {}, false);
  CHECK(o.sensor_fault && o.fan == 0 && o.pump_on && o.extra_on[0] && o.extra_on[1] && !o.extra_on[2]);

  Controller r;                                       // разгон виден и без вентилятора
  c.pid.lead_s = 600;
  c.extra_on[1] = 90;
  bool alarm = false;
  for (float t = 50; t < 89; t += 1.4f / 60) {
    o = r.step(c, {}, true, t, 1);
    if (o.runaway) { alarm = true; CHECK(o.extra_on[1]); }
  }
  CHECK(alarm);
  CHECK(!hold(r, c, 88, 900).runaway);
}

static void extra_flow() {
  Config c = plain();
  c.has_heater = false;
  c.extra = 1;
  Controller k;
  Output o = with_inlet(k, c, 80, 30, 600);           // датчик на подаче батарей
  CHECK(o.no_flow && !o.fan_wait);
  Controller off;
  CHECK(!with_inlet(off, c, 80, 30, 3000, Manual{-1, -1, {0, -1, -1}}).no_flow);  // свой насос стоит
  c.has_heater = true;                                // насос калорифера — вместе с вентилятором
  c.extra_at[0] = Circuit::heater;
  c.extra_on[0] = 90;
  Controller h;
  o = with_inlet(h, c, 62, 50, 1);
  CHECK(o.fan == 1 && o.extra_on[0]);
  c.extra_at[0] = Circuit::radiators;                 // а насос батарей — сам по себе
  CHECK(!with_inlet(h, c, 62, 50, 1).extra_on[0]);
  CHECK(with_inlet(h, c, 80, 30, 600).no_flow);       // и о протоке калорифера не говорит
}

static void loop_guard() {
  Config c;
  CHECK(std::abs(pressureOf(0.5f, 5, 0)) < 0.001f && std::abs(pressureOf(2.5f, 5, 0) - 2.5f) < 0.001f);
  CHECK(pressureOf(0.45f, 5, 0) < 0);                 // нужно для перепада
  CHECK(std::isnan(pressureOf(0, 5, 0)) && std::isnan(pressureOf(5, 5, 0)) && std::isnan(pressureOf(NAN, 5, 0)));
  CHECK(std::abs(pressureOf(1.3f, 5, 0.1f) - 1.1f) < 0.001f);

  LoopGuard g;
  auto press = [&](float bar, int s) { while (s--) g.pressure(c, bar, false, 1); return g.alarms(); };
  CHECK(!press(0.2f, 29).low && press(0.2f, 1).low);
  CHECK(press(0.32f, 1).low && !press(0.36f, 1).low);  // отпускает с запасом
  CHECK(!press(1.4f, 29).high && press(1.4f, 1).high && press(1.27f, 1).high && !press(1.2f, 1).high);
  LoopGuard::Alarms a = press(NAN, 30);
  CHECK(a.sensor && !a.low && !a.high);
  CHECK(!press(1, 1).sensor);
  for (int i = 0; i < 30; i++) g.pressure(c, 1, true, 1);  // молчит второй датчик
  CHECK(g.alarms().sensor && !press(1, 1).sensor);
  c.pressure_low = c.pressure_high = 0;
  a = press(0, 100);
  CHECK(!a.low && !press(5, 100).high);

  auto flow = [&](bool flowing, bool pump, int s) { while (s--) g.flow(c, flowing, pump, 1); return g.alarms().stalled; };
  CHECK(!flow(false, false, 500) && !flow(false, true, 59) && flow(false, true, 1));
  CHECK(!flow(true, true, 1) && !flow(false, true, 59) && !flow(false, false, 1));
}

static void filter_watch() {
  Config c;
  c.filter_rise = 0.1f;
  FilterWatch f;
  // второй датчик занижает на 0,08 бар; dp — настоящий перепад
  auto run = [&](float dp, bool pump, int s) { while (s--) f.update(c, 1, 0.92f - dp, pump, !pump, 1); };
  run(0.03f, true, 600);
  CHECK(std::isnan(f.dp()) && !f.dirty());  // погрешность ещё неизвестна
  run(0, false, 59);
  CHECK(std::isnan(f.zero()));
  run(0, false, 60);
  CHECK(std::abs(f.zero() - 0.08f) < 0.001f);
  run(0.03f, true, 29);
  CHECK(std::isnan(f.dp()));
  run(0.03f, true, 300);
  CHECK(std::abs(f.dp() - 0.03f) < 0.002f && !f.dirty());

  run(0.15f, true, 250);
  CHECK(!f.dirty());
  run(0.15f, true, 150);
  CHECK(f.dirty());
  run(0, false, 3000);
  CHECK(f.dirty() && std::abs(f.dp() - 0.15f) < 0.002f && std::abs(f.zero() - 0.08f) < 0.001f);  // стоит — помним
  run(0.09f, true, 300);
  CHECK(f.dirty());  // с запасом
  run(0.03f, true, 300);
  CHECK(!f.dirty());

  c.filter_clean = 0.1f;  // чистая сетка сама держит 0,1
  run(0.15f, true, 1000);
  CHECK(!f.dirty());
  run(0.25f, true, 500);
  CHECK(f.dirty());

  f.update(c, NAN, 1, true, false, 1);
  CHECK(std::isnan(f.dp()) && std::abs(f.zero() - 0.08f) < 0.001f);
  f.reset();
  for (int i = 0; i < 500; i++) f.update(c, 2, 1, false, true, 1);
  CHECK(std::isnan(f.zero()));  // бар разницы — не погрешность, а закрытый кран
  f.reset(0.08f);
  run(0.03f, true, 31);
  CHECK(std::abs(f.dp() - 0.03f) < 0.002f);  // погрешность — из памяти
}

static void mixing() {
  Config c = plain();
  Controller k;
  int on = 0;
  for (int i = 0; i < 3600; i++) on += k.step(c, {}, true, 3, 1).pump_on;
  CHECK(on >= 3 * 175 && on <= 3 * 185);           // по 3 минуты раз в 20
  CHECK(!hold(k, c, 9, 1).mixing);
  CHECK(hold(k, c, 3, 1).pump_on);                 // снова холодно — сразу, без ожидания
  c.mix_every = 0;
  CHECK(hold(k, c, 3, 1000).pump_on);              // без перерывов
  c.mix_every = 1200;
  c.extra = 1;
  Controller e;
  CHECK(hold(e, c, 3, 100).extra_on[0] && !hold(e, c, 3, 300).extra_on[0]);
  Around pipe;                                     // без ТЭНа холодная труба при тёплом котле — не повод
  pipe.coldest = 1;
  CHECK(!e.step(c, {}, true, 30, 1, pipe).mixing);
}

static void ten() {
  Config c = plain();
  c.ten = true;
  sanitize(c);
  CHECK(c.frost == 3);                             // пока ТЭН справляется — без тревоги
  Controller k;
  CHECK(!hold(k, c, 5.5f, 1).heat);
  Output o = hold(k, c, 5, 1);
  CHECK(o.heat && o.pump_on && o.mixing && !o.frost);
  CHECK(hold(k, c, 5.9f, 1).heat && !hold(k, c, 6, 1).heat && !hold(k, c, 5.5f, 1).heat);
  CHECK(!hold(k, c, 3, 1, {}, false).heat);        // датчик молчит — не греть вслепую
  Around dry;
  dry.dry = true;
  CHECK(!k.step(c, {}, true, 3, 1, dry).heat);     // утечка
  Manual m;
  m.ten = 1;
  CHECK(!k.step(c, m, true, 12, 1, dry).heat && hold(k, c, 14, 1, m).heat);
  CHECK(!hold(k, c, 15, 1, m).heat && !hold(k, c, 14, 1, m).heat && hold(k, c, 11.9f, 1, m).heat);  // 15 — предел и вручную
  m.ten = 0;
  CHECK(!hold(k, c, 3, 1, m).heat);
  c.ten = false;
  m.ten = 1;
  CHECK(!hold(k, c, 3, 1, m).heat);
  c.ten = true;
  k = {};
  Around pipe;                                     // котёл теплее, а батарея остыла — греть и прокачивать
  pipe.coldest = 4;
  o = k.step(c, {}, true, 10, 1, pipe);
  CHECK(o.pump_on && o.heat && !o.frost);
  CHECK(!k.step(c, {}, true, 15, 1, pipe).heat);
  pipe.coldest = 2.9f;
  CHECK(k.step(c, {}, true, 10, 1, pipe).frost);

  Controller f;                                    // ТЭН сгорел или выбило автомат
  CHECK(!hold(f, c, 4, 3500).ten_fault && hold(f, c, 4, 200).ten_fault);
  CHECK(!hold(f, c, 5.1f, 1).ten_fault);
  Controller slow;                                 // греет медленно, но греет
  bool alarm = false;
  for (float t = -5; t < 5; t += 1.5f / 3600) alarm |= slow.step(c, {}, true, t, 1).ten_fault;
  CHECK(!alarm);

  c.extra = MAX_EXTRA;                             // выход последнего насоса занят
  sanitize(c);
  CHECK(c.extra == MAX_EXTRA - 1);
  c.ten_max = 90;
  c.ten_on = 90;
  c.ten_off = 5;
  sanitize(c);
  CHECK(c.ten_max == 40 && c.ten_on == 39 && c.ten_off == 39.5f);
}

// Сутки мороза: 50 л в котле с ТЭНом 2 кВт и 100 л в батареях, на улице −20 °C.
static void ten_model() {
  Config c;
  c.ten = true;
  sanitize(c);
  Controller k;
  float boiler_t = 8, pipe_t = 8, lowest = 99, highest = 0;
  int heating = 0, pumping = 0, starts = 0;
  bool was = false;
  for (int i = 0; i < 86400; i++) {
    Around a;
    a.inlet = a.coldest = pipe_t;
    const Output o = k.step(c, {}, true, std::round(boiler_t * 16) / 16, 1, a);
    heating += o.heat;
    starts += o.heat && !was;
    was = o.heat;
    pumping += o.pump_on;
    const float flow = (o.pump_on ? 1200.0f : 10.0f) * (boiler_t - pipe_t);  // Вт: 17 л/мин или сама собой
    boiler_t += ((o.heat ? 2000 : 0) - flow - 8 * (boiler_t + 20)) / (50 * 4190);
    pipe_t += (flow - 25 * (pipe_t + 20)) / (100 * 4190);
    lowest = std::min(lowest, std::min(boiler_t, pipe_t));
    highest = std::max(highest, boiler_t);
    CHECK(!o.ten_fault);
  }
  printf("ТЭН: за сутки от %.1f до %.1f °C, греет %.0f %% (%d включений), насос %.0f %%\n", lowest, highest, heating / 864.0, starts, pumping / 864.0);
  CHECK(lowest > 3 && highest < 16 && pumping < 86400 / 4 && starts < 24 * 6);
}

static void bad_config() {
  Config c;
  c.speeds = 40;
  c.stage_on[1] = 10;
  c.fail_stage = 9;
  c.pid.lead_s = -5;
  c.overheat = 500;
  c.fan_hyst = -4;
  c.extra = 7;
  c.extra_on[2] = 900;
  sanitize(c);
  CHECK(c.speeds == 5 && c.stage_on[1] >= c.stage_on[0] && c.fail_stage == 5);
  CHECK(c.pid.lead_s == 0 && c.overheat == 115 && c.fan_hyst > 0);
  CHECK(c.extra == MAX_EXTRA && c.extra_on[2] == 90);
}

int main() {
  stages();
  down_delay();
  lead();
  integral();
  boiler_model();
  runaway();
  hot_water_draw();
  pump();
  safety();
  sensor_lost();
  sensor_filter();
  heater_inlet();
  no_flow();
  radiators_only();
  extra_flow();
  loop_guard();
  filter_watch();
  mixing();
  ten();
  ten_model();
  bad_config();
  printf(failed ? "FAILED: %d\n" : "OK\n", failed);
  return failed != 0;
}
