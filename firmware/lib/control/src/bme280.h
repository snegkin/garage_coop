// Расчёт показаний BMP280 и BME280 по калибровке из датчика — формулы Bosch
// (BST-BME280-DS002, 4.2.3 и 8.1). Чистый C++: firmware/tests/test_weather.cpp.
#pragma once
#include <cmath>
#include <cstdint>

namespace bme280 {

struct Reading {
  float t = NAN;  // °C
  float p = NAN;  // гПа
  float h = NAN;  // %, у BMP280 нет
};

struct Calibration {
  uint16_t t1 = 0, p1 = 0;
  int16_t t2 = 0, t3 = 0, p2 = 0, p3 = 0, p4 = 0, p5 = 0, p6 = 0, p7 = 0, p8 = 0, p9 = 0;
  uint8_t h1 = 0, h3 = 0;
  int16_t h2 = 0, h4 = 0, h5 = 0;
  int8_t h6 = 0;

  // main — 24 байта с 0x88
  void parse(const uint8_t* main) {
    auto word = [&](int i) { return static_cast<uint16_t>(main[i] | main[i + 1] << 8); };
    t1 = word(0);
    t2 = word(2);
    t3 = word(4);
    p1 = word(6);
    int16_t* p[] = {&p2, &p3, &p4, &p5, &p6, &p7, &p8, &p9};
    for (int i = 0; i < 8; i++) *p[i] = word(8 + i * 2);
  }
  // first — 0xA1, rest — 7 байт с 0xE1; только BME280
  void parseHumidity(uint8_t first, const uint8_t* rest) {
    h1 = first;
    h2 = static_cast<int16_t>(rest[0] | rest[1] << 8);
    h3 = rest[2];
    h4 = static_cast<int16_t>(static_cast<int8_t>(rest[3]) * 16 + (rest[4] & 0x0F));
    h5 = static_cast<int16_t>(static_cast<int8_t>(rest[5]) * 16 + (rest[4] >> 4));
    h6 = static_cast<int8_t>(rest[6]);
  }
  // Линия без датчика читается одними нулями или единицами.
  bool valid() const { return t1 != 0 && t1 != 0xFFFF && p1 != 0 && p1 != 0xFFFF; }
};

// data — 8 байт с 0xF7: давление, температура, влажность
inline Reading compute(const Calibration& c, const uint8_t* data, bool has_humidity) {
  Reading r;
  const int32_t raw_p = data[0] << 12 | data[1] << 4 | data[2] >> 4;
  const int32_t raw_t = data[3] << 12 | data[4] << 4 | data[5] >> 4;
  const int32_t raw_h = data[6] << 8 | data[7];
  if (raw_t == 0x80000 || raw_p == 0x80000) return r;  // измерения не было
  const double a = raw_t / 16384.0 - c.t1 / 1024.0, b = raw_t / 131072.0 - c.t1 / 8192.0;
  const double fine = a * c.t2 + b * b * c.t3;
  const double t = fine / 5120.0;
  if (t < -45 || t > 90) return r;
  r.t = t;

  double v1 = fine / 2.0 - 64000.0;
  double v2 = v1 * v1 * c.p6 / 32768.0;
  v2 = (v2 + v1 * c.p5 * 2.0) / 4.0 + c.p4 * 65536.0;
  v1 = (c.p3 * v1 * v1 / 524288.0 + c.p2 * v1) / 524288.0;
  v1 = (1.0 + v1 / 32768.0) * c.p1;
  if (v1 > 0) {
    double p = (1048576.0 - raw_p - v2 / 4096.0) * 6250.0 / v1;
    p += (c.p9 * p * p / 2147483648.0 + p * c.p8 / 32768.0 + c.p7) / 16.0;
    if (p >= 30000 && p <= 110000) r.p = p / 100;
  }

  if (has_humidity && raw_h != 0x8000) {
    double h = fine - 76800.0;
    h = (raw_h - (c.h4 * 64.0 + c.h5 / 16384.0 * h)) *
        (c.h2 / 65536.0 * (1.0 + c.h6 / 67108864.0 * h * (1.0 + c.h3 / 67108864.0 * h)));
    h *= 1.0 - c.h1 * h / 524288.0;
    r.h = h < 0 ? 0 : h > 100 ? 100 : h;
  }
  return r;
}

}  // namespace bme280
