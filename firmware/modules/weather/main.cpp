// Модуль «Погода» — BMP280 или BME280 на WeMos S2 Mini (ESP32-S2).
// Показания — на сайт кооператива и, по желанию, прямо на narodmon.ru.
// Подключение и настройка — firmware/README.md.
#include <GarageNode.h>
#include <WiFi.h>
#include <Wire.h>
#include <esp_task_wdt.h>

#include "bme280.h"
#include "narodmon.h"

GARAGE_MODULE("weather", "1.0.0")

namespace {
constexpr int PIN_SDA = 33, PIN_SCL = 35;
constexpr uint32_t MEASURE_MS = 10000;  // чаще датчик греет сам себя
constexpr int MAX_MISSES = 3;           // неудач подряд — датчик пропал
constexpr uint32_t FIRST_SEND_MS = 60000, RETRY_MS = 60000;

GarageNode node;
bme280::Calibration calibration;
bme280::Reading reading;       // уже с поправками; NAN — показаний нет
uint8_t address = 0;           // 0 — датчик не найден
bool has_humidity = false;
int misses = MAX_MISSES;
float t_zero = 0, h_zero = 0, p_zero = 0;

struct {
  bool on = false, commands = false;
  String name;
  uint32_t every_ms = 600000, next = FIRST_SEND_MS;
  uint32_t at = 0;             // когда был последний ответ
  String result, text;         // ok, interval, error, net — и что ответил сервер
  String command;              // последняя команда
  uint32_t command_count = 0;
} nm;
uint32_t reboot_at = 0;

bool readRegisters(uint8_t reg, uint8_t* out, int count) {
  Wire.beginTransmission(address);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0 || Wire.requestFrom(static_cast<int>(address), count) != count) return false;
  for (int i = 0; i < count; i++) out[i] = Wire.read();
  return true;
}

bool writeRegister(uint8_t reg, uint8_t value) {
  Wire.beginTransmission(address);
  Wire.write(reg);
  Wire.write(value);
  return Wire.endTransmission() == 0;
}

// Адрес 0x76 или 0x77 — зависит от платы датчика.
bool findSensor() {
  Wire.end();  // зависшую шину отпускает только новый запуск
  Wire.begin(PIN_SDA, PIN_SCL, 100000);
  Wire.setTimeOut(50);
  for (uint8_t candidate : {0x76, 0x77}) {
    address = candidate;
    uint8_t id = 0, main[24], first = 0, rest[7];
    if (!readRegisters(0xD0, &id, 1)) continue;
    has_humidity = id == 0x60;
    if (!has_humidity && (id < 0x56 || id > 0x58)) continue;  // 0x55 — BMP180, 0x61 — BME680
    if (!readRegisters(0x88, main, sizeof main)) continue;
    calibration = {};
    calibration.parse(main);
    if (!calibration.valid()) continue;
    if (has_humidity) {
      if (!readRegisters(0xA1, &first, 1) || !readRegisters(0xE1, rest, sizeof rest)) continue;
      calibration.parseHumidity(first, rest);
    }
    if (writeRegister(0xF5, 0)) return true;  // без фильтра: измерение разовое
  }
  address = 0;
  return false;
}

// Одно измерение: так датчик почти не греется.
bool measure(bme280::Reading& out) {
  if (!address && !findSensor()) return false;
  if (has_humidity && !writeRegister(0xF2, 1)) return false;
  if (!writeRegister(0xF4, 1 << 5 | 3 << 2 | 1)) return false;  // температура ×1, давление ×4
  delay(30);
  uint8_t status = 0, data[8] = {};
  if (!readRegisters(0xF3, &status, 1) || status & 0x08) return false;
  if (!readRegisters(0xF7, data, has_humidity ? 8 : 6)) return false;
  out = bme280::compute(calibration, data, has_humidity);
  return !isnan(out.t) && !isnan(out.p);
}

void updateReading() {
  bme280::Reading fresh;
  if (measure(fresh)) {
    misses = 0;
    fresh.t += t_zero;
    fresh.p += p_zero * narodmon::MMHG;
    if (!isnan(fresh.h)) fresh.h = constrain(fresh.h + h_zero, 0.0f, 100.0f);
    reading = fresh;
    return;
  }
  address = 0;
  if (++misses >= MAX_MISSES) {
    misses = MAX_MISSES;
    reading = {};
  }
}

void runCommand(const std::string& name, const std::string& value) {
  nm.command = (name + (value.empty() ? "" : "=" + value)).c_str();
  nm.command_count++;
  if (!nm.commands) return;
  if (name == "interval") {
    const int seconds = narodmon::intervalOf(value);
    if (seconds) nm.every_ms = seconds * 1000;  // до перезагрузки или новых настроек с сайта
  } else if (name == "reboot" && value == "1") {
    reboot_at = (millis() + 30000) | 1;  // успеть сообщить сайту
  }
}

void sendNarodmon() {
  nm.next = millis() + RETRY_MS;
  WiFiClient client;
  std::string raw;
  if (client.connect(narodmon::HOST, narodmon::PORT, 10000)) {
    const std::string body = narodmon::packet(node.uid().c_str(), nm.name.c_str(), reading.t, reading.h, reading.p);
    client.write(reinterpret_cast<const uint8_t*>(body.data()), body.size());
    nm.next = millis() + nm.every_ms;  // принято или нет — раньше срока не повторять
    const uint32_t started = millis();
    while (millis() - started < 10000 && raw.size() < 200 && raw.find('\n') == std::string::npos) {
      if (client.available()) raw += static_cast<char>(client.read());
      else if (!client.connected()) break;
      else delay(10);
    }
    client.stop();
  }
  nm.at = millis();
  if (raw.empty()) {
    nm.result = "net";
    nm.text = "";
    return;
  }
  const narodmon::Reply reply = narodmon::parse(raw);
  nm.result = reply.kind == narodmon::Reply::ok ? "ok" : reply.kind == narodmon::Reply::interval ? "interval" : "error";
  nm.text = reply.text.c_str();
  for (const auto& command : reply.commands) runCommand(command.first, command.second);
  nm.next = millis() + nm.every_ms;
}

void applyConfig(JsonDocument& doc) {
  const float t0 = doc["t_zero"] | 0.0f, h0 = doc["h_zero"] | 0.0f, p0 = doc["p_zero"] | 0.0f;
  t_zero = constrain(t0, -20.0f, 20.0f);
  h_zero = constrain(h0, -50.0f, 50.0f);
  p_zero = constrain(p0, -50.0f, 50.0f);
  const bool on = doc["narodmon"] | false;
  if (on && !nm.on) nm.next = max(static_cast<uint32_t>(millis()) + 5000, FIRST_SEND_MS);
  nm.on = on;
  nm.commands = doc["nm_commands"] | false;
  nm.name = doc["nm_name"] | "";
  const int minutes = doc["nm_every"] | 10;
  // Запас: часы модуля и сервера идут не вровень.
  nm.every_ms = constrain(minutes, 5, 60) * 60000u + 5000;
  if (!nm.on) nm.result = "";
}

void publish() {
  JsonDocument doc;
  if (!isnan(reading.t)) doc["t"] = roundf(reading.t * 10) / 10;
  if (!isnan(reading.p)) doc["p"] = roundf(reading.p * 10) / 10;
  if (!isnan(reading.h)) doc["h"] = roundf(reading.h);
  if (address) doc["chip"] = has_humidity ? "BME280" : "BMP280";
  JsonArray alarms = doc["alarms"].to<JsonArray>();
  if (misses >= MAX_MISSES) alarms.add("sensor");
  if (nm.on) {
    JsonObject info = doc["nm"].to<JsonObject>();
    info["every"] = nm.every_ms / 60000;
    if (nm.result.length()) {
      info["result"] = nm.result;
      info["ago"] = (millis() - nm.at) / 1000;
      info["text"] = nm.text;
    }
    info["command"] = nm.command;
    info["commands"] = nm.command_count;
  }
  node.publish(doc);
}
}  // namespace

void setup() {
  Serial.begin(115200);
  node.begin(GARAGE_MODULE_MARK);
  esp_task_wdt_init(60, true);  // с запасом на поиск адреса и ответ narodmon
  esp_task_wdt_add(nullptr);
}

void loop() {
  esp_task_wdt_reset();
  node.handleButton();
  if (reboot_at && static_cast<int32_t>(millis() - reboot_at) >= 0) ESP.restart();

  JsonDocument doc;
  bool changed = false;
  if (node.takeConfig(doc)) {
    applyConfig(doc);
    changed = true;
  }
  static uint32_t last = 0;
  if (!last || changed || misses || millis() - last >= MEASURE_MS) {
    if (!last || millis() - last >= 1000) {
      last = millis() | 1;
      updateReading();
      publish();
    }
  }
  if (nm.on && WiFi.status() == WL_CONNECTED && !isnan(reading.t) && static_cast<int32_t>(millis() - nm.next) >= 0) {
    sendNarodmon();
    publish();
  }
  delay(20);
}
