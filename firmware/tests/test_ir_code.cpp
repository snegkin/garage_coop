// Коды ИК-пультов: запись, повтор, помехи.
#include <cstdio>

#define word(...) ARDUINO_MACRO
#define bit(b) ARDUINO_MACRO
#define lowByte(w) ARDUINO_MACRO
#define highByte(w) ARDUINO_MACRO
#define sq(x) ARDUINO_MACRO
#include "ir_code.h"

using ir_code::Pulses;
static int failed = 0;
#define CHECK(cond) \
  do { if (!(cond)) { printf("%s:%d: %s\n", __FILE__, __LINE__, #cond); failed++; } } while (0)

// Посылка с заголовком и битами шириной паузы (NEC и почти все кондиционеры).
static Pulses frame(int bits, uint32_t seed, uint32_t gap = 0) {
  Pulses out = {9000, 4500};
  for (int i = 0; i < bits; i++) {
    seed = seed * 1103515245 + 12345;
    out.push_back(560);
    out.push_back(seed >> 16 & 1 ? 1690 : 560);
  }
  out.push_back(560);
  if (gap) out.push_back(gap);
  return out;
}

// Как слышит приёмник: импульсы длиннее, паузы короче, всё немного дрожит.
static Pulses heard(Pulses p) {
  uint32_t r = 7;
  for (size_t i = 0; i < p.size(); i++) {
    r = r * 1103515245 + 12345;
    p[i] = p[i] + (i % 2 ? -50 : 50) + (r >> 16) % 61 - 30;
  }
  return p;
}

static Pulses join(Pulses a, const Pulses& b) {
  a.insert(a.end(), b.begin(), b.end());
  return a;
}

static bool close(const Pulses& a, const Pulses& b, uint32_t by) {
  if (a.size() != b.size()) return false;
  for (size_t i = 0; i < a.size(); i++)
    if ((a[i] > b[i] ? a[i] - b[i] : b[i] - a[i]) > by) return false;
  return true;
}

int main() {
  // Телевизор: 32 бита; повторённое не дальше 90 мкс от настоящего
  const Pulses tv = frame(32, 1);
  const std::string code = ir_code::encode(heard(tv));
  CHECK(code.find(':') < 40 && code.size() < 120);
  CHECK(close(ir_code::decode(code.c_str()), tv, 90));

  // Кондиционер: две разные части по 144 бита через 35 мс (Daikin)
  const Pulses ac = join(frame(144, 2, 35000), frame(144, 3));
  const std::string ac_code = ir_code::encode(heard(ac));
  CHECK(!ac_code.empty() && ac_code.size() < 700);
  CHECK(close(ir_code::decode(ac_code.c_str()), ac, 90));

  // Две одинаковые части кондиционеру нужны обе; удержание кнопки обрезается до трёх посылок
  const Pulses twice = join(frame(56, 4, 20000), frame(56, 4));
  CHECK(ir_code::decode(ir_code::encode(heard(twice)).c_str()).size() == twice.size());
  Pulses held;
  for (int i = 0; i < 7; i++) held = join(held, frame(12, 5, 25000));
  CHECK(ir_code::decode(ir_code::encode(held).c_str()).size() == 27 * 3 + 2);
  CHECK(ir_code::withoutRepeats(join(held, frame(12, 6))).size() == (27 + 1) * 3 + 27);

  // Короткая помеха внутри паузы и перед посылкой
  Pulses noisy = {30, 5000};
  noisy = join(noisy, tv);
  noisy[7] -= 340;
  noisy.insert(noisy.begin() + 8, {40, 300});
  CHECK(close(ir_code::decode(ir_code::encode(noisy).c_str()), tv, 90));

  // Не посылка: мало импульсов, засветка лампой, пустота
  CHECK(ir_code::encode({}).empty() && ir_code::encode({560, 560, 560}).empty());
  Pulses lamp;
  for (uint32_t i = 0; i < 200; i++) lamp.push_back(static_cast<uint32_t>(100 * (1 << i % 9) + i * i));
  CHECK(ir_code::encode(lamp).empty());
  Pulses endless;
  while (endless.size() < 1500) endless = join(endless, frame(200, static_cast<uint32_t>(endless.size() + 1), 20000));
  CHECK(ir_code::decode(ir_code::encode(endless).c_str()).size() <= ir_code::MAX_PULSES);

  // Испорченный код не передаётся
  for (const char* bad : {"", ":", "560", "560:1", "560,:0", "x:0", "0:0", "70000:0", "560:0-", "-5:0"})
    CHECK(ir_code::decode(bad).empty());

  // Для RMT: уровни чередуются, длинная пауза делится, сумма сохраняется, нулей нет
  for (const Pulses& p : {tv, ac, Pulses{560, 60000, 560}}) {
    uint64_t total = 0, wanted = 0;
    for (uint32_t v : p) wanted += v;
    for (uint32_t s : ir_code::symbols(p))
      for (uint32_t half : {s & 0xffff, s >> 16}) {
        CHECK(half & 0x7fff);
        total += half & 0x7fff;
      }
    CHECK(total == wanted + 100 || total == wanted);
    CHECK((ir_code::symbols(p)[0] & 0xffff) == (0x8000 | p[0]));
  }
  if (!failed) printf("ok\n");
  return failed != 0;
}
