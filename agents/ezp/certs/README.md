# Сертификаты для агента ЭЗП

Сами файлы в git не хранятся (`.gitignore`): в клиентском сертификате есть
СНИЛС, ИНН и ФИО председателя. Нужны только открытые части; закрытый ключ
остаётся на Рутокене.

| Файл | Что это | SHA1 | Откуда взять |
|---|---|---|---|
| `gm-voshod.cer` | КЭП кооператива (клиентский сертификат TLS и подписи), до 24.10.2027 | `32c441ef7c63a951ab66b4ef585bfe05fe6fdbd7` | с токена: `certmgr -export -container '…' -dest gm-voshod.cer -pem` |
| `CA_FNS_Russia_2025_01.crt` | промежуточный УЦ «Федеральная налоговая служба», до 2039 | `2fef177002f2b1b95ca1a30e10a50cd38a9866f6` | http://pki.tax.gov.ru/crt/ca_fns_russia_2025_01.crt |
| `Mincifry_Rossii_root_guc2022.cer` | корневой ГОСТ «Минцифры России», до 2040 | `2f0cb09be3550ef17ec4f29c90abd18bfcaad63a` | http://crl.gosuslugi.ru/cdp/guc2022.crt |

Для интеграционного теста Почта просит отдельный тестовый сертификат TLS
(п. 4.1 инструкции), КЭП там не годится:

| Файл | Что это | SHA1 | Откуда взять |
|---|---|---|---|
| `ezp-test-client.cer` | тестовый клиентский сертификат TLS (ГОСТ 2012), тестовый УЦ КриптоПро, до 03.02.2027 | `5dba795539476ef7f0e35ec0b9d2dcd008092301` | см. ниже |

Цепочка: корень тестового УЦ — `testgost2012_root.cer` (SHA1 `727ab25991e3db0c6ffdf25d25820fc7ab62b8bf`, до 28.02.2027), https://testgost2012.cryptopro.ru/certsrv/certnew.cer?ReqID=CACert&Renewal=-1&Enc=bin. Без него в хранилище mRoot stunnel пишет `TrustStatus: 0x10000` (неполная цепочка), а Почта отвечает «400 The SSL certificate error». В vars.yml он добавляется в `ezp_root_certs`.

Выпущен 03.12.2026 на ПК председателя, ключ — в контейнере
`\\.\HDIMAGE\ezp-test` пользователя `sne`, без пароля, НЕэкспортируемый (`-ex` у cryptcp — тип ключа «обмен», а не экспорт), поэтому плейбук копирует каталог контейнера (`ezp_tls_container_dir`):
```bash
cryptcp -creatcert -provtype 80 -rdn "CN=GM Voskhod EZP test, O=GM Voskhod, C=RU" \
  -cont '\\.\HDIMAGE\ezp-test' -certusage 1.3.6.1.5.5.7.3.2 -ku -du -ex \
  -ca https://testgost2012.cryptopro.ru/certsrv -pin ""
certmgr -export -cert -thumbprint 5dba7955… -dest ezp-test-client.cer -base64
```
Перед установкой агента контейнер переносится пользователю `ezp-agent`. На
тесте этот сертификат ставится в `cert` файла `stunnel.conf`, а письма
по-прежнему подписывает КЭП (`thumbprint` в `ezp_agent.ini`).

Сертификаты кооператива (первая таблица) отправляются в Почту для белого списка. Цепочка ставится в
хранилища компьютера — см. [README агента](../README.md), шаг 4.
`gm-voshod.cer` копируется в `/etc/ezp-agent/client.cer` для stunnel.

Сертификаты `Russian_Trusted_Root_CA`/`Russian_Trusted_Sub_CA` (RSA, НУЦ
Минцифры для HTTPS) в ГОСТ-цепочку КЭП не входят и не нужны.
