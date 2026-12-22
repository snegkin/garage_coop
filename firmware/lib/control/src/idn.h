// Адрес сайта, как его пишет человек, -> имя узла для HTTPS: «https://Пример.РФ/»
// -> xn--e1afmkfd.xn--p1ai. Кодирование — RFC 3492. Без Arduino.
#pragma once
#include <cstdint>
#include <string>
#include <vector>

namespace idn {

// UTF-8 -> символы, латиница и кириллица — в нижнем регистре. false — не UTF-8.
inline bool decodeUtf8(const std::string& in, std::vector<uint32_t>& out) {
  for (size_t i = 0; i < in.size();) {
    const uint8_t b = in[i++];
    int more = b < 0x80 ? 0 : (b & 0xE0) == 0xC0 ? 1 : (b & 0xF0) == 0xE0 ? 2 : (b & 0xF8) == 0xF0 ? 3 : -1;
    if (more < 0) return false;
    uint32_t c = more ? b & (0x3F >> more) : b;
    for (; more > 0; more--) {
      if (i >= in.size() || (in[i] & 0xC0) != 0x80) return false;
      c = c << 6 | (in[i++] & 0x3F);
    }
    if ((c >= 'A' && c <= 'Z') || (c >= 0x410 && c <= 0x42F)) c += 0x20;  // А–Я
    else if (c >= 0x400 && c <= 0x40F) c += 0x50;                         // Ё и соседи
    // «й» и «ё», набранные как буква и отдельный значок (бывает при вставке с Mac)
    if (c == 0x306 && !out.empty() && out.back() == 0x438) out.back() = 0x439;
    else if (c == 0x308 && !out.empty() && out.back() == 0x435) out.back() = 0x451;
    else out.push_back(c);
  }
  return true;
}

inline std::string punycode(const std::vector<uint32_t>& label) {
  std::string out;
  for (uint32_t c : label)
    if (c < 0x80) out += static_cast<char>(c);
  const uint32_t basic = out.size();
  uint32_t done = basic;
  if (basic) out += '-';
  uint32_t n = 128, delta = 0, bias = 72;
  while (done < label.size()) {
    uint32_t next = UINT32_MAX;
    for (uint32_t c : label)
      if (c >= n && c < next) next = c;
    delta += (next - n) * (done + 1);
    n = next;
    for (uint32_t c : label) {
      if (c < n) delta++;
      if (c != n) continue;
      uint32_t q = delta;
      for (uint32_t k = 36;; k += 36) {
        const uint32_t t = k <= bias ? 1 : k >= bias + 26 ? 26 : k - bias;
        const uint32_t digit = q < t ? q : t + (q - t) % (36 - t);
        out += static_cast<char>(digit < 26 ? 'a' + digit : '0' + digit - 26);
        if (q < t) break;
        q = (q - t) / (36 - t);
      }
      delta = done == basic ? delta / 700 : delta / 2;
      delta += delta / (done + 1);
      uint32_t k = 0;
      for (; delta > 455; k += 36) delta /= 35;
      bias = k + 36 * delta / (delta + 38);
      delta = 0;
      done++;
    }
    delta++;
    n++;
  }
  return "xn--" + out;
}

// Пустая строка — это не адрес сайта.
inline std::string host(std::string text) {
  const size_t scheme = text.find("://");
  if (scheme != std::string::npos) text.erase(0, scheme + 3);
  text = text.substr(0, text.find_first_of("/?#"));
  const char* spaces = " \t\r\n";
  const size_t first = text.find_first_not_of(spaces);
  if (first == std::string::npos) return "";
  text = text.substr(first, text.find_last_not_of(spaces) - first + 1);

  std::vector<uint32_t> chars, label;
  if (!decodeUtf8(text, chars)) return "";
  if (chars.back() == '.') chars.pop_back();
  chars.push_back('.');
  std::string out;
  int labels = 0;
  for (uint32_t c : chars) {
    if (c != '.') {
      const bool ascii = (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '-';
      if (!ascii && !(c >= 0x430 && c <= 0x45F)) return "";
      label.push_back(c);
      continue;
    }
    if (label.empty() || label.front() == '-' || label.back() == '-') return "";
    bool plain = true;
    for (uint32_t x : label) plain &= x < 0x80;
    const std::string part = plain ? std::string(label.begin(), label.end()) : punycode(label);
    if (part.size() > 63) return "";
    if (labels++) out += '.';
    out += part;
    label.clear();
  }
  return labels > 1 && out.size() <= 253 ? out : "";
}

}  // namespace idn
