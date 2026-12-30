#include "GarageNode.h"

#include <DNSServer.h>
#include <Update.h>
#include <WiFi.h>
#if ESP_ARDUINO_VERSION_MAJOR >= 3
#include <esp_mac.h>
#endif
#include <esp_ota_ops.h>
#include <mbedtls/sha256.h>

#include "idn.h"
#include "root_ca.h"

namespace {
// Arduino 2 (mbedTLS 2) и Arduino 3 (mbedTLS 3): одни и те же функции под разными именами
#if ESP_ARDUINO_VERSION_MAJOR >= 3
constexpr auto sha256_starts = mbedtls_sha256_starts;
constexpr auto sha256_update = mbedtls_sha256_update;
constexpr auto sha256_finish = mbedtls_sha256_finish;
#else
constexpr auto sha256_starts = mbedtls_sha256_starts_ret;
constexpr auto sha256_update = mbedtls_sha256_update_ret;
constexpr auto sha256_finish = mbedtls_sha256_finish_ret;
#endif
constexpr const char* AP_PASSWORD = "garage-setup";
constexpr size_t MAX_NETWORKS = 5;  // app/garage_modules.py: MAX_NETWORKS
constexpr uint32_t ROLLBACK_AFTER_MS = 10 * 60 * 1000;
constexpr uint32_t DEFAULT_POLL_MS = 20000;
constexpr uint32_t PORTAL_TIMEOUT_MS = 15 * 60 * 1000;
constexpr uint32_t PAIR_TIMEOUT_MS = 2 * 60 * 1000;

struct Guard {
  explicit Guard(SemaphoreHandle_t m) : m_(m) { xSemaphoreTake(m_, portMAX_DELAY); }
  ~Guard() { xSemaphoreGive(m_); }
  SemaphoreHandle_t m_;
};

volatile uint8_t wifi_reason = 0;  // почему сорвалось последнее подключение
volatile bool wifi_linked = false;

void onWifi(WiFiEvent_t event, WiFiEventInfo_t info) {
  if (event == ARDUINO_EVENT_WIFI_STA_GOT_IP) wifi_linked = true;
  if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED && info.wifi_sta_disconnected.reason != WIFI_REASON_ASSOC_LEAVE)
    wifi_reason = info.wifi_sta_disconnected.reason;
}

String htmlEscape(const String& text) {
  String out;
  for (char c : text) {
    if (c == '&') out += "&amp;";
    else if (c == '<') out += "&lt;";
    else if (c == '>') out += "&gt;";
    else if (c == '"') out += "&quot;";
    else out += c;
  }
  return out;
}

}  // namespace

// Новая прошивка остаётся «на испытании», пока не свяжется с сайтом, — иначе
// загрузчик вернёт прежнюю (см. task()).
extern "C" bool verifyRollbackLater() { return true; }

void GarageNode::begin(const char* mark, int extra_button) {
  // "GARAGE-MODULE|вид|версия|плата|"
  String text = mark;
  const int a = text.indexOf('|'), b = text.indexOf('|', a + 1), c = text.indexOf('|', b + 1);
  kind_ = text.substring(a + 1, b);
  version_ = text.substring(b + 1, c);
  uint8_t mac[8];  // MAC — 6 байт, у C5 и C6 функции может понадобиться 8
  esp_efuse_mac_get_default(mac);
  char uid[13];
  for (int i = 0; i < 6; i++) snprintf(uid + i * 2, 3, "%02x", mac[i]);
  uid_ = uid;

  board::led(false);
  pinMode(board::BUTTON, INPUT_PULLUP);
  extra_button_ = extra_button;
  if (extra_button_ >= 0) pinMode(extra_button_, INPUT_PULLUP);
  lock_ = xSemaphoreCreateMutex();

  prefs_.begin("node", false);
  loadNetworks();
  host_ = prefs_.getString("host");
  host_typed_ = prefs_.getString("host_typed", host_);
  token_ = prefs_.getString("token");
  code_ = prefs_.getString("code");
  config_ = prefs_.getString("config");
  config_rev_ = prefs_.getUInt("rev", 0);
  config_fresh_ = config_.length() > 0;

  esp_ota_img_states_t image;
  if (esp_ota_get_state_partition(esp_ota_get_running_partition(), &image) == ESP_OK)
    unverified_ = image == ESP_OTA_IMG_PENDING_VERIFY;

  Serial.printf("%s uid=%s host=%s paired=%d\n", mark, uid_.c_str(), host_.c_str(), token_.length() > 0);
  tls_.setCACert(ROOT_CA);
  tls_.setHandshakeTimeout(20);
  WiFi.persistent(false);
  WiFi.setAutoReconnect(true);
  WiFi.onEvent(onWifi);
  xTaskCreate(taskEntry, "garage_node", 12288, this, 1, nullptr);
}

void GarageNode::handleButton() {
  static uint32_t since = 0;
  if (!buttonPressed()) {
    since = 0;
    return;
  }
  if (!since) since = millis() | 1;
  if (millis() - since > 5000) portal_request_ = true;
}

void GarageNode::publish(JsonDocument& state) {
  String text;
  serializeJson(state, text);
  Guard guard(lock_);
  state_ = text;
}

bool GarageNode::takeConfig(JsonDocument& out) {
  Guard guard(lock_);
  if (!config_fresh_) return false;
  config_fresh_ = false;
  return !deserializeJson(out, config_);
}

bool GarageNode::takeManual(JsonDocument& out) {
  Guard guard(lock_);
  if (!manual_fresh_) return false;
  manual_fresh_ = false;
  return !deserializeJson(out, manual_);
}

bool GarageNode::takeCommand(JsonDocument& out) {
  Guard guard(lock_);
  if (commands_.empty()) return false;
  const String text = commands_.front();
  commands_.erase(commands_.begin());
  return !deserializeJson(out, text);
}

void GarageNode::finishCommand(uint32_t id, const char* error, const String& result) {
  Guard guard(lock_);
  JsonObject item = results_.add<JsonObject>();
  item["id"] = id;
  item["error"] = String(error);
  if (result.length()) item["result"] = result;
  command_done_ = id;
  hurry_ = true;
}

void GarageNode::led(uint32_t period_ms) {  // 0 — горит постоянно
  board::led(period_ms == 0 || millis() % period_ms < period_ms / 2);
}

void GarageNode::taskEntry(void* self) { static_cast<GarageNode*>(self)->task(); }

void GarageNode::task() {
  if (networks_.empty() || host_.isEmpty() || (token_.isEmpty() && code_.isEmpty())) portal_request_ = true;
  uint32_t next = 0, portal_closed = 0;
  for (;;) {
    if (portal_request_) {
      portal_request_ = false;
      portal_ = true;
      runPortal();
      portal_ = false;
      activity_ = millis();
      picker_ = NetPicker();
      next = portal_closed = millis();
    }
    patience_ = networks_.size() * NetPicker::RETRY_MS + 15000;
    if (picker_.trial()) activity_ = millis();
    // Привязка не удалась (неверный пароль сети, нет интернета) — снова
    // открыть настройку и сказать почему: по-другому хозяину не узнать.
    if (token_.isEmpty() && !portal_request_ && millis() - portal_closed > PAIR_TIMEOUT_MS) {
      portal_error_ = WiFi.status() == WL_CONNECTED ? "Сеть есть, но сайт не ответил — проверьте адрес сайта и интернет."
                                                    : "Не удалось подключиться к сети — проверьте название и пароль.";
      portal_request_ = true;
      continue;
    }
    // Новая прошивка за 10 минут так и не дошла до сайта — вернуть прежнюю.
    if (unverified_ && millis() > ROLLBACK_AFTER_MS) esp_ota_mark_app_invalid_rollback_and_reboot();

    if (picker_.step(millis(), networks_.size(), WiFi.status() == WL_CONNECTED)) {
      const int refused = picker_.takeFailed();
      if (refused >= 0) activity_ = millis();
      networkFailed(refused);
      connectWifi();
      next = millis();
    }
    if (WiFi.status() != WL_CONNECTED) {
      led(1000);
    } else if (hurry_ || static_cast<int32_t>(millis() - next) >= 0) {
      hurry_ = false;
      if (token_.isEmpty() && !pair()) {
        next = millis() + 15000;
      } else if (token_.length()) {
        next = millis() + sync();
      }
    }
    vTaskDelay(pdMS_TO_TICKS(50));
  }
}

void GarageNode::connectWifi() {
  if (networks_.empty()) return;
  tls_.stop();  // соединение прежней сети
  WiFi.disconnect();
  // Иначе ответ по прежней сети сошёл бы за проверку новой.
  for (int i = 0; i < 30 && WiFi.status() == WL_CONNECTED; i++) vTaskDelay(pdMS_TO_TICKS(100));
  wifi_linked = false;
  wifi_reason = 0;
  const Network& network = networks_[picker_.current()];
  WiFi.mode(WIFI_STA);
  WiFi.setHostname(("garage-" + shortId()).c_str());
  WiFi.begin(network.ssid.c_str(), network.pass.c_str());
}

// ---------------------------------------------------------------------------
// Запомненные сети
// ---------------------------------------------------------------------------

void GarageNode::loadNetworks() {
  JsonDocument saved;
  if (!deserializeJson(saved, prefs_.getString("nets"))) {
    wifi_id_ = saved["id"] | 0u;
    for (JsonObjectConst item : saved["nets"].as<JsonArrayConst>())
      networks_.push_back({item["s"] | "", item["p"] | "", item["e"] | ""});
  } else if (prefs_.getString("ssid").length()) {  // до 1.5.0 сеть была одна
    networks_.push_back({prefs_.getString("ssid"), prefs_.getString("pass"), ""});
  }
}

// Одной записью: отключение питания не оставит название от одной сети, а пароль от другой.
void GarageNode::saveNetworks() {
  JsonDocument saved;
  saved["id"] = wifi_id_;
  JsonArray list = saved["nets"].to<JsonArray>();
  for (const Network& network : networks_) {
    JsonObject item = list.add<JsonObject>();
    item["s"] = network.ssid;
    item["p"] = network.pass;
    item["e"] = network.error;
  }
  String text;
  serializeJson(saved, text);
  if (prefs_.putString("nets", text)) {
    prefs_.remove("ssid");
    prefs_.remove("pass");
  }
}

// Сайт ответил — сеть рабочая: на первое место, без прежних паролей к ней.
void GarageNode::networkReached() {
  const int index = picker_.current();
  Network network = networks_[index];
  const size_t before = networks_.size();
  bool changed = index != 0 || network.error.length();
  network.error = "";
  networks_.erase(networks_.begin() + index);
  for (size_t i = networks_.size(); i-- > 0;)
    if (networks_[i].ssid == network.ssid) networks_.erase(networks_.begin() + i);
  networks_.insert(networks_.begin(), network);
  changed |= networks_.size() != before;
  picker_.reached(millis());
  if (changed) saveNetworks();
}

void GarageNode::networkFailed(int index) {
  if (index < 0 || index >= static_cast<int>(networks_.size())) return;
  const uint8_t reason = wifi_reason;
  const bool password = reason == WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT || reason == WIFI_REASON_HANDSHAKE_TIMEOUT ||
                        reason == WIFI_REASON_AUTH_FAIL || reason == WIFI_REASON_AUTH_EXPIRE ||
                        reason == WIFI_REASON_MIC_FAILURE;
  networks_[index].error = wifi_linked ? "site" : password ? "password" : "wifi";
  saveNetworks();
}

// Приходит только в ответе сайта, то есть рабочая сеть — networks_[0].
void GarageNode::changeNetworks(JsonObjectConst info) {
  const uint32_t id = info["id"] | 0u;
  const String ssid = info["ssid"] | "", pass = info["password"] | "";
  if (!id || id == wifi_id_ || ssid.isEmpty()) return;
  wifi_id_ = id;
  int added = -1;
  if (info["remove"] | false) {
    for (size_t i = networks_.size(); i-- > 1;)  // рабочую не забывать
      if (networks_[i].ssid == ssid) networks_.erase(networks_.begin() + i);
  } else if (networks_[0].ssid != ssid || networks_[0].pass != pass) {
    for (size_t i = networks_.size(); i-- > 1;)
      if (networks_[i].ssid == ssid) networks_.erase(networks_.begin() + i);
    while (networks_.size() >= MAX_NETWORKS) networks_.pop_back();
    networks_.push_back({ssid, pass, ""});
    added = networks_.size() - 1;
  }
  saveNetworks();
  if (added < 0) return;
  // Сеть другого места здесь не видна — только запомнить, связь не рвать.
  bool visible = false;
  const int found = WiFi.scanNetworks();
  for (int i = 0; i < found; i++) visible |= WiFi.SSID(i) == ssid;
  WiFi.scanDelete();
  if (!visible) return;
  picker_.tryNow(added, millis());
  connectWifi();
}

// ---------------------------------------------------------------------------
// Первичная настройка: точка доступа Garage-XXXX и страница на 192.168.4.1
// ---------------------------------------------------------------------------

void GarageNode::handlePortalSave(WebServer& server) {
  String ssid = server.arg("ssid"), typed = server.arg("host"), code = server.arg("code");
  typed.trim();
  const String host = idn::host(typed.c_str()).c_str();
  code.trim();
  code.toUpperCase();
  if (ssid.length() && typed.length() && host.isEmpty()) {
    host_typed_ = typed.substring(0, 200);
    portal_error_ = "Проверьте адрес сайта: нужен только домен, например пример.рф.";
    server.sendHeader("Location", "/");
    server.send(303);
    return;
  }
  if (ssid.isEmpty() || host.isEmpty() || (code.isEmpty() && (token_.isEmpty() || host != host_))) {
    portal_error_ = "Заполните сеть, адрес сайта и код с сайта.";
    server.sendHeader("Location", "/");
    server.send(303);
    return;
  }
  // Пустой пароль при той же сети — оставить прежний.
  Network network{ssid, server.arg("pass"), ""};
  for (size_t i = networks_.size(); i-- > 0;) {
    if (networks_[i].ssid != ssid) continue;
    if (server.arg("pass").isEmpty()) network.pass = networks_[i].pass;
    networks_.erase(networks_.begin() + i);
  }
  if (code.length()) networks_.clear();  // другой гараж — прежние сети ни к чему
  while (networks_.size() >= MAX_NETWORKS) networks_.pop_back();
  networks_.insert(networks_.begin(), network);
  saveNetworks();
  host_ = host;
  host_typed_ = typed.substring(0, 200);
  prefs_.putString("host", host_);
  prefs_.putString("host_typed", host_typed_);
  if (code.length()) {
    code_ = code;
    token_ = "";
    prefs_.putString("code", code_);
    prefs_.remove("token");
  }
  portal_error_ = "";
  server.send(200, "text/html; charset=utf-8",
              "<meta name=viewport content='width=device-width'><h3>Сохранено</h3>"
              "<p>Модуль подключается к сети. Через минуту он появится на странице гаража на сайте. "
              "Если не появился — точка доступа откроется снова и подскажет причину.</p>");
}

void GarageNode::runPortal() {
  WiFi.disconnect();
  WiFi.mode(WIFI_AP_STA);
  const String ap = "Garage-" + shortId();
  WiFi.softAP(ap.c_str(), AP_PASSWORD);
  delay(200);
  const int found = WiFi.scanNetworks();
  String options;
  for (int i = 0; i < found && i < 20; i++) options += "<option value=\"" + htmlEscape(WiFi.SSID(i)) + "\">";
  WiFi.scanDelete();

  DNSServer dns;
  dns.start(53, "*", WiFi.softAPIP());
  WebServer server(80);
  bool saved = false;
  auto page = [&]() {
    String html =
        "<!doctype html><html lang=ru><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        "<title>Модуль гаража</title><style>body{font:16px sans-serif;max-width:26rem;margin:1rem auto;padding:0 1rem}"
        "input{width:100%;box-sizing:border-box;font-size:16px;padding:.5rem;margin:.25rem 0 1rem}"
        "button{font-size:16px;padding:.6rem 1.2rem}.e{color:#b00}</style><h3>Настройка модуля</h3>";
    if (portal_error_.length()) html += "<p class=e>" + htmlEscape(portal_error_) + "</p>";
    html += "<form method=post action=/save>"
            "<label>Сеть Wi-Fi<input name=ssid list=n required value=\"" + htmlEscape(networks_.empty() ? String() : networks_[0].ssid) + "\"></label>"
            "<datalist id=n>" + options + "</datalist>"
            "<label>Пароль сети<input name=pass type=password autocomplete=off></label>"
            "<label>Адрес сайта кооператива<input name=host required value=\"" + htmlEscape(host_typed_) + "\"></label>"
            "<label>Код со страницы гаража<input name=code autocapitalize=characters autocomplete=off></label>"
            "<button>Сохранить</button></form><p><small>" + kind_ + " " + version_ + "</small></p>";
    server.send(200, "text/html; charset=utf-8", html);
  };
  server.on("/save", HTTP_POST, [&]() {
    handlePortalSave(server);
    saved = portal_error_.isEmpty();
  });
  server.onNotFound(page);  // любой адрес — чтобы телефон сам показал страницу
  server.begin();

  // Если модуль уже настроен, а портал открыли случайно, — сам закроется.
  const uint32_t started = millis();
  const bool configured = networks_.size() && token_.length();
  while (!saved && !(configured && millis() - started > PORTAL_TIMEOUT_MS)) {
    dns.processNextRequest();
    server.handleClient();
    led(250);
    vTaskDelay(pdMS_TO_TICKS(5));
  }
  delay(1500);  // дать странице «Сохранено» уйти
  server.stop();
  dns.stop();
  WiFi.softAPdisconnect(true);
  portal_request_ = false;
}

// ---------------------------------------------------------------------------
// Сайт
// ---------------------------------------------------------------------------

int GarageNode::postOnce(const char* path, const String& body, String& reply) {
  http_.setReuse(true);
  http_.setConnectTimeout(10000);
  http_.setTimeout(15000);
  if (!http_.begin(tls_, "https://" + host_ + path)) return -1;
  http_.addHeader("Content-Type", "application/json");
  if (token_.length()) http_.addHeader("Authorization", "Bearer " + token_);
  const int status = http_.POST(body);
  if (status > 0) reply = http_.getString();
  http_.end();
  return status;
}

int GarageNode::post(const char* path, const String& body, String& reply) {
  int status = postOnce(path, body, reply);
  if (status < 0) {  // сервер закрыл простоявшее соединение — ещё раз по новому
    tls_.stop();
    status = postOnce(path, body, reply);
  }
  return status;
}

bool GarageNode::pair() {
  JsonDocument request;
  request["code"] = code_;
  request["uid"] = uid_;
  request["kind"] = kind_;
  request["version"] = version_;
  request["board"] = BOARD_CODE;
  String body, reply;
  serializeJson(request, body);
  const int status = post("/device-api/pair", body, reply);
  JsonDocument answer;
  if (status == 200 && !deserializeJson(answer, reply) && answer["token"].is<const char*>()) {
    token_ = answer["token"].as<const char*>();
    code_ = "";
    prefs_.putString("token", token_);
    prefs_.remove("code");
    // Настройки прежней привязки к другому гаражу не относятся.
    prefs_.remove("config");
    prefs_.remove("rev");
    config_rev_ = 0;
    wifi_id_ = 0;
    {  // у новой привязки свой счёт команд
      Guard guard(lock_);
      command_seen_ = command_done_ = 0;
      commands_.clear();
      results_.clear();
    }
    networkReached();
    saveNetworks();
    return true;
  }
  led(1000);
  if (status == 403 || status == 409) {  // код не подошёл — спросить снова
    portal_error_ = status == 403 ? "Код не подошёл или просрочен — возьмите новый на странице гаража."
                                  : "Этот код выдан для модуля другого вида.";
    code_ = "";
    prefs_.remove("code");
    portal_request_ = true;
  }
  return false;
}

uint32_t GarageNode::sync() {
  settled_ = false;
  JsonDocument wifi;
  wifi["id"] = wifi_id_;
  wifi["ssid"] = networks_[picker_.current()].ssid;
  for (const Network& network : networks_) {
    JsonObject item = wifi["nets"].add<JsonObject>();
    item["ssid"] = network.ssid;
    item["error"] = network.error;
  }
  String body, wifi_text, results;
  serializeJson(wifi, wifi_text);
  uint32_t reported = 0;
  {
    Guard guard(lock_);
    body = "{\"version\":\"" + version_ + "\",\"board\":\"" BOARD_CODE "\",\"uid\":\"" + uid_ + "\",\"config_rev\":" + String(config_rev_) +
           ",\"rssi\":" + String(WiFi.RSSI()) + ",\"ip\":\"" + WiFi.localIP().toString() +
           "\",\"uptime\":" + String(millis() / 1000) + ",\"update_error\":\"" + update_error_ +
           "\",\"wifi\":" + wifi_text + ",\"state\":" + state_;
    if (command_done_) {
      reported = command_done_;
      if (results_.size()) serializeJson(results_, results);
      else results = "[]";
      body += ",\"commands\":{\"done\":" + String(command_done_) + ",\"results\":" + results + "}";
    }
    body += "}";
  }
  String reply;
  const int status = post("/device-api/sync", body, reply);
  if (status > 0) networkReached();  // подлинность сайта проверена сертификатом
  JsonDocument answer;
  if (status == 401) {  // модуль удалили на сайте — работаем по своим настройкам
    settled_ = true;
    led(1000);
    return 10 * 60 * 1000;
  }
  if (status != 200 || deserializeJson(answer, reply)) {
    led(1000);
    return 30000;
  }
  led(0);
  activity_ = millis();
  last_ok_ = millis() | 1;
  update_error_ = "";  // сайт её уже получил
  if (unverified_) {
    esp_ota_mark_app_valid_cancel_rollback();
    unverified_ = false;
  }
  if (answer["config"].is<JsonObject>()) {
    String text;
    serializeJson(answer["config"], text);
    const uint32_t rev = answer["config_rev"] | 0;
    prefs_.putString("config", text);
    prefs_.putUInt("rev", rev);
    Guard guard(lock_);
    config_ = text;
    config_rev_ = rev;
    config_fresh_ = true;
  }
  if (answer["manual"].is<JsonObject>()) {  // в памяти не хранится: после перезагрузки — автоматика
    String text;
    serializeJson(answer["manual"], text);
    Guard guard(lock_);
    manual_ = text;
    manual_fresh_ = true;
  }
  {
    Guard guard(lock_);
    if (reported == command_done_) results_.clear();  // иначе за время обмена выполнена ещё одна — повторить все
    for (JsonObjectConst command : answer["commands"].as<JsonArrayConst>()) {
      const uint32_t id = command["id"] | 0;
      if (id <= command_seen_) continue;  // уже получена, сайт ещё ждёт ответа
      command_seen_ = id;
      String text;
      serializeJson(command, text);
      commands_.push_back(text);
    }
  }
  if (answer["update"].is<JsonObject>()) {
    updating_ = true;
    update(answer["update"]);
    updating_ = false;
    activity_ = millis();
    return 3000;
  }
  if (answer["wifi"].is<JsonObject>()) {
    changeNetworks(answer["wifi"]);
    return 1000;  // сразу сообщить, что выполнено
  }
  if (answer["config"].is<JsonObject>()) return 1000;  // подтвердить, что настройки получены
  settled_ = true;
  const uint32_t poll = answer["poll"] | 0;
  return poll ? constrain(poll, 1u, 600u) * 1000 : DEFAULT_POLL_MS;
}

void GarageNode::update(JsonObjectConst info) {
  const String path = info["path"] | "", expected = info["sha256"] | "";
  const size_t size = info["size"] | 0;
  if (!path.startsWith("/device-api/") || expected.length() != 64 || !size) return;
  if (expected == failed_sha_) {  // тот же образ уже не подошёл — не качать по кругу
    update_error_ = "bad image";
    return;
  }
  http_.setTimeout(15000);
  if (!http_.begin(tls_, "https://" + host_ + path)) return;
  http_.addHeader("Authorization", "Bearer " + token_);
  const int status = http_.GET();
  if (status != 200 || http_.getSize() != static_cast<int>(size)) {
    update_error_ = "download " + String(status);
    http_.end();
    return;
  }
  if (!Update.begin(size)) {
    update_error_ = "begin " + String(Update.getError());
    failed_sha_ = expected;
    http_.end();
    return;
  }
  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  sha256_starts(&sha, 0);
  WiFiClient* stream = http_.getStreamPtr();
  static uint8_t buffer[2048];
  size_t done = 0;
  uint32_t last = millis();
  while (done < size && millis() - last < 20000) {
    const int got = stream->read(buffer, min(sizeof buffer, size - done));
    if (got <= 0) {
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }
    last = millis();
    sha256_update(&sha, buffer, got);
    if (Update.write(buffer, got) != static_cast<size_t>(got)) break;
    done += got;
    led(100);
    vTaskDelay(1);  // не отнимать время у loop()
  }
  uint8_t digest[32];
  sha256_finish(&sha, digest);
  mbedtls_sha256_free(&sha);
  http_.end();
  char actual[65];
  for (int i = 0; i < 32; i++) snprintf(actual + i * 2, 3, "%02x", digest[i]);
  if (done != size) {
    Update.abort();
    update_error_ = "interrupted";
    return;
  }
  if (!expected.equalsIgnoreCase(actual) || !Update.end()) {
    Update.abort();
    update_error_ = "bad image";
    failed_sha_ = expected;
    return;
  }
  delay(200);
  ESP.restart();
}
