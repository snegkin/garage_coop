// Код кнопки ИК-пульта: длительности импульсов и пауз по очереди, начиная с
// импульса, мкс. Протокол не разбирается — так повторяется любой пульт, в том
// числе кондиционера, где одна посылка несёт все настройки сразу.
//
// Текстом: «480,560,1690,4500:3010…» — встретившиеся длительности и номер
// каждой по порядку (0–9, a–f). Тот же вид проверяет сайт, app/module_remote.py.
#pragma once
#include <algorithm>
#include <cstdint>
#include <cstdlib>
#include <string>
#include <vector>

namespace ir_code {

constexpr size_t MIN_PULSES = 11, MAX_PULSES = 1200, MAX_LENGTHS = 16;
constexpr uint32_t GAP_US = 15000;   // пауза между посылками, а не внутри
constexpr uint32_t MAX_US = 60000;
constexpr int MAX_COPIES = 3;        // Sony ждёт три одинаковые посылки, больше — кнопку просто держали

using Pulses = std::vector<uint32_t>;

inline bool alike(uint32_t a, uint32_t b) {
  const uint32_t low = std::min(a, b), high = std::max(a, b);
  return high - low <= low / 4 + 60;
}

// Помеха короче 80 мкс — не импульс и не пауза: слить с соседями.
inline Pulses withoutSpikes(const Pulses& raw) {
  Pulses out;
  for (size_t i = 0; i < raw.size(); i++) {
    if (raw[i] >= 80) {
      out.push_back(raw[i]);
    } else if (!out.empty() && i + 1 < raw.size()) {
      out.back() += raw[i] + raw[i + 1];
      i++;
    } else if (out.empty()) {
      i++;  // помеха до посылки — вместе с паузой после неё
    }
  }
  return out;
}

// Кнопку держали: одинаковые посылки подряд сверх MAX_COPIES отбросить.
inline Pulses withoutRepeats(const Pulses& raw) {
  std::vector<Pulses> frames(1);
  for (size_t i = 0; i < raw.size(); i++) {
    frames.back().push_back(raw[i]);
    if (i % 2 && raw[i] >= GAP_US && i + 1 < raw.size()) frames.emplace_back();
  }
  Pulses out;
  int copies = 0;
  for (size_t f = 0; f < frames.size(); f++) {
    bool same = f > 0;
    if (same) {  // паузу после посылки не сравнивать: у последней её нет
      const Pulses &a = frames[f], &b = frames[f - 1];
      const size_t na = (a.size() + 1) / 2 * 2 - 1, nb = (b.size() + 1) / 2 * 2 - 1;
      same = na == nb;
      for (size_t i = 0; same && i < na; i++) same = alike(a[i], b[i]);
    }
    copies = same ? copies + 1 : 1;
    if (copies <= MAX_COPIES) out.insert(out.end(), frames[f].begin(), frames[f].end());
  }
  return out;
}

// Записанное приёмником -> код; пусто — это не посылка пульта.
inline std::string encode(const Pulses& raw) {
  Pulses pulses = withoutRepeats(withoutSpikes(raw));
  if (pulses.size() > MAX_PULSES) pulses.resize(MAX_PULSES);
  if (pulses.size() % 2 == 0 && !pulses.empty()) pulses.pop_back();  // кончается импульсом
  if (pulses.size() < MIN_PULSES) return "";

  // Импульсы и паузы — отдельно: приёмник растягивает первые и укорачивает вторые.
  std::vector<uint32_t> lengths;
  std::vector<int> number(pulses.size());
  for (size_t kind = 0; kind < 2; kind++) {
    std::vector<size_t> order;
    for (size_t i = kind; i < pulses.size(); i += 2) order.push_back(i);
    std::sort(order.begin(), order.end(), [&](size_t a, size_t b) { return pulses[a] < pulses[b]; });
    for (size_t from = 0; from < order.size();) {
      size_t to = from;
      uint64_t sum = 0;
      while (to < order.size() && alike(pulses[order[from]], pulses[order[to]])) sum += pulses[order[to++]];
      for (size_t i = from; i < to; i++) number[order[i]] = static_cast<int>(lengths.size());
      lengths.push_back(std::min<uint32_t>(static_cast<uint32_t>(sum / (to - from)), MAX_US));
      from = to;
    }
  }
  if (lengths.size() > MAX_LENGTHS) return "";  // у пульта их единицы — это засветка
  std::string out;
  for (size_t i = 0; i < lengths.size(); i++) out += (i ? "," : "") + std::to_string(lengths[i]);
  out += ':';
  for (int n : number) out += static_cast<char>(n < 10 ? '0' + n : 'a' + n - 10);
  return out;
}

// Код -> длительности; пусто — код испорчен.
inline Pulses decode(const char* text) {
  Pulses lengths, out;
  while (*text && *text != ':') {
    char* end;
    const unsigned long value = strtoul(text, &end, 10);
    if (end == text || value < 1 || value > MAX_US || lengths.size() >= MAX_LENGTHS) return {};
    lengths.push_back(value);
    if (*end == ',' ? end[1] == ':' : *end != ':') return {};
    text = *end == ',' ? end + 1 : end;
  }
  if (*text++ != ':') return {};
  for (; *text; text++) {
    const int n = *text >= '0' && *text <= '9' ? *text - '0' : *text >= 'a' && *text <= 'f' ? *text - 'a' + 10 : 99;
    if (n >= static_cast<int>(lengths.size()) || out.size() >= MAX_PULSES) return {};
    out.push_back(lengths[n]);
  }
  return out;
}

// Для RMT: пары «длительность + уровень» по 16 бит, младшая первой. Больше
// 32767 мкс в пару не входит — длинная пауза делится.
inline std::vector<uint32_t> symbols(const Pulses& pulses) {
  std::vector<uint16_t> halves;
  for (size_t i = 0; i < pulses.size(); i++) {
    const uint16_t level = i % 2 ? 0 : 0x8000;
    uint32_t left = pulses[i];
    while (left > 32000) {
      halves.push_back(level | 16000);
      left -= 16000;
    }
    halves.push_back(static_cast<uint16_t>(level | left));
  }
  if (halves.size() % 2) halves.push_back(100);  // нулевая длительность — конец передачи
  std::vector<uint32_t> out;
  for (size_t i = 0; i < halves.size(); i += 2) out.push_back(halves[i] | static_cast<uint32_t>(halves[i + 1]) << 16);
  return out;
}

}  // namespace ir_code
