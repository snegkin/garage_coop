// Пакет и ответы narodmon.ru, порт TCP 8283. Чистый C++ — проверяется на
// компьютере: firmware/tests/test_weather.cpp.
//
//   #A0B1C2D3E4F5#Название\n#T1#-3.4\n#H1#81\n#P1#748.2\n##
//
// Ответ — OK, «INTERVAL 178s < 5m» (слишком часто) или команды с сайта
// narodmon вместо OK: «#reboot=1;interval=300», до пяти за раз.
#pragma once
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <string>
#include <utility>
#include <vector>

namespace narodmon {

constexpr const char* HOST = "narodmon.ru";
constexpr int PORT = 8283;
constexpr int MIN_INTERVAL_S = 300;  // чаще сервер не принимает
constexpr int MAX_INTERVAL_S = 3600;
constexpr float MMHG = 1.33322f;     // гПа в мм рт. ст.

// p — гПа; NAN — такого показания нет
inline std::string packet(const std::string& id, const std::string& name, float t, float h, float p) {
  std::string out = "#";
  for (char c : id) out += c >= 'a' && c <= 'z' ? c - 32 : c;
  std::string clean;
  for (char c : name)
    if (c != '#' && static_cast<unsigned char>(c) >= ' ') clean += c;
  if (!clean.empty()) out += "#" + clean;
  char line[32];
  auto add = [&](const char* format, float value) {
    if (std::isnan(value)) return;
    snprintf(line, sizeof line, format, value);
    out += line;
  };
  add("\n#T1#%.1f", t);
  add("\n#H1#%.0f", h);
  add("\n#P1#%.1f", p / MMHG);
  return out + "\n##";
}

struct Reply {
  enum Kind { ok, interval, error } kind = error;
  std::string text;                                          // для показа: только печатные ASCII
  std::vector<std::pair<std::string, std::string>> commands;  // имя, значение
};

inline Reply parse(const std::string& raw) {
  Reply r;
  for (char c : raw)
    if (c >= ' ' && c < 127 && c != '"' && c != '\\' && r.text.size() < 60) r.text += c;
  while (!r.text.empty() && r.text.back() == ' ') r.text.pop_back();
  while (!r.text.empty() && r.text.front() == ' ') r.text.erase(0, 1);
  if (r.text == "OK" || r.text == "#OK") {
    r.kind = Reply::ok;
  } else if (r.text.rfind("INTERVAL", 0) == 0) {
    r.kind = Reply::interval;
  } else if (r.text.size() > 1 && r.text[0] == '#') {  // команды приходят, только когда показания приняты
    r.kind = Reply::ok;
    size_t at = 0;
    while (at < r.text.size() && r.commands.size() < 5) {
      size_t end = r.text.find(';', at);
      if (end == std::string::npos) end = r.text.size();
      std::string one = r.text.substr(at, end - at);
      if (!one.empty() && one[0] == '#') one.erase(0, 1);
      const size_t eq = one.find('=');
      if (!one.empty()) r.commands.push_back({one.substr(0, eq), eq == std::string::npos ? "" : one.substr(eq + 1)});
      at = end + 1;
    }
  }
  return r;
}

// Значение команды interval, с; 0 — не годится
inline int intervalOf(const std::string& value) {
  char* end = nullptr;
  const long s = strtol(value.c_str(), &end, 10);
  return !value.empty() && *end == 0 && s >= MIN_INTERVAL_S && s <= MAX_INTERVAL_S ? static_cast<int>(s) : 0;
}

}  // namespace narodmon
