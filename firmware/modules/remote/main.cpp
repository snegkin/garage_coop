// Модуль «Пульт» — ИК-пульт для кондиционера, телевизора и любой техники с
// ИК-приёмником и Bluetooth-пульт для телевизора или приставки. Выводы — pins.h.
// Коды кнопок хранит сайт: модуль записывает их с родного пульта и передаёт
// по команде. Сам, без команды, ничего не нажимает.
#include <GarageNode.h>
#include <Screen.h>

#include "bluetooth.h"
#include "infrared.h"
#include "pins.h"

GARAGE_MODULE("remote", "1.0.0")

namespace {
constexpr uint32_t LEARN_MS = 20000, PAIRING_MS = 120000;

GarageNode node;
IrSender sender(PIN_IR_LED);
IrReceiver receiver(PIN_IR_RECEIVER);
BluetoothRemote bluetooth;
Screen display;
std::string pressed;  // последняя кнопка — для экрана
uint32_t carrier_hz = 38000;
String bluetooth_name;

struct {
  uint32_t id = 0, since = 0;  // id — команда сайта, 0 — не записываем
  bool noisy = false;          // что-то слышно, но не пульт
} learning;

void learned(const char* error, const String& code = "") {
  receiver.stop();
  node.finishCommand(learning.id, error, code);
  learning.id = 0;
}

void learn() {
  if (!learning.id) return;
  ir_code::Pulses pulses;
  if (receiver.take(pulses)) {
    const std::string code = ir_code::encode(pulses);
    if (!code.empty()) {
      learned("", code.c_str());
      return;
    }
    learning.noisy = learning.noisy || pulses.size() >= ir_code::MIN_PULSES;
    receiver.start();
  }
  if (millis() - learning.since > LEARN_MS) learned(learning.noisy ? "noise" : "timeout");
}

void run(JsonDocument& command) {
  if (learning.id) learned("cancelled");  // свою же посылку записывать незачем
  const uint32_t id = command["id"] | 0;
  const String op = command["op"] | "";
  const char* error = "";
  display.wake();
  if (op == "learn") {
    learning.id = id;
    learning.since = millis();
    learning.noisy = false;
    receiver.start();
    return;
  }
  if (op == "ir" || op == "key") pressed = command["name"] | "";
  if (op == "ir") {
    const ir_code::Pulses pulses = ir_code::decode(command["code"] | "");
    if (pulses.empty() || !sender.send(pulses, carrier_hz)) error = "code";
    delay(60);  // следующую посылку техника должна отличить от этой
  } else if (!bluetooth.started()) {
    error = "ble_off";
  } else if (op == "key") {
    const int page = command["page"] | 0, usage = command["usage"] | 0;
    if (!bluetooth.press(page, usage)) error = "ble";
  } else if (op == "pair") {
    bluetooth.openPairing(PAIRING_MS);
  } else if (op == "forget") {
    bluetooth.forget();
  }
  node.finishCommand(id, error);
}

void applyConfig(JsonDocument& doc) {
  display.configure(doc["display"] | "none", doc["display_off"] | 0, doc["display_flip"] | false);
  const int khz = String(doc["carrier"] | "38").toInt();
  carrier_hz = constrain(khz, 30, 60) * 1000;
  const bool on = BluetoothRemote::SUPPORTED && (doc["bluetooth"] | false);
  String name = doc["ble_name"] | "";
  if (name.isEmpty()) name = "Garage remote";
  if (bluetooth.started() && (!on || name != bluetooth_name)) {  // настройки уже в памяти модуля
    delay(100);
    ESP.restart();
  }
  if (!on || bluetooth.started()) return;
  bluetooth_name = name;
  bluetooth.begin(name);
}

void draw() {
  screen::Page page;
  page.title = "Пульт";
  page.online = node.online();
  if (node.portalOpen()) {
    page.lines = {"Настройка: сеть", node.portalName().c_str(), "пароль garage-setup"};
  } else if (learning.id) {
    page.lines = {"Нажмите кнопку", "на родном пульте"};
  } else if (bluetooth.pairingLeft()) {
    page.lines = {"Bluetooth: ищите", bluetooth_name.c_str(), std::to_string(bluetooth.pairingLeft()) + " с"};
  } else {
    page.lines = {pressed.empty() ? "Готов" : pressed};
    if (bluetooth.started()) page.lines.push_back(bluetooth.connected() ? "Bluetooth: на связи" : "Bluetooth: нет связи");
  }
  display.show(page);
}

void publish() {
  JsonDocument doc;
  doc["alarms"].to<JsonArray>();
  doc["learning"] = learning.id;
  if (BluetoothRemote::SUPPORTED) {
    JsonObject ble = doc["ble"].to<JsonObject>();
    ble["on"] = bluetooth.started();
    ble["paired"] = bluetooth.paired();
    ble["connected"] = bluetooth.connected();
    ble["pairing"] = bluetooth.pairingLeft();
  }
  node.publish(doc);
}
}  // namespace

void setup() {
  pinMode(PIN_IR_LED, OUTPUT);
  digitalWrite(PIN_IR_LED, LOW);  // светодиод рассчитан на короткие посылки, а не на постоянный ток
  pinMode(PIN_IR_RECEIVER, INPUT_PULLUP);
  Serial.begin(115200);
  node.begin(GARAGE_MODULE_MARK);
  board::watchdog(60);
}

void loop() {
  esp_task_wdt_reset();
  node.handleButton();
  if (node.buttonPressed()) display.wake();
  JsonDocument config, command;
  if (node.takeConfig(config)) applyConfig(config);
  bluetooth.step();
  if (node.takeCommand(command)) {
    run(command);
    publish();
  }
  learn();
  static uint32_t last = 0;
  if (!last || millis() - last >= 500) {
    last = millis() | 1;
    publish();
    draw();
  }
  delay(5);
}
