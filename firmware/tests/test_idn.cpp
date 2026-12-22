// Адреса сайтов на кириллице; ожидаемые значения — кодек idna из Python.
#include <cstdio>

#include "idn.h"

static int failed = 0;
#define CHECK(cond) \
  do { if (!(cond)) { printf("%s:%d: %s\n", __FILE__, __LINE__, #cond); failed++; } } while (0)

using idn::host;

int main() {
  CHECK(host("гм-восход.рф") == "xn----dtbbg1boax0b.xn--p1ai");
  CHECK(host("автомотолюбитель.рф") == "xn--80accnoqddrba8bde6m0a.xn--p1ai");
  CHECK(host("автомотолюбитель2.рф") == "xn--2-7sbddqrtdetba2cde6n2a.xn--p1ai");
  CHECK(host("4.автомотолюбитель.рф") == "4.xn--80accnoqddrba8bde6m0a.xn--p1ai");
  CHECK(host("ёлка-йод.рф") == "xn----7sbntcfz0m.xn--p1ai");
  CHECK(host("гараж.москва") == "xn--80aaho2c.xn--80adxhks");
  CHECK(host("пример.example.com") == "xn--e1afmkfd.example.com");
  CHECK(host("съешь-ещё-этих-мягких-французских.рф") == "xn-------83dqkbxfcdvexv3cgpi5asqfku0b4ay6d9azeyc.xn--p1ai");
  CHECK(host("ъъъ.онлайн") == "xn--z1aaa.xn--80asehdb");
  CHECK(host("а.рф") == "xn--80a.xn--p1ai");
  // как напишет или вставит человек
  const std::string site = host("гм-восход.рф");
  CHECK(host("  https://ГМ-Восход.РФ/garages/7?tab=modules ") == site);
  CHECK(host("гм-восход.рф.") == site);
  CHECK(host(site) == site);
  CHECK(host("Ёлка.рф") == host("ёлка.рф"));
  CHECK(host("\u0438\u0306од.рф") == host("йод.рф"));
  CHECK(host("GM.Example.ru") == "gm.example.ru");
  for (const char* bad : {"", "  ", "рф", "сайт", "-а.рф", "а..рф", ".рф", "а б.рф", "https://", "сайт.рф:80",
                          "\xff.рф", "<b>.рф", "a@b.ru"})
    CHECK(host(bad).empty());
  printf(failed ? "FAILED: %d\n" : "OK\n", failed);
  return failed != 0;
}
