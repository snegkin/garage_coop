// Пульт по Bluetooth: модуль виден телевизору или приставке как клавиатура с
// медиакнопками (BLE HID). Устройство одно: новое сопряжение заменяет прежнее.
// Сопрягаться можно, только пока хозяин открыл это с сайта, — иначе к модулю
// подключился бы любой, кто окажется рядом.
#pragma once
#include <Arduino.h>

#if defined(CONFIG_BT_ENABLED)
#include <NimBLEDevice.h>
#include <NimBLEHIDDevice.h>

constexpr uint8_t HID_REPORT_MAP[] = {
    0x05, 0x01, 0x09, 0x06, 0xA1, 0x01, 0x85, 0x01,                          // клавиатура, отчёт 1
    0x05, 0x07, 0x19, 0xE0, 0x29, 0xE7, 0x15, 0x00, 0x25, 0x01, 0x75, 0x01,  // Ctrl, Shift…
    0x95, 0x08, 0x81, 0x02, 0x95, 0x01, 0x75, 0x08, 0x81, 0x01,
    0x95, 0x06, 0x75, 0x08, 0x15, 0x00, 0x25, 0x73, 0x05, 0x07, 0x19, 0x00,  // шесть клавиш
    0x29, 0x73, 0x81, 0x00, 0xC0,
    0x05, 0x0C, 0x09, 0x01, 0xA1, 0x01, 0x85, 0x02,                          // медиакнопки, отчёт 2
    0x15, 0x00, 0x26, 0xFF, 0x03, 0x19, 0x00, 0x2A, 0xFF, 0x03, 0x75, 0x10,
    0x95, 0x01, 0x81, 0x00, 0xC0};

class BluetoothRemote {
 public:
  static constexpr bool SUPPORTED = true;

  void begin(const String& name) {
    NimBLEDevice::init(name.c_str());
    NimBLEDevice::setSecurityAuth(true, false, true);
    NimBLEDevice::setSecurityIOCap(BLE_HS_IO_NO_INPUT_OUTPUT);
    server_ = NimBLEDevice::createServer();
    server_->advertiseOnDisconnect(false);
    static NimBLEHIDDevice hid(server_);
    keyboard_ = hid.getInputReport(1);
    media_ = hid.getInputReport(2);
    hid.setManufacturer("Garage");
    hid.setPnp(0x02, 0xe502, 0xa111, 0x0210);
    hid.setHidInfo(0x00, 0x01);
    hid.setReportMap(const_cast<uint8_t*>(HID_REPORT_MAP), sizeof HID_REPORT_MAP);
    hid.setBatteryLevel(100);
    server_->start();
    NimBLEAdvertising* advertising = NimBLEDevice::getAdvertising();
    advertising->setAppearance(HID_KEYBOARD);
    advertising->addServiceUUID(hid.getHidService()->getUUID());
    advertising->enableScanResponse(true);  // имя в основную посылку не входит
    advertising->setName(name.c_str());
    if (NimBLEDevice::getNumBonds() > 0) {
      owner_ = NimBLEDevice::getBondedAddress(0);
      paired_ = true;
    }
    started_ = true;
  }

  bool started() const { return started_; }
  bool paired() const { return paired_; }
  bool connected() const { return handle_ != NONE; }
  uint32_t pairingLeft() const {  // с
    const int32_t left = static_cast<int32_t>(pairing_until_ - millis());
    return pairing_ && left > 0 ? left / 1000 + 1 : 0;
  }

  void openPairing(uint32_t ms) {
    pairing_ = true;
    pairing_until_ = millis() + ms;
  }

  void forget() {
    pairing_ = paired_ = false;
    disconnectAll();
    NimBLEDevice::deleteAllBonds();
    handle_ = NONE;
  }

  // Из loop(): кто сопряжён, кто подключён, нужно ли быть видимым.
  void step() {
    if (!started_ || millis() - checked_ < 200) return;
    checked_ = millis();
    if (pairing_ && !pairingLeft()) pairing_ = false;
    for (int i = NimBLEDevice::getNumBonds() - 1; i >= 0; i--) {
      const NimBLEAddress address = NimBLEDevice::getBondedAddress(i);
      if (paired_ && address == owner_) continue;
      if (pairing_) {
        const NimBLEAddress previous = owner_;
        const bool replaced = paired_;
        owner_ = address;
        paired_ = true;
        pairing_ = false;
        if (replaced) NimBLEDevice::deleteBond(previous);
      } else {
        NimBLEDevice::deleteBond(address);
      }
      break;  // номера сдвинулись — остальное в следующий раз
    }
    handle_ = NONE;
    const std::vector<uint16_t> peers = server_->getPeerDevices();
    for (uint16_t peer : peers) {
      const NimBLEConnInfo info = server_->getPeerInfoByHandle(peer);
      if (paired_ && info.isEncrypted() && info.getIdAddress() == owner_) handle_ = peer;
      else if (paired_ && !pairing_ && info.isEncrypted()) server_->disconnect(peer);  // прежнее или чужое
    }
    if (peers.empty() || connected() || pairing_) stranger_since_ = millis();
    if (millis() - stranger_since_ > 20000) {  // подключился, но своим не оказался
      disconnectAll();
      stranger_since_ = millis();
    }
    NimBLEAdvertising* advertising = NimBLEDevice::getAdvertising();
    const bool visible = pairing_ || (paired_ && !connected());
    if (visible && !advertising->isAdvertising()) advertising->start();
    if (!visible && advertising->isAdvertising()) advertising->stop();
  }

  // page — страница кодов HID: 7 — клавиатура, 12 — медиакнопки.
  bool press(uint8_t page, uint16_t usage) {
    if (!connected()) return false;
    if (page == 7) {
      uint8_t report[8] = {0, 0, static_cast<uint8_t>(usage)};
      return click(keyboard_, report, sizeof report);
    }
    uint8_t report[2] = {static_cast<uint8_t>(usage), static_cast<uint8_t>(usage >> 8)};
    return page == 12 && click(media_, report, sizeof report);
  }

 private:
  static constexpr uint16_t NONE = BLE_HS_CONN_HANDLE_NONE;

  bool click(NimBLECharacteristic* report, uint8_t* data, size_t size) {
    if (!report->notify(data, size, handle_)) return false;
    delay(40);
    memset(data, 0, size);
    const bool released = report->notify(data, size, handle_);
    delay(20);
    return released;
  }

  void disconnectAll() {
    for (uint16_t peer : server_->getPeerDevices()) server_->disconnect(peer);
  }

  NimBLEServer* server_ = nullptr;
  NimBLECharacteristic *keyboard_ = nullptr, *media_ = nullptr;
  NimBLEAddress owner_;
  bool started_ = false, paired_ = false, pairing_ = false;
  uint16_t handle_ = NONE;
  uint32_t pairing_until_ = 0, checked_ = 0, stranger_since_ = 0;
};

#else  // у ESP32-S2 Bluetooth нет

class BluetoothRemote {
 public:
  static constexpr bool SUPPORTED = false;
  void begin(const String&) {}
  bool started() const { return false; }
  bool paired() const { return false; }
  bool connected() const { return false; }
  uint32_t pairingLeft() const { return 0; }
  void openPairing(uint32_t) {}
  void forget() {}
  void step() {}
  bool press(uint8_t, uint16_t) { return false; }
};
#endif
