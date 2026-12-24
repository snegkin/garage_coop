// Выбор сети Wi-Fi: круг, испытание новой, возврат.
#include <cstdio>

#include "net_picker.h"

static int failed = 0;
#define CHECK(cond) \
  do { if (!(cond)) { printf("%s:%d: %s\n", __FILE__, __LINE__, #cond); failed++; } } while (0)

constexpr uint32_t S = 1000;

int main() {
  {  // одна сеть — повторять её же
    NetPicker p;
    CHECK(p.step(0, 1, false) && p.current() == 0);
    CHECK(!p.step(29 * S, 1, false));
    CHECK(p.step(30 * S, 1, false) && p.current() == 0);
    CHECK(!p.step(35 * S, 1, true));
    CHECK(!p.step(3600 * S, 1, true));     // сайта нет, но и выбирать не из чего
    CHECK(p.step(3601 * S, 1, false));     // пропала — сразу подключаться снова
  }
  {  // переезд: первая недоступна, находится третья
    NetPicker p;
    p.step(0, 3, false);
    CHECK(p.step(30 * S, 3, false) && p.current() == 1);
    CHECK(p.step(60 * S, 3, false) && p.current() == 2);
    CHECK(!p.step(65 * S, 3, true));
    p.reached(70 * S);
    CHECK(p.current() == 0);
    CHECK(p.step(80 * S, 3, false) && p.current() == 0);    // роутер перезагружается: та же, потом круг
    CHECK(p.step(110 * S, 3, false) && p.current() == 1);
    CHECK(p.step(140 * S, 3, false) && p.current() == 2);
    CHECK(p.step(170 * S, 3, false) && p.current() == 0);
  }
  {  // сеть есть, интернета нет
    NetPicker p;
    p.step(0, 2, false);
    p.step(5 * S, 2, true);
    CHECK(!p.step(5 * S + NetPicker::SITE_MS - 1, 2, true));
    CHECK(p.step(5 * S + NetPicker::SITE_MS, 2, true) && p.current() == 1);
  }
  {  // новая не подошла — назад, причина один раз
    NetPicker p;
    p.step(0, 1, false);
    p.step(5 * S, 1, true);
    p.reached(6 * S);
    p.tryNow(1, 10 * S);
    CHECK(p.current() == 1 && p.trial());
    CHECK(!p.step(11 * S, 2, false));
    CHECK(p.step(40 * S, 2, false) && p.current() == 1);    // повтор той же
    CHECK(p.takeFailed() == -1);
    CHECK(p.step(100 * S, 2, false) && p.current() == 0 && !p.trial());
    CHECK(p.takeFailed() == 1 && p.takeFailed() == -1);
  }
  {  // новая подключилась, но без интернета — тоже назад
    NetPicker p;
    p.step(0, 1, false);
    p.reached(6 * S);
    p.tryNow(1, 10 * S);
    CHECK(!p.step(20 * S, 2, true));
    CHECK(p.step(100 * S, 2, true) && p.current() == 0);
  }
  {  // новая подошла; счётчик миллисекунд переполняется
    NetPicker p;
    const uint32_t t = 0xFFFFFFFFu - 20 * S;
    p.step(t, 1, false);
    p.reached(t);
    p.tryNow(1, t);
    CHECK(!p.step(t + 25 * S, 2, true));
    p.reached(t + 30 * S);
    CHECK(!p.step(t + 100 * S, 2, true) && p.current() == 0 && p.takeFailed() == -1);
  }
  return failed != 0;
}
