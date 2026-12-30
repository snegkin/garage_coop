// Погодная станция: расчёт BME280 и обмен с narodmon.ru.
#include <cstdio>

// Макросы Arduino: имя в наших заголовках не должно с ними совпасть.
#define word(...) ARDUINO_MACRO
#define bit(b) ARDUINO_MACRO
#define lowByte(w) ARDUINO_MACRO
#define highByte(w) ARDUINO_MACRO
#define sq(x) ARDUINO_MACRO
#include "bme280.h"
#include "narodmon.h"
#include "sleep_plan.h"

static int failed = 0;
#define CHECK(cond) \
  do { if (!(cond)) { printf("%s:%d: %s\n", __FILE__, __LINE__, #cond); failed++; } } while (0)

static bool near(double a, double b, double d) { return std::fabs(a - b) <= d; }

// Целочисленная формула влажности из документации — для сверки (в 1/1024 %).
static double humidityByDatasheet(const bme280::Calibration& c, int32_t raw, int32_t fine) {
  int32_t v = fine - 76800;
  v = ((((raw << 14) - (static_cast<int32_t>(c.h4) << 20) - (static_cast<int32_t>(c.h5) * v)) + 16384) >> 15) *
      (((((((v * static_cast<int32_t>(c.h6)) >> 10) * (((v * static_cast<int32_t>(c.h3)) >> 11) + 32768)) >> 10) + 2097152) *
        static_cast<int32_t>(c.h2) + 8192) >> 14);
  v -= ((((v >> 15) * (v >> 15)) >> 7) * static_cast<int32_t>(c.h1)) >> 4;
  v = v < 0 ? 0 : v > 419430400 ? 419430400 : v;
  return (v >> 12) / 1024.0;
}

int main() {
  // Калибровка и ответ 25,08 °C, 1006,53 гПа — пример из документации BMP280, 3.12
  const uint16_t words[12] = {27504, 26435, static_cast<uint16_t>(-1000), 36477, static_cast<uint16_t>(-10685), 3024, 2855, 140,
                              static_cast<uint16_t>(-7), 15500, static_cast<uint16_t>(-14600), 6000};
  uint8_t main_[24];
  for (int i = 0; i < 12; i++) {
    main_[i * 2] = words[i] & 0xFF;
    main_[i * 2 + 1] = words[i] >> 8;
  }
  bme280::Calibration c;
  CHECK(!c.valid());
  c.parse(main_);
  CHECK(c.valid() && c.t3 == -1000 && c.p9 == 6000);
  const uint8_t hum[7] = {0x6A, 0x01, 0, 0x13, 0x29, 0x03, 0x1E};
  c.parseHumidity(75, hum);
  CHECK(c.h2 == 362 && c.h4 == 313 && c.h5 == 50 && c.h6 == 30);
  const uint8_t negative[7] = {0, 0, 0, 0xFF, 0x21, 0xFF, 0xFF};
  bme280::Calibration n;
  n.parseHumidity(0, negative);
  CHECK(n.h4 == -15 && n.h5 == -14 && n.h6 == -1);

  const int32_t p = 415148, t = 519888;
  for (int raw_h : {22000, 26000, 30000, 34000}) {
    const uint8_t data[8] = {uint8_t(p >> 12), uint8_t(p >> 4), uint8_t(p << 4), uint8_t(t >> 12), uint8_t(t >> 4), uint8_t(t << 4),
                             uint8_t(raw_h >> 8), uint8_t(raw_h)};
    const auto r = bme280::compute(c, data, true);
    CHECK(near(r.t, 25.08, 0.01));
    CHECK(near(r.p, 1006.53, 0.01));
    CHECK(near(r.h, humidityByDatasheet(c, raw_h, 128422), 0.1));
    CHECK(std::isnan(bme280::compute(c, data, false).h));
  }
  const uint8_t empty[8] = {0x80, 0, 0, 0x80, 0, 0, 0x80, 0};
  CHECK(std::isnan(bme280::compute(c, empty, true).t));

  using namespace narodmon;
  CHECK(packet("a0b1c2d3e4f5", "Гараж", -3.44f, 81.4f, 997.5f) == "#A0B1C2D3E4F5#Гараж\n#T1#-3.4\n#H1#81\n#P1#748.2\n##");
  CHECK(packet("a0b1c2d3e4f5", "", 5, NAN, NAN) == "#A0B1C2D3E4F5\n#T1#5.0\n##");
  CHECK(packet("a0b1c2d3e4f5", "#а\n#T9#1", 5, NAN, NAN) == "#A0B1C2D3E4F5#аT91\n#T1#5.0\n##");
  CHECK(parse("OK\r\n").kind == Reply::ok && parse("#OK").kind == Reply::ok && parse("OK").commands.empty());
  CHECK(parse("INTERVAL 178s < 5m").kind == Reply::interval);
  CHECK(parse("").kind == Reply::error && parse("ERROR \"x\"").text == "ERROR x" && parse("#").kind == Reply::error);
  const auto r = parse("#reboot=1;interval=300\n");
  CHECK(r.kind == Reply::ok && r.commands.size() == 2);
  CHECK(r.commands[0].first == "reboot" && r.commands[0].second == "1" && r.commands[1].first == "interval" && r.commands[1].second == "300");
  CHECK(parse("#a;b;c;d;e;f;g").commands.size() == 5 && parse("#a;b").commands[0].second.empty());
  CHECK(intervalOf("300") == 300 && !intervalOf("299") && !intervalOf("3601") && !intervalOf("") && !intervalOf("600x"));

  CHECK(sleep_plan::seconds(15, 0) == 15 * 60 + 10 && sleep_plan::seconds(15, 1) == 30 * 60 + 10);
  CHECK(sleep_plan::seconds(15, 2) == 3610 && sleep_plan::seconds(15, 1000) == 3610 && sleep_plan::seconds(5, 1000) == 3610);
  CHECK(sleep_plan::seconds(120, 0) == 7210 && sleep_plan::seconds(120, 9) == 7210);
  return failed != 0;
}
