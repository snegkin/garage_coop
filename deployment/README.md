# Развёртывание

Всё здесь запускается на своём компьютере, не на сервере. Скрипты `.sh`
можно открыть двойным щелчком: сами откроют окно терминала и после
работы подождут Enter (`in_terminal.sh`).

| Скрипт | Для чего | Документация |
|---|---|---|
| `setup.sh` | Настройка сервера и агентов плейбуком `ansible/site.yml`; аргументы — как у `ansible-playbook` (`--tags app`, `--check --diff`, `--tags local`) | [ansible/README.md](ansible/README.md), [«Варианты запуска»](ansible/README.md#варианты-запуска) |
| `add-coop.sh` | Добавить или изменить дополнительный кооператив на том же сервере: меню, запись в `vars.yml`, прогон `--tags instances` | [«Несколько кооперативов на одном сервере»](ansible/README.md#несколько-кооперативов-на-одном-сервере) |
| `remove-coop.sh` | Убрать дополнительный кооператив: данные в архив или оставить, затем `ansible/remove_coop.yml` | [«Удаление кооператива»](ansible/README.md#удаление-кооператива) |
| `deploy.sh` | Выкатить новый код: заглушка, бэкап БД, `git merge`, перезапуск, проверка. `deploy.sh maintenance on\|off\|status` — заглушка вручную | [deploy/README.md](deploy/README.md) |

Служебное:
- `coop_vars.py` — чтение и запись `vars.yml` для `add-coop.sh` и `remove-coop.sh`;
- `in_terminal.sh` — запуск в окне терминала при двойном щелчке;
- `deploy/` — образец конфига `deploy.sh`, заглушка «Ведутся технические работы» и её конфиг nginx.

Настройки (`vars.yml`, `inventory.ini`, `deploy.conf`) в git не хранятся:
`~/.config/garage-coop/` или рядом со скриптами — [«Настройки — вне git»](ansible/README.md#настройки--вне-git).

Скрипты, которые работают на сервере (cron, бэкапы, VPN до роутера), —
в [scripts/README.md](../scripts/README.md).
