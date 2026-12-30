#include "one_wire.h"

#include <cassert>
#include <set>
#include <string>
#include <vector>

// Шина с датчиками: на линии — «монтажное И» ответов всех, кто ещё участвует в поиске.
struct Device {
  uint8_t rom[8];
  bool active;
};
std::vector<Device> devices;

struct Line {
  explicit Line(int) {}
  int step = 0, bits = 0;
  uint8_t command = 0;

  bool reset() {
    step = bits = command = 0;
    for (auto& d : devices) d.active = true;
    return !devices.empty();
  }
  static bool at(const Device& d, int n) { return d.rom[n / 8] >> n % 8 & 1; }
  uint8_t read(int count) {
    uint8_t out = 0;
    for (int i = 0; i < count; i++) out |= readOne() << i;
    return out;
  }
  void write(uint8_t value, int count) {
    for (int i = 0; i < count; i++) writeOne(value >> i & 1);
  }
  bool readOne() {
    const int n = step / 3;
    const bool inverse = step++ % 3 == 1;
    bool level = true;
    for (auto& d : devices)
      if (d.active) level &= at(d, n) != inverse;
    return level;
  }
  void writeOne(bool one) {
    if (bits < 8) {
      command |= one << bits++;
      return;
    }
    assert(command == 0xF0);
    const int n = step++ / 3;
    for (auto& d : devices) d.active = d.active && at(d, n) == one;
  }
};
using Bus = OneWireBus<Line>;

std::set<std::string> scan(Bus& bus) {
  std::set<std::string> found;
  uint8_t addr[8];
  bus.reset_search();
  while (bus.search(addr)) {
    assert(Bus::crc8(addr, 7) == addr[7]);
    assert(found.insert(std::string(reinterpret_cast<char*>(addr), 8)).second);  // один раз
    assert(found.size() <= devices.size());
  }
  return found;
}

int main() {
  // пример из Maxim AN27
  const uint8_t sample[] = {0x02, 0x1C, 0xB8, 0x01, 0x00, 0x00, 0x00};
  assert(Bus::crc8(sample, 7) == 0xA2);

  Bus bus(1);
  assert(scan(bus).empty());
  uint32_t seed = 1;
  for (int count = 1; count <= 8; count++) {
    for (int round = 0; round < 200; round++) {
      devices.clear();
      std::set<std::string> expected;
      while (static_cast<int>(expected.size()) < count) {
        Device d{{0x28}, true};
        for (int i = 1; i < 7; i++) {
          seed = seed * 1103515245 + 12345;
          d.rom[i] = round % 2 ? seed >> 16 : (seed >> 16) & 1;  // и почти одинаковые адреса
        }
        d.rom[7] = Bus::crc8(d.rom, 7);
        if (expected.insert(std::string(reinterpret_cast<char*>(d.rom), 8)).second) devices.push_back(d);
      }
      assert(scan(bus) == expected);
      assert(scan(bus) == expected);  // и повторно
    }
  }
}
