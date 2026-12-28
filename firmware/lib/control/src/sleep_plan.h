// Сон между выходами на связь при питании от батареи. Чистый C++:
// firmware/tests/test_weather.cpp.
#pragma once
#include <cstdint>

namespace sleep_plan {

// Сколько спать, с. Нет связи — всё реже, но не реже раза в час (или своего
// периода): поиск сети сажает батарею быстрее всего.
inline uint32_t seconds(uint32_t every_min, uint32_t fails) {
  const uint32_t cap = every_min > 60 ? every_min : 60;
  uint32_t minutes = every_min << (fails > 4 ? 4 : fails);
  if (minutes > cap) minutes = cap;
  return minutes * 60 + 10;  // запас: narodmon.ru не принимает раньше срока, а часы во сне неточны
}

}  // namespace sleep_plan
