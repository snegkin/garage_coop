// Модуль «Твердотопливный котёл» — WeMos S2 Mini (ESP32-S2).
// Подключение и настройка — firmware/README.md.
#include <GarageNode.h>
#include <OneWire.h>
#include <esp_task_wdt.h>

#include "boiler_logic.h"

GARAGE_MODULE("boiler", "1.1.0")

namespace {
constexpr int PIN_SENSORS = 16;   // шина DS18B20
constexpr int PIN_PUMP = 18;      // реле насоса
constexpr int PIN_FAN[boiler::MAX_SPEEDS] = {33, 35, 37, 39, 40};  // реле скоростей
constexpr uint32_t STEP_MS = 1000;
constexpr int MAX_SENSORS = 6;

GarageNode node;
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
String supply_name, heater_in_name;
String other_names;  // датчики, которым на сайте выбрано другое место, через пробел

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

void enableOutputs() {
  outputs_ready = true;
  for (int pin : PIN_FAN) {
    relay(pin, false);  // уровень — раньше режима, чтобы реле не щёлкнуло
    pinMode(pin, OUTPUT);
    relay(pin, false);
  }
  relay(PIN_PUMP, pump_nc);
  pinMode(PIN_PUMP, OUTPUT);
  relay(PIN_PUMP, pump_nc);
}

void applyOutputs() {
  if (!outputs_ready) return;
  setFan(output.fan);
  // pump_nc — насос через нормально замкнутый контакт: без питания модуля он крутится.
  relay(PIN_PUMP, output.pump_on != pump_nc);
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

// Температура теплоносителя. Пока датчик не выбран на сайте — самый горячий
// из тех, кому место не назначено, и отказ любого считается отказом: пропавшим мог быть как раз
// датчик подачи.
bool coolant(float& t) {
  bool found = false;
  for (int i = 0; i < sensor_count; i++) {
    if (supply_name.length() && supply_name != sensors[i].name) continue;
    if (!supply_name.length() && other_names.indexOf(sensors[i].name) >= 0) continue;
    if (!sensors[i].filter.valid(config.sensor_timeout)) return false;
    if (!found || sensors[i].filter.value() > t) {
      t = sensors[i].filter.value();
      found = true;
    }
  }
  return found;
}

float heaterIn() {
  for (int i = 0; i < sensor_count; i++)
    if (heater_in_name == sensors[i].name && sensors[i].filter.valid(config.sensor_timeout))
      return sensors[i].filter.value();
  return NAN;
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
  c.overheat = doc["overheat"] | c.overheat;
  c.frost = doc["frost"] | c.frost;
  c.fail_stage = doc["fail_stage"] | c.fail_stage;
  c.draw_guard = doc["draw_guard"] | c.draw_guard;
  c.draw_drop = doc["draw_drop"] | c.draw_drop;
  c.draw_hold = doc["draw_hold"] | c.draw_hold;
  c.heater_min = doc["heater_min"] | c.heater_min;
  c.flow_from = doc["flow_from"] | c.flow_from;
  c.flow_gap = doc["flow_gap"] | c.flow_gap;
  c.flow_hold = doc["flow_hold"] | c.flow_hold;
  boiler::sanitize(c);
  config = c;
  supply_name = doc["sensor_supply"] | "";
  heater_in_name = doc["sensor_heater_in"] | "";
  other_names = "";
  for (const char* name : {doc["sensor_heater_in"] | "", doc["sensor_return"] | "", doc["sensor_rad_in"] | "",
                           doc["sensor_rad_out"] | "", doc["sensor_room"] | ""})
    other_names += String(name) + " ";
  relay_active_low = doc["relay_active_low"] | true;
  pump_nc = doc["pump_nc"] | false;
  if (!outputs_ready) enableOutputs();
}

void publish(bool valid, float t) {
  JsonDocument doc;
  if (valid) doc["t"] = roundf(t * 10) / 10;
  doc["fan"] = output.fan;
  if (valid) doc["rate"] = roundf(output.rate * 100) / 100;
  doc["pump_on"] = output.pump_on;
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
  node.begin(GARAGE_MODULE_MARK);
  scanBus();
  esp_task_wdt_init(20, true);  // управление зависло — перезагрузка
  esp_task_wdt_add(nullptr);
}

void loop() {
  esp_task_wdt_reset();
  node.handleButton();

  JsonDocument doc;
  if (node.takeConfig(doc)) applyConfig(doc);
  if (node.takeManual(doc)) {
    const uint32_t left = doc["left"] | 0;  // с
    manual.fan = doc["fan"] | -1;
    manual.pump = doc["pump"] | -1;
    manual_active = left > 0 && (manual.fan >= 0 || manual.pump >= 0);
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
    output = controller.step(config, manual, valid, t, dt, heaterIn());
    publish(valid, t);
  }
  applyOutputs();
  delay(20);
}
