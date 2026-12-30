// Модуль «Погода» — BMP280 или BME280, выводы — pins.h.
// Показания — на сайт кооператива и, по желанию, прямо на narodmon.ru.
// Подключение и настройка — firmware/README.md.
#include <GarageNode.h>
#include <Screen.h>
#include <WiFi.h>
#include <Wire.h>
#include <esp_wifi.h>
#include <time.h>

#include "bme280.h"
#include "narodmon.h"
#include "pins.h"
#include "sleep_plan.h"

GARAGE_MODULE("weather", "1.1.0")

namespace {
// PIN_SDA, PIN_SCL — датчик; PIN_BATTERY — через делитель, до 2,5 В; PIN_WAKE — кнопка, которая будит
constexpr uint32_t MEASURE_MS = 10000;  // чаще датчик греет сам себя
constexpr int MAX_MISSES = 3;           // неудач подряд — датчик пропал
constexpr uint32_t FIRST_SEND_S = 60, RETRY_S = 60, FLAT_SLEEP_S = 3600;

GarageNode node;
Screen display;
bme280::Calibration calibration;
bme280::Reading reading;       // уже с поправками; NAN — показаний нет
uint8_t address = 0;           // 0 — датчик не найден
bool has_humidity = false;
int misses = MAX_MISSES;
float t_zero = 0, h_zero = 0, p_zero = 0;

struct {
  bool on = false, commands = false, tried = false;  // tried — уже отправляли после пробуждения
  String name;
  uint32_t every_s = 600;
} nm;
uint32_t reboot_at = 0;

// Переживает сон, но не отключение питания и не перезагрузку.
RTC_DATA_ATTR struct {
  uint32_t fails;              // пробуждений подряд без связи с сайтом
  uint32_t nm_next, nm_at;     // narodmon: когда отправлять и когда был последний ответ, с по часам модуля
  uint32_t nm_interval;        // по команде narodmon, с; 0 — как в настройках
  uint32_t config_rev;         // настройки, при которых пришла команда
  uint32_t commands;
  bool flat;                   // батарея разряжена: спать, не включая Wi-Fi
  float ratio, zero, resume;   // делитель, поправка и напряжение, с которого работать снова
  char result[10], text[64], command[64];  // ok, interval, error, net; что ответил сервер; последняя команда
} kept;

struct {
  bool on = false;             // спать между выходами на связь
  uint32_t every_min = 15;
  bool measure = false;
  float low = 0, stop = 0, volts = NAN;
  float rest_mv = 0;           // на выводе до включения Wi-Fi: во время передачи напряжение проседает
  bool is_low = false, is_flat = false;
} battery;

// Идут и во сне; отсчёт — от включения питания.
uint32_t clockNow() { return static_cast<uint32_t>(time(nullptr)); }

template <size_t N>
void keep(char (&to)[N], const char* from) { strlcpy(to, from, N); }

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
  keep(kept.command, (name + (value.empty() ? "" : "=" + value)).c_str());
  kept.commands++;
  if (!nm.commands) return;
  if (name == "interval") {
    const int seconds = narodmon::intervalOf(value);
    if (seconds) kept.nm_interval = seconds;  // до перезагрузки или новых настроек с сайта
  } else if (name == "reboot" && value == "1" && !battery.on) {  // после сна модуль и так запускается заново
    reboot_at = (millis() + 30000) | 1;  // успеть сообщить сайту
  }
}

// Запас: часы модуля и сервера идут не вровень.
uint32_t sendEvery() { return (kept.nm_interval ? kept.nm_interval : nm.every_s) + 5; }

void sendNarodmon() {
  nm.tried = true;
  kept.nm_next = clockNow() + RETRY_S;
  WiFiClient client;
  std::string raw;
  if (client.connect(narodmon::HOST, narodmon::PORT, 10000)) {
    const std::string body = narodmon::packet(node.uid().c_str(), nm.name.c_str(), reading.t, reading.h, reading.p);
    client.write(reinterpret_cast<const uint8_t*>(body.data()), body.size());
    kept.nm_next = clockNow() + sendEvery();  // принято или нет — раньше срока не повторять
    const uint32_t started = millis();
    while (millis() - started < 10000 && raw.size() < 200 && raw.find('\n') == std::string::npos) {
      if (client.available()) raw += static_cast<char>(client.read());
      else if (!client.connected()) break;
      else delay(10);
    }
    client.stop();
  }
  kept.nm_at = clockNow();
  if (raw.empty()) {
    keep(kept.result, "net");
    keep(kept.text, "");
    return;
  }
  const narodmon::Reply reply = narodmon::parse(raw);
  keep(kept.result, reply.kind == narodmon::Reply::ok ? "ok" : reply.kind == narodmon::Reply::interval ? "interval" : "error");
  keep(kept.text, reply.text.c_str());
  for (const auto& command : reply.commands) runCommand(command.first, command.second);
  kept.nm_next = clockNow() + sendEvery();
}

float batteryPin() {
  uint32_t mv = 0;
  for (int i = 0; i < 32; i++) mv += analogReadMilliVolts(PIN_BATTERY);
  return mv / 32.0f;
}

void readBattery() {
  battery.volts = NAN;
  battery.is_low = battery.is_flat = false;
  if (!battery.measure) return;
  battery.volts = max((battery.on ? battery.rest_mv : batteryPin()) / 1000 * kept.ratio + kept.zero, 0.0f);
  battery.is_low = battery.volts < battery.low;
  // Меньше 2 В плата не работала бы: это не разряд, а неподключённый делитель.
  battery.is_flat = battery.on && battery.volts > 2 && battery.volts < battery.stop;
}

// Кнопка будит сразу: короткое нажатие — измерить и отправить, 5 секунд — настройка.
void deepSleep(uint32_t seconds) { board::deepSleep(PIN_WAKE, seconds); }

void goToSleep() {
  kept.fails = node.settled() ? 0 : kept.fails + 1;
  kept.flat = battery.is_flat;
  board::led(false);
  display.off();
  esp_wifi_stop();
  deepSleep(kept.flat ? FLAT_SLEEP_S : sleep_plan::seconds(battery.every_min, kept.fails));
}

// До включения Wi-Fi: разряженную батарею не трогать, пока не зарядят или не нажмут кнопку.
void checkFlat() {
  battery.rest_mv = batteryPin();
  if (!kept.flat) return;
  kept.flat = false;
  if (esp_sleep_get_wakeup_cause() != ESP_SLEEP_WAKEUP_TIMER) return;
  if (battery.rest_mv / 1000 * kept.ratio + kept.zero >= kept.resume) return;
  kept.flat = true;
  deepSleep(FLAT_SLEEP_S);
}

void applyConfig(JsonDocument& doc) {
  const float t0 = doc["t_zero"] | 0.0f, h0 = doc["h_zero"] | 0.0f, p0 = doc["p_zero"] | 0.0f;
  t_zero = constrain(t0, -20.0f, 20.0f);
  h_zero = constrain(h0, -50.0f, 50.0f);
  p_zero = constrain(p0, -50.0f, 50.0f);
  nm.on = doc["narodmon"] | false;
  if (nm.on && !kept.nm_next) kept.nm_next = max(clockNow() + 5, FIRST_SEND_S);
  nm.commands = doc["nm_commands"] | false;
  nm.name = doc["nm_name"] | "";
  const int minutes = doc["nm_every"] | 10;
  nm.every_s = constrain(minutes, 5, 60) * 60;
  if (kept.config_rev != node.configRev()) kept.nm_interval = 0;
  kept.config_rev = node.configRev();
  if (!nm.on) {
    kept.nm_next = 0;
    keep(kept.result, "");
  }
  battery.on = doc["sleep"] | false;
  const int every = doc["sleep_every"] | 15;
  battery.every_min = constrain(every, 5, 120);
  battery.measure = strcmp(doc["battery"] | "none", "none") != 0;
  battery.low = doc["battery_low"] | 0.0f;
  battery.stop = doc["battery_stop"] | 0.0f;
  const float top = doc["battery_top"] | 220.0f, bottom = doc["battery_bottom"] | 220.0f;
  kept.ratio = 1 + max(top, 0.0f) / max(bottom, 1.0f);
  kept.zero = doc["battery_zero"] | 0.0f;
  kept.resume = battery.stop * 1.05f;
  display.configure(battery.on ? "none" : doc["display"] | "none", doc["display_off"] | 0, doc["display_flip"] | false);
  readBattery();
}

void draw() {
  screen::Page page;
  page.title = "Погода";
  page.online = node.online();
  if (node.portalOpen()) {
    page.lines = {"Настройка: сеть", node.portalName().c_str(), "пароль garage-setup"};
  } else if (isnan(reading.t)) {
    page.lines = {"Датчик не отвечает"};
    page.alarms = 1;
  } else {
    page.big = screen::number(reading.t, 1, "°");
    std::string more = isnan(reading.h) ? "" : screen::number(reading.h, 0, "%  ");
    if (!isnan(reading.p)) more += screen::number(reading.p / narodmon::MMHG, 0, " мм рт.ст.");
    page.lines = {more};
    if (battery.is_low) {
      page.lines.insert(page.lines.begin(), "Батарея садится");
      page.alarms = 1;
    }
  }
  display.show(page);
}

void publish() {
  JsonDocument doc;
  if (!isnan(reading.t)) doc["t"] = roundf(reading.t * 10) / 10;
  if (!isnan(reading.p)) doc["p"] = roundf(reading.p * 10) / 10;
  if (!isnan(reading.h)) doc["h"] = roundf(reading.h);
  if (address) doc["chip"] = has_humidity ? "BME280" : "BMP280";
  JsonArray alarms = doc["alarms"].to<JsonArray>();
  if (misses >= MAX_MISSES) alarms.add("sensor");
  if (!isnan(battery.volts)) {
    doc["bat"] = roundf(battery.volts * 100) / 100;
    if (battery.is_flat) alarms.add("battery_off");
    else if (battery.is_low) alarms.add("battery");
  }
  if (battery.on) doc["sleep"] = battery.every_min;
  if (nm.on) {
    JsonObject info = doc["nm"].to<JsonObject>();
    info["every"] = sendEvery() / 60;
    if (kept.result[0]) {
      info["result"] = kept.result;
      info["ago"] = clockNow() - kept.nm_at;
      info["text"] = kept.text;
    }
    info["command"] = kept.command;
    info["commands"] = kept.commands;
  }
  node.publish(doc);
}
}  // namespace

void setup() {
  board::releaseWakePin(PIN_WAKE);
  checkFlat();
  Serial.begin(115200);
  node.begin(GARAGE_MODULE_MARK, PIN_WAKE == board::BUTTON ? -1 : PIN_WAKE);
  board::watchdog(60);  // с запасом на поиск адреса и ответ narodmon
}

void loop() {
  esp_task_wdt_reset();
  node.handleButton();
  if (node.buttonPressed()) display.wake();
  if (reboot_at && static_cast<int32_t>(millis() - reboot_at) >= 0) ESP.restart();

  JsonDocument doc;
  bool changed = false;
  if (node.takeConfig(doc)) {
    applyConfig(doc);
    publish();  // подтверждение настроек уйдёт уже с новым режимом сна
    changed = true;
  }
  static uint32_t last = 0;
  if (!last || changed || misses || millis() - last >= MEASURE_MS) {
    if (!last || millis() - last >= 1000) {
      last = millis() | 1;
      updateReading();
      readBattery();
      publish();
    }
  }
  // Перед сном — не больше одной попытки: не вышло, повтор после пробуждения.
  if (nm.on && WiFi.status() == WL_CONNECTED && !isnan(reading.t) && !(battery.on && nm.tried) &&
      static_cast<int32_t>(clockNow() - kept.nm_next) >= 0) {
    sendNarodmon();
    publish();
  }
  if (battery.on && !reboot_at && !node.buttonPressed() && node.readyToSleep()) goToSleep();
  static uint32_t drawn = 0;
  if (millis() - drawn >= 1000) {
    drawn = millis();
    draw();
  }
  delay(20);
}
