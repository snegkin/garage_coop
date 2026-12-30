// Что и где на экране 128×64. У двухцветных 0,96″ верхние 16 строк жёлтые —
// там заголовок. Без Arduino: картинку можно посмотреть и на компьютере.
#pragma once
#include <clib/u8g2.h>

#include <algorithm>
#include <cstdint>
#include <string>
#include <vector>

namespace screen {

struct Page {
  std::string title;               // что за модуль или что показано
  std::string big;                 // главное: «72,5°»; пусто — строки сразу все
  std::vector<std::string> lines;  // до 21 знака; под главным сменяют друг друга
  size_t alarms = 0;               // столько первых строк — тревоги, они выделены
  bool online = false;

  bool operator==(const Page& o) const {
    return title == o.title && big == o.big && lines == o.lines && alarms == o.alarms && online == o.online;
  }
};

inline std::string number(float value, int digits, const char* unit = "") {
  char text[16];
  snprintf(text, sizeof text, "%.*f", digits, static_cast<double>(value));
  std::string out = text;
  if (out.find_first_not_of("-0.") == std::string::npos && out[0] == '-') out.erase(0, 1);  // «-0,0»
  std::replace(out.begin(), out.end(), '.', ',');
  return out + unit;
}

inline void line(u8g2_t* d, int x, int y, const std::string& text, bool alarm) {
  if (alarm) {
    u8g2_DrawBox(d, 0, y - 10, 128, 13);
    u8g2_SetDrawColor(d, 0);
  }
  // В шрифте с кириллицей нет знака градуса — рисуем сами.
  x += alarm;
  size_t from = 0;
  for (size_t at; (at = text.find("°", from)) != std::string::npos; from = at + 2) {
    x += u8g2_DrawUTF8(d, x, y, text.substr(from, at - from).c_str());
    u8g2_DrawCircle(d, x + 1, y - 7, 1, U8G2_DRAW_ALL);
    x += 5;
  }
  u8g2_DrawUTF8(d, x, y, text.c_str() + from);
  u8g2_SetDrawColor(d, 1);
}

// turn — номер показа: нижняя строка меняется; shift 0–3 — сдвиг на точку,
// чтобы неподвижная картинка не выжигала одни и те же места.
inline void draw(u8g2_t* d, const Page& page, uint32_t turn, uint32_t shift) {
  const int x = shift & 1, y = shift >> 1 & 1;
  u8g2_ClearBuffer(d);
  u8g2_SetDrawColor(d, 1);
  u8g2_SetFontMode(d, 1);
  u8g2_SetFont(d, u8g2_font_6x12_t_cyrillic);
  u8g2_DrawUTF8(d, x, 11 + y, page.title.c_str());
  u8g2_SetDrawColor(d, 0);
  u8g2_DrawBox(d, 112, 0, 16, 16);  // длинный заголовок не заходит под значок связи
  u8g2_SetDrawColor(d, 1);
  for (int i = 0; i < 4; i++) u8g2_DrawVLine(d, 115 + i * 3 + x, 9 - i * 2 + y, i * 2 + 3);
  if (!page.online) {
    u8g2_SetDrawColor(d, 0);
    u8g2_DrawBox(d, 114, 0, 14, 16);
    u8g2_SetDrawColor(d, 1);
    u8g2_DrawLine(d, 117 + x, 3 + y, 124 + x, 10 + y);
    u8g2_DrawLine(d, 124 + x, 3 + y, 117 + x, 10 + y);
  }
  if (page.big.empty()) {
    for (size_t i = 0; i < page.lines.size() && i < 3; i++)
      line(d, x, 28 + static_cast<int>(i) * 15 + y, page.lines[i], i < page.alarms);
    return;
  }
  if (!page.lines.empty()) {
    const size_t i = turn % page.lines.size();
    line(d, x, 60 + y, page.lines[i], i < page.alarms);
  }
  u8g2_SetFont(d, u8g2_font_logisoso24_tf);
  u8g2_DrawUTF8(d, x, 45 + y, page.big.c_str());
}

}  // namespace screen
