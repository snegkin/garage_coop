// Модуль «Твердотопливный котёл» на платах с ESP32, выводы — pins.h.
// Подключение и настройка — firmware/README.md.
#include <GarageNode.h>
#include <Preferences.h>
#include <Screen.h>

#include "boiler_logic.h"
#include "bus.h"
#include "pins.h"

GARAGE_MODULE("boiler", "1.7.0")

namespace {
// PIN_SENSORS — шина DS18B20; PIN_PUMP, PIN_FAN, PIN_EXTRA — реле насоса, скоростей и насосов 2–4;
// PIN_PRESSURE — датчики 0,5–4,5 В через делители 1:2; PIN_FLOW — реле или счётчик протока, замыкает на GND
constexpr int MAX_PRESSURE = 3;
static_assert(sizeof PIN_FAN == boiler::MAX_SPEEDS * sizeof(int) && sizeof PIN_EXTRA == boiler::MAX_EXTRA * sizeof(int) &&
              sizeof PIN_PRESSURE == MAX_PRESSURE * sizeof(int), "pins.h");
constexpr uint32_t STEP_MS = 1000;
constexpr int MAX_SENSORS = 8;

GarageNode node;
Screen display;
std::string fan_names[boiler::MAX_SPEEDS];
OneWire bus(PIN_SENSORS);
boiler::Config config;
boiler::Manual manual;
boiler::Controller controller;
boiler::Output output;
bool relay_active_low = true, pump_nc = false;
bool outputs_ready = false;  // до первых настроек полярность реле неизвестна — выходы отключены
uint32_t manual_until = 0;
bool manual_active = false;

struct Sensor {
  uint8_t addr[8];
  char name[17];
  control::SensorFilter filter;
};
Sensor sensors[MAX_SENSORS];
int sensor_count = 0;
boiler::LoopGuard guard;
boiler::FilterWatch filter;
Preferences store;  // погрешность датчиков у фильтра переживает перезагрузку
struct Pressure {
  float max = 5, zero = 0, bar = NAN;
} pressures[MAX_PRESSURE];
float zero_saved = NAN;
int pressure_count = 0, filter_in = -1, filter_out = -1;  // номера датчиков до и после фильтра
enum class Flow { none, contact, pulse } flow_kind = Flow::none;
float pulses_per_liter = 396;
float liters = 0;  // л/мин
bool flowing = false;
volatile uint32_t pulses = 0;

void IRAM_ATTR onPulse() {
  static uint32_t last = 0;
  const uint32_t now = micros();
  if (now - last < 1000) return;  // помеха
  last = now;
  pulses = pulses + 1;
}

// Места датчиков с сайта: номер датчика и "supply", "heater_in", "rad_in" или прочее (только показ).
struct Place {
  String name, place;
} places[MAX_SENSORS];
int place_count = 0;

void relay(int pin, bool on) { digitalWrite(pin, on != relay_active_low ? HIGH : LOW); }

void setFan(int speed) {
  static int applied = 0, wanted = 0;
  static uint32_t off_at = 0;
  if (speed != wanted) {
    // Две обмотки одновременно включать нельзя: сначала отключить все.
    wanted = speed;
    applied = 0;
    off_at = millis();
  }
  if (wanted != applied && millis() - off_at >= config.fan_pause * 1000) applied = wanted;
  for (int i = 0; i < boiler::MAX_SPEEDS; i++)
    if (i + 1 != applied) relay(PIN_FAN[i], false);
  if (applied) relay(PIN_FAN[applied - 1], true);
}

// pump_nc — насос через нормально замкнутый контакт: без питания модуля он крутится.
void setPumps(const boiler::Output& o) {
  relay(PIN_PUMP, o.pump_on != pump_nc);
  for (int i = 0; i < boiler::MAX_EXTRA; i++) relay(PIN_EXTRA[i], i < config.extra && o.extra_on[i] != pump_nc);
  // ТЭН — всегда через нормально разомкнутый контакт: без питания модуля он выключен.
  if (config.ten) relay(PIN_EXTRA[boiler::MAX_EXTRA - 1], o.heat);
}

void enableOutputs() {
  outputs_ready = true;
  for (int pin : PIN_FAN) {
    relay(pin, false);  // уровень — раньше режима, чтобы реле не щёлкнуло
    pinMode(pin, OUTPUT);
    relay(pin, false);
  }
  setPumps({});
  pinMode(PIN_PUMP, OUTPUT);
  for (int pin : PIN_EXTRA) pinMode(pin, OUTPUT);
  setPumps({});
}

void applyOutputs() {
  if (!outputs_ready) return;
  setFan(output.fan);
  setPumps(output);
}

void scanBus() {
  uint8_t addr[8];
  bus.reset_search();
  while (bus.search(addr)) {
    if (OneWire::crc8(addr, 7) != addr[7] || addr[0] != 0x28) continue;
    bool known = false;
    for (int i = 0; i < sensor_count; i++) known |= memcmp(sensors[i].addr, addr, 8) == 0;
    if (known || sensor_count >= MAX_SENSORS) continue;
    Sensor& s = sensors[sensor_count++];
    memcpy(s.addr, addr, 8);
    for (int i = 0; i < 8; i++) snprintf(s.name + i * 2, 3, "%02x", addr[i]);
  }
}

float readSensor(const Sensor& s) {
  uint8_t data[9];
  if (!bus.reset()) return NAN;
  bus.select(s.addr);
  bus.write(0xBE);
  bus.read_bytes(data, 9);
  if (OneWire::crc8(data, 8) != data[8] || (data[4] & 0x1F) != 0x1F) return NAN;  // линия в нуле тоже даёт верную CRC
  return static_cast<int16_t>(data[1] << 8 | data[0]) / 16.0f;
}

void readSensors(float dt) {
  static uint32_t scanned = 0;
  bool lost = sensor_count == 0;
  for (int i = 0; i < sensor_count; i++) {
    sensors[i].filter.update(readSensor(sensors[i]), dt);
    lost |= !sensors[i].filter.valid(config.sensor_timeout);
  }
  if (!scanned || millis() - scanned > (lost ? 10000u : 300000u)) {
    scanned = millis() | 1;
    scanBus();
  }
  bus.reset();  // запустить следующее измерение (0,75 с) сразу на всех
  bus.skip();
  bus.write(0x44);
}

float valueOf(const String& name) {
  for (int i = 0; i < sensor_count; i++)
    if (name == sensors[i].name && sensors[i].filter.valid(config.sensor_timeout)) return sensors[i].filter.value();
  return NAN;
}

// Температура теплоносителя — самый горячий из датчиков «Теплоноситель»; не
// выбран ни один — из тех, кому место не назначено. Отказ любого из них
// считается отказом: пропавшим мог быть как раз самый горячий.
bool coolant(float& t) {
  bool found = false, chosen = false;
  auto take = [&](const String& name) {
    const float value = valueOf(name);
    if (isnan(value)) return false;
    if (!found || value > t) t = value;
    return found = true;
  };
  for (int i = 0; i < place_count; i++) {
    if (places[i].place != "supply") continue;
    chosen = true;
    if (!take(places[i].name)) return false;
  }
  if (chosen) return found;
  for (int i = 0; i < sensor_count; i++) {
    bool placed = false;
    for (int k = 0; k < place_count; k++) placed |= places[k].name == sensors[i].name;
    if (!placed && !take(sensors[i].name)) return false;
  }
  return found;
}

// Вход калорифера, без калорифера — самая горячая подача батарей: контуров
// может быть несколько, и часть насосов стоит.
float inlet() {
  const char* place = config.has_heater ? "heater_in" : "rad_in";
  float hottest = NAN;
  for (int i = 0; i < place_count; i++) {
    if (places[i].place != place) continue;
    const float value = valueOf(places[i].name);
    if (isnan(hottest) || value > hottest) hottest = value;
  }
  return hottest;
}

// Самое холодное место системы отопления. Датчик воздуха и «другое» — не про воду.
float coldest() {
  float low = NAN;
  for (int i = 0; i < place_count; i++) {
    const String& at = places[i].place;
    if (at != "supply" && at != "heater_in" && at != "heater_out" && at != "rad_in" && at != "rad_out") continue;
    const float value = valueOf(places[i].name);
    if (isnan(low) || value < low) low = value;
  }
  return low;
}

// Утечка или вода стоит при работающем насосе. Снимается, только когда проток
// виден снова: в перерыве между прокачками тревоги о протоке нет.
bool dry() {
  static bool now = false;
  const auto& loop = guard.alarms();
  if (loop.low || loop.stalled) now = true;
  else if (flow_kind == Flow::none || flowing) now = false;
  return now;
}

void readFlow(float dt) {
  if (flow_kind == Flow::none) return;
  static uint32_t seen = 0;
  const uint32_t count = pulses;
  liters += ((count - seen) * 60 / pulses_per_liter / dt - liters) * min(dt / 5, 1.0f);
  seen = count;
  flowing = flow_kind == Flow::pulse ? liters >= config.stall_min : digitalRead(PIN_FLOW) == LOW;
  guard.flow(config, flowing, output.pump_on, dt);
}

void readLoop(float dt) {
  bool lost = false;
  for (int k = 0; k < pressure_count; k++) {
    Pressure& p = pressures[k];
    uint32_t mv = 0;
    for (int i = 0; i < 32; i++) mv += analogReadMilliVolts(PIN_PRESSURE[k]);
    const float now = boiler::pressureOf(mv / 32.0f * 2 / 1000, p.max, p.zero);
    p.bar = isnan(now) || isnan(p.bar) ? now : p.bar + (now - p.bar) * min(dt / 3, 1.0f);
    lost |= isnan(p.bar);
  }
  if (pressure_count) guard.pressure(config, pressures[0].bar, lost, dt);
  readFlow(dt);
  if (filter_in < 0 || filter_out < 0) return;
  bool still = !output.pump_on && !(flow_kind != Flow::none && flowing);
  for (int i = 0; i < config.extra; i++) still &= !output.extra_on[i];
  filter.update(config, pressures[filter_in].bar, pressures[filter_out].bar, output.pump_on, still, dt);
  // Во флеш — только заметное изменение и не чаще раза в час.
  static uint32_t saved_at = 0;
  const float zero = filter.zero();
  if (!isnan(zero) && (isnan(zero_saved) || (fabsf(zero - zero_saved) > 0.005f && millis() - saved_at > 3600000))) {
    store.putFloat("zero", zero);
    zero_saved = zero;
    saved_at = millis();
  }
}

void applyPressure(JsonDocument& doc) {
  pressure_count = constrain(doc["pressure_sensors"] | 0, 0, MAX_PRESSURE);
  filter_in = filter_out = -1;
  String around;  // какие датчики стоят у фильтра
  for (int k = 0; k < pressure_count; k++) {
    const String key = "press" + String(k + 1), place = doc[key + "_place"] | "";
    pressures[k].max = constrain(doc[key + "_max"] | 5.0f, 1.0f, 25.0f);
    pressures[k].zero = constrain(doc[key + "_zero"] | 0.0f, -2.0f, 2.0f);
    pressures[k].bar = NAN;
    if (place == "filter_in") filter_in = k;
    else if (place == "filter_out") filter_out = k;
    else continue;
    around += place + k + "/" + String(pressures[k].max, 2) + "/" + String(pressures[k].zero, 3) + ";";
  }
  // Те же датчики — помним их погрешность, засор и перепад; другие — всё заново.
  static String known;
  if (filter_in < 0 || filter_out < 0) {
    known = "";
    return filter.reset();
  }
  if (around == known) return;
  known = around;
  if (store.getString("around") != around) {
    store.remove("zero");
    store.putString("around", around);
  }
  zero_saved = store.getFloat("zero", NAN);
  filter.reset(zero_saved);
}

void applyConfig(JsonDocument& doc) {
  boiler::Config c;
  c.speeds = doc["speeds"] | c.speeds;
  for (int i = 0; i < boiler::MAX_SPEEDS; i++)
    c.stage_on[i] = doc["stage" + String(i + 1) + "_on"] | c.stage_on[i];
  c.fan_hyst = doc["fan_hyst"] | c.fan_hyst;
  c.fan_down_delay = doc["fan_down_delay"] | c.fan_down_delay;
  c.fan_pause = doc["fan_pause"] | c.fan_pause;
  c.pid.target = doc["work_temp"] | c.pid.target;
  c.pid.lead_s = doc["lead"] | c.pid.lead_s;
  c.pid.lead_max = doc["lead_max"] | c.pid.lead_max;
  c.pid.ki = doc["ki"] | c.pid.ki;
  c.pid.integral_max = doc["integral_max"] | c.pid.integral_max;
  c.pid.tau_s = doc["rate_tau"] | c.pid.tau_s;
  c.safety_hyst = doc["safety_hyst"] | c.safety_hyst;
  c.runaway_rate = doc["runaway_rate"] | c.runaway_rate;
  c.runaway_hold = doc["runaway_hold"] | c.runaway_hold;
  c.sensor_timeout = doc["sensor_timeout"] | c.sensor_timeout;
  c.pump_target = doc["pump_target"] | c.pump_target;
  c.pump_hyst = doc["pump_hyst"] | c.pump_hyst;
  c.has_heater = strcmp(doc["heating"] | "heater", "radiators") != 0;
  c.extra = doc["pumps"] | c.extra;
  for (int i = 0; i < boiler::MAX_EXTRA; i++) {
    const String key = "pump" + String(i + 2);
    const String at = doc[key + "_place"] | "";
    c.extra_on[i] = doc[key + "_on"] | c.extra_on[i];
    c.extra_at[i] = at == "heater" ? boiler::Circuit::heater : at == "other" ? boiler::Circuit::other : boiler::Circuit::radiators;
  }
  c.overheat = doc["overheat"] | c.overheat;
  c.frost = doc["frost"] | c.frost;
  c.fail_stage = doc["fail_stage"] | c.fail_stage;
  c.mix_every = (doc["mix_every"] | 20.0f) * 60;
  c.mix_run = (doc["mix_run"] | 3.0f) * 60;
  c.ten = doc["ten"] | false;
  c.ten_on = doc["ten_on"] | c.ten_on;
  c.ten_off = doc["ten_off"] | c.ten_off;
  c.ten_max = doc["ten_max"] | c.ten_max;
  c.ten_hold = (doc["ten_hold"] | 60.0f) * 60;
  c.draw_guard = doc["draw_guard"] | c.draw_guard;
  c.draw_drop = doc["draw_drop"] | c.draw_drop;
  c.draw_hold = doc["draw_hold"] | c.draw_hold;
  c.heater_min = doc["heater_min"] | c.heater_min;
  c.flow_check = doc["flow_check"] | c.flow_check;
  c.flow_from = doc["flow_from"] | c.flow_from;
  c.flow_gap = doc["flow_gap"] | c.flow_gap;
  c.flow_hold = doc["flow_hold"] | c.flow_hold;
  c.pressure_low = doc["pressure_low"] | c.pressure_low;
  c.pressure_high = doc["pressure_high"] | c.pressure_high;
  c.stall_min = doc["stall_min"] | c.stall_min;
  c.stall_hold = doc["stall_hold"] | c.stall_hold;
  c.filter_clean = doc["filter_clean"] | c.filter_clean;
  c.filter_rise = doc["filter_rise"] | c.filter_rise;
  applyPressure(doc);
  const String flow = doc["flow_sensor"] | "none";
  flow_kind = flow == "contact" ? Flow::contact : flow == "pulse" ? Flow::pulse : Flow::none;
  pulses_per_liter = constrain(doc["flow_pulses"] | 396.0f, 1.0f, 10000.0f);
  guard.reset();
  boiler::sanitize(c);
  config = c;
  place_count = 0;
  const int wanted = constrain(doc["sensors"] | 0, 0, MAX_SENSORS);
  for (int i = 1; i <= wanted; i++) {
    const String name = doc["sensor" + String(i) + "_id"] | "";
    if (name.length()) places[place_count++] = {name, doc["sensor" + String(i) + "_place"] | ""};
  }
  for (int i = 0; i < boiler::MAX_SPEEDS; i++) fan_names[i] = doc["stage" + String(i + 1) + "_name"] | "";
#if !defined(BOARD_C5) && !defined(BOARD_C6)  // у них выводы экрана заняты реле
  display.configure(doc["display"] | "none", doc["display_off"] | 0, doc["display_flip"] | false);
#endif
  relay_active_low = doc["relay_active_low"] | true;
  pump_nc = doc["pump_nc"] | false;
  if (!outputs_ready) enableOutputs();
}

void draw(bool valid, float t) {
  screen::Page page;
  page.title = manual_active ? "Котёл, вручную" : "Котёл";
  page.online = node.online();
  if (node.portalOpen()) {
    page.lines = {"Настройка: сеть", node.portalName().c_str(), "пароль garage-setup"};
    display.show(page);
    return;
  }
  const auto& loop = guard.alarms();
  const std::pair<bool, const char*> alarms[] = {
      {output.overheat, "ПЕРЕГРЕВ"}, {output.runaway, "КОТЁЛ РАЗГОНЯЕТСЯ"}, {output.no_flow, "ТЕПЛО НЕ УХОДИТ"},
      {output.sensor_fault, "НЕТ ДАТЧИКА ТЕМП."}, {output.frost, "МОЖЕТ ЗАМЁРЗНУТЬ"}, {output.ten_fault, "ТЭН НЕ ГРЕЕТ"}, {loop.stalled, "НАСОС БЕЗ ПРОТОКА"},
      {loop.low, "НИЗКОЕ ДАВЛЕНИЕ"}, {loop.high, "ВЫСОКОЕ ДАВЛЕНИЕ"}, {loop.sensor, "НЕТ ДАТЧИКА ДАВЛ."},
      {filter.dirty(), "ЧИСТИТЬ ФИЛЬТР"}};
  for (const auto& alarm : alarms)
    if (alarm.first) page.lines.push_back(alarm.second);
  page.alarms = page.lines.size();
  page.big = valid ? screen::number(t, 1, "°") : "--";
  if (output.heat) page.lines.push_back("ТЭН греет");
  page.lines.push_back(output.pump_on ? "Насос включён" : "Насос выключен");
  if (config.has_heater) page.lines.push_back("Обдув: " + (output.fan ? fan_names[output.fan - 1] : std::string("выкл")));
  if (pressure_count && !isnan(pressures[0].bar)) page.lines.push_back("Давление " + screen::number(max(pressures[0].bar, 0.0f), 2, " бар"));
  if (flow_kind == Flow::pulse) page.lines.push_back("Проток " + screen::number(liters, 1, " л/мин"));
  display.show(page);
}

void publish(bool valid, float t) {
  JsonDocument doc;
  if (valid) doc["t"] = roundf(t * 10) / 10;
  doc["fan"] = output.fan;
  if (valid) doc["rate"] = roundf(output.rate * 100) / 100;
  doc["pump_on"] = output.pump_on;
  JsonArray pumps = doc["pumps"].to<JsonArray>();
  for (int i = 0; i < config.extra; i++) pumps.add(output.extra_on[i]);
  if (config.ten) doc["ten"] = output.heat;
  if (output.mixing) doc["mixing"] = true;
  if (output.draw) doc["draw"] = true;
  if (output.fan_wait) doc["fan_wait"] = true;
  if (manual_active) {
    doc["manual"]["fan"] = manual.fan;
    doc["manual"]["pump"] = manual.pump;
  }
  JsonArray alarms = doc["alarms"].to<JsonArray>();
  if (output.overheat) alarms.add("overheat");
  if (output.runaway) alarms.add("runaway");
  if (output.no_flow) alarms.add("no_flow");
  if (output.sensor_fault) alarms.add("sensor");
  if (output.frost) alarms.add("frost");
  if (output.ten_fault) alarms.add("ten");
  const auto& loop = guard.alarms();
  if (loop.stalled) alarms.add("stalled");
  if (loop.low) alarms.add("pressure_low");
  if (loop.high) alarms.add("pressure_high");
  if (loop.sensor) alarms.add("pressure_sensor");
  if (filter.dirty()) alarms.add("filter");
  if (pressure_count) {
    JsonArray list = doc["ps"].to<JsonArray>();
    for (int k = 0; k < pressure_count; k++) {
      if (isnan(pressures[k].bar)) list.add(nullptr);
      else list.add(roundf(max(pressures[k].bar, 0.0f) * 100) / 100);
    }
  }
  if (!isnan(filter.dp())) doc["dp"] = roundf(filter.dp() * 1000) / 1000;
  if (flow_kind != Flow::none) doc["flowing"] = flowing;
  if (flow_kind == Flow::pulse) doc["flow"] = roundf(liters * 10) / 10;
  JsonArray list = doc["sensors"].to<JsonArray>();
  for (int i = 0; i < sensor_count; i++) {
    JsonObject item = list.add<JsonObject>();
    item["id"] = sensors[i].name;
    if (sensors[i].filter.valid(config.sensor_timeout)) item["t"] = roundf(sensors[i].filter.value() * 10) / 10;
  }
  node.publish(doc);
}
}  // namespace

void setup() {
  Serial.begin(115200);
  store.begin("boiler", false);
  node.begin(GARAGE_MODULE_MARK);
  scanBus();
  pinMode(PIN_FLOW, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(PIN_FLOW), onPulse, FALLING);
  board::watchdog(20);  // управление зависло — перезагрузка
}

void loop() {
  esp_task_wdt_reset();
  node.handleButton();
  if (node.buttonPressed()) display.wake();

  JsonDocument doc;
  if (node.takeConfig(doc)) applyConfig(doc);
  if (node.takeManual(doc)) {
    const uint32_t left = doc["left"] | 0;  // с
    manual.fan = doc["fan"] | -1;
    manual.pump = doc["pump"] | -1;
    manual.ten = doc["ten"] | -1;
    manual_active = left > 0 && (manual.fan >= 0 || manual.pump >= 0 || manual.ten >= 0);
    for (int i = 0; i < boiler::MAX_EXTRA; i++) {
      manual.extra[i] = doc["pump" + String(i + 2)] | -1;
      manual_active |= left > 0 && manual.extra[i] >= 0;
    }
    manual_until = millis() + left * 1000;
  }
  if (manual_active && static_cast<int32_t>(millis() - manual_until) >= 0) manual_active = false;
  if (!manual_active) manual = {};

  static uint32_t last = 0;
  if (millis() - last >= STEP_MS) {
    const float dt = min((millis() - last) / 1000.0f, 5.0f);
    last = millis();
    readSensors(dt);
    float t = 0;
    const bool valid = coolant(t);
    // Первое измерение готово через секунду — не щёлкать реле «отказом датчика».
    if (!valid && millis() < 5000) return;
    boiler::Around around;
    around.inlet = inlet();
    around.coldest = coldest();
    around.dry = dry();
    output = controller.step(config, manual, valid, t, dt, around);
    readLoop(dt);
    publish(valid, t);
    draw(valid, t);
  }
  applyOutputs();
  delay(20);
}
