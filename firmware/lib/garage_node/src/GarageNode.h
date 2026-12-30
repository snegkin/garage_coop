// Общая часть всех модулей: Wi-Fi, первичная настройка, привязка к гаражу,
// обмен с сайтом, обновление прошивки. Работает в своей задаче и никогда не
// останавливает loop(): модуль управляет оборудованием и без сети — по
// последним настройкам из своей памяти.
//
// Обмен — только исходящий HTTPS (POST /device-api/sync): модулю не нужны
// ни проброс портов, ни доступ из интернета в сеть кооператива.
#pragma once
#include <Arduino.h>
#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <WebServer.h>
#include <WiFiClientSecure.h>

#include <vector>

#include "board.h"
#include "net_picker.h"

// Метка в образе: по ней сайт узнаёт вид модуля, версию и плату загруженной прошивки
// (app/garage_modules.py: parse_image).
#define GARAGE_MODULE(kind, version) \
  extern const char GARAGE_MODULE_MARK[] = "GARAGE-MODULE|" kind "|" version "|" BOARD_CODE "|";

class GarageNode {
 public:
  // mark — GARAGE_MODULE_MARK; extra_button — вывод отдельной кнопки на GND, -1 — нет
  void begin(const char* mark, int extra_button = -1);

  // Всё ниже вызывается из loop().
  void handleButton();                 // кнопка платы: удержание 5 с — режим настройки
  bool buttonPressed() const {
    return digitalRead(board::BUTTON) == LOW || (extra_button_ >= 0 && digitalRead(extra_button_) == LOW);
  }
  void publish(JsonDocument& state);   // состояние для сайта (уйдёт с ближайшим обменом)
  bool takeConfig(JsonDocument& out);  // true — пришли новые настройки (и один раз при старте)
  // Для сна между обменами: всё, что нужно было, сделано — или связи нет слишком долго.
  bool readyToSleep() const {
    return !portal_ && !portal_request_ && !updating_ && !unverified_ && token_.length() && !picker_.trial() &&
           (settled_ || millis() - activity_ > patience_);
  }
  bool online() const { return last_ok_ && millis() - last_ok_ < 90000; }  // сайт отвечает
  bool portalOpen() const { return portal_; }                              // открыта настройка с телефона
  String portalName() const { return "Garage-" + shortId(); }
  bool settled() const { return settled_; }   // обмен с сайтом завершён, передавать больше нечего
  uint32_t configRev() const { return config_rev_; }
  const String& uid() const { return uid_; }  // MAC платы, 12 цифр
  bool takeManual(JsonDocument& out);  // true — пришла новая команда ручного режима
  // Разовые команды (app/module_remote.py) — по порядку, каждая один раз.
  // О выполнении сообщить: сайт ждёт. result — то, что команда добыла.
  bool takeCommand(JsonDocument& out);
  void finishCommand(uint32_t id, const char* error, const String& result = "");

 private:
  static void taskEntry(void* self);
  void task();
  void connectWifi();
  void loadNetworks();
  void saveNetworks();
  void networkReached();
  void networkFailed(int index);
  void changeNetworks(JsonObjectConst info);  // добавить или забыть сеть — команда с сайта
  void runPortal();
  void handlePortalSave(WebServer& server);
  bool pair();
  uint32_t sync();                     // пауза до следующего обмена, мс
  int post(const char* path, const String& body, String& reply);
  int postOnce(const char* path, const String& body, String& reply);
  String shortId() const { return uid_.substring(uid_.length() - 4); }
  void update(JsonObjectConst info);
  void led(uint32_t period_ms);

  // Сети Wi-Fi, первая — последняя рабочая. Одна сеть с двумя паролями
  // бывает: новый прислан раньше, чем его сменили на роутере.
  struct Network {
    String ssid, pass, error;          // error — почему не подошла: password, wifi, site
  };
  std::vector<Network> networks_;
  int extra_button_ = -1;
  uint32_t wifi_id_ = 0;               // последняя выполненная команда сайта
  NetPicker picker_;

  Preferences prefs_;
  WiFiClientSecure tls_;
  HTTPClient http_;                    // общий: соединение держится между обменами, TLS на одноядерных платах — секунды
  SemaphoreHandle_t lock_ = nullptr;
  String kind_, version_, uid_;
  String host_, host_typed_, token_, code_, portal_error_, update_error_, failed_sha_;
  String state_ = "{}", config_, manual_;
  std::vector<String> commands_;       // получены, ещё не выполнены
  JsonDocument results_;               // выполненные, о которых сайт ещё не знает
  uint32_t command_seen_ = 0, command_done_ = 0;
  volatile uint32_t last_ok_ = 0;
  volatile bool hurry_ = false;        // есть что сообщить — не ждать срока обмена
  uint32_t config_rev_ = 0;
  bool config_fresh_ = false, manual_fresh_ = false;
  volatile bool portal_request_ = false, portal_ = false, updating_ = false, settled_ = false;
  volatile uint32_t activity_ = 0, patience_ = 45000;  // мс: последний ответ сайта и сколько ждать следующего
  bool unverified_ = false;            // первая загрузка после обновления
};
