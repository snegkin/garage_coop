// Модуль «Твердотопливный котёл» — WeMos S2 Mini (ESP32-S2).
// Подключение и настройка — firmware/README.md.
#include <GarageNode.h>
#include <OneWire.h>
#include <esp_task_wdt.h>

#include "boiler_logic.h"

GARAGE_MODULE("boiler", "1.0.0")

namespace {
constexpr int PIN_SENSORS = 16;   // шина DS18B20
constexpr int PIN_PUMP = 18;      // реле насоса
constexpr int PIN_PUMP_PWM = 17;  // ШИМ-вход насоса
constexpr int PIN_FAN[boiler::MAX_SPEEDS] = {33, 35, 37, 39, 40};  // реле скоростей
constexpr int PWM_CHANNEL = 0;
constexpr uint32_t STEP_MS = 1000;
constexpr uint32_t FAN_DEAD_MS = 400;  // пауза «всё отключено» между обмотками
constexpr int MAX_SENSORS = 6;

GarageNode node;
OneWire bus(PIN_SENSORS);
boiler::Config config;
boiler::Manual manual;
boiler::Controller controller;
boiler::Output output;
bool relay_active_low = true, pump_nc = false, pwm_inverted = false;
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
String supply_name;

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
  if (wanted != applied && millis() - off_at >= FAN_DEAD_MS) applied = wanted;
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
  ledcSetup(PWM_CHANNEL, 1000, 10);
  ledcAttachPin(PIN_PUMP_PWM, PWM_CHANNEL);
}

void applyOutputs() {
  if (!outputs_ready) return;
  setFan(output.fan);
  // pump_nc — насос через нормально замкнутый контакт: без питания модуля он крутится.
  relay(PIN_PUMP, output.pump_on != pump_nc);
  const float pct = config.pump_mode == boiler::PUMP_PID_PWM ? output.pump_pct : (output.pump_on ? 100 : 0);
  ledcWrite(PWM_CHANNEL, static_cast<uint32_t>((pwm_inverted ? 100 - pct : pct) * 1023 / 100));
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
    lost |= !sensors[i].filter.valid();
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
// из найденных, и отказ любого считается отказом: пропавшим мог быть как раз
// датчик подачи.
bool coolant(float& t) {
  bool found = false;
  for (int i = 0; i < sensor_count; i++) {
    if (supply_name.length() && supply_name != sensors[i].name) continue;
    if (!sensors[i].filter.valid()) return false;
    if (!found || sensors[i].filter.value() > t) {
      t = sensors[i].filter.value();
      found = true;
    }
  }
  return found;
}

void applyConfig(JsonDocument& doc) {
  boiler::Config c;
  c.speeds = doc["speeds"] | c.speeds;
  for (int i = 0; i < boiler::MAX_SPEEDS; i++)
    c.stage_on[i] = doc["stage" + String(i + 1) + "_on"] | c.stage_on[i];
  c.fan_hyst = doc["fan_hyst"] | c.fan_hyst;
  c.pump_mode = doc["pump_mode"] | c.pump_mode;
  c.pump_target = doc["pump_target"] | c.pump_target;
  c.pump_hyst = doc["pump_hyst"] | c.pump_hyst;
  c.kp = doc["kp"] | c.kp;
  c.ki = doc["ki"] | c.ki;
  c.kd = doc["kd"] | c.kd;
  c.pump_window = doc["pump_window"] | c.pump_window;
  c.pump_min_fan = doc["pump_min_fan"] | c.pump_min_fan;
  c.overheat = doc["overheat"] | c.overheat;
  c.frost = doc["frost"] | c.frost;
  c.fail_stage = doc["fail_stage"] | c.fail_stage;
  boiler::sanitize(c);
  config = c;
  supply_name = doc["sensor_supply"] | "";
  relay_active_low = doc["relay_active_low"] | true;
  pump_nc = doc["pump_nc"] | false;
  pwm_inverted = doc["pwm_inverted"] | false;
  if (!outputs_ready) enableOutputs();
}

void publish(bool valid, float t) {
  JsonDocument doc;
  if (valid) doc["t"] = roundf(t * 10) / 10;
  doc["fan"] = output.fan;
  doc["pump_pct"] = lroundf(output.pump_pct);
  doc["pump_on"] = output.pump_on;
  if (manual_active) {
    doc["manual"]["fan"] = manual.fan;
    doc["manual"]["pump"] = manual.pump;
  }
  JsonArray alarms = doc["alarms"].to<JsonArray>();
  if (output.overheat) alarms.add("overheat");
  if (output.sensor_fault) alarms.add("sensor");
  if (output.frost) alarms.add("frost");
  JsonArray list = doc["sensors"].to<JsonArray>();
  for (int i = 0; i < sensor_count; i++) {
    JsonObject item = list.add<JsonObject>();
    item["id"] = sensors[i].name;
    if (sensors[i].filter.valid()) item["t"] = roundf(sensors[i].filter.value() * 10) / 10;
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
    output = controller.step(config, manual, valid, t, dt);
    publish(valid, t);
  }
  applyOutputs();
  delay(20);
}
