# OMS2 employee service

OMS2 ведет мастер-данные Person и профили исполнителей. Старые /api/employees и HTML-страницы оставлены для совместимости.

## Возможности

- Персоны, история имен, объединение дублей, адреса и контактные данные.
- Зашифрованные контакты, проверенные документы и идентификаторы.
- Профили исполнителей, периоды работы, проверка типа оформления и стадия воронки.
- Статистика смен из OMS5 обновляет счетчик завершенных смен и стадию профиля.
- Django admin и PostGIS/PostgreSQL.

## API

OMS2 работает на Django и не предоставляет FastAPI Swagger UI. Owned OpenAPI-фрагмент People API: `api/openapi.yaml`; общий контракт: ../platform/contracts/openapi_oms_microservices.json.

Django admin доступен через Gateway: `http://ops.oms.test/oms2/admin/`. Пользователь admin создается по `platform/docs/K8S_FULL_SETUP.md`, раздел 3.9.1. Операционный health endpoint через Gateway: `http://ops.oms.test/oms2/health/`.

Основные маршруты:

- GET /health, GET /health/live и GET /health/ready; те же пути со слэшем на конце отвечают без редиректа
- POST /api/v1/people
- GET и PUT /api/v1/people/{personId}/performer-profile
- POST /api/v1/people/{personId}/performer-profile/engagement-type/verify
- POST /api/v1/people/{personId}/work-periods и POST /api/v1/work-periods/{workPeriodId}/terminate
- GET и POST /api/v1/people/{personId}/addresses; POST .../set-primary
- Документы, идентификаторы, смена юридического имени и merge доступны под /api/v1/people/{personId}/...

API проверяет пользовательский Bearer JWT локально по RS256 и cached JWKS OMS1. Проверяются подпись, `iss=urn:it-spectr:oms1`, `aud=oms-api`, `typ=user`, `exp` и `uid`; service token проверяется теми же ключами и должен иметь scope `employees`. OMS1 `/auth/verify` на каждом запросе не вызывается. Ключи загружаются при старте процесса и обновляются по TTL; при неизвестном `kid` выполняется одно обновление key set. Если холодный кэш пуст и JWKS недоступен, API возвращает `503 auth_keys_unavailable`; при недоступности OMS1 с загруженным ключом запрос продолжает обрабатываться.

Чтение Person, профиля и адресов доступно ролям `manager`, `supervisor` и `administrator`; изменения, документы, идентификаторы, merge, смена имени и периоды работы требуют роль `administrator`. Service callers используют JWT со scope `employees` для чтения.

## Kafka

OMS2 публикует события из transactional outbox после commit:

- people.access.v1: people.identity.changed, people.merged
- people.performer.v1: people.performer_profile.changed, people.merged

Envelope содержит event_id, schema_version и aggregate_version. Kafka key равен person_id. Доставка может повторяться.

OMS2 читает operations.performer.v1 в consumer group oms2.operations.performer. События operations.shift.assigned и operations.shift.completed обновляют shift facts и performer funnel statistics.

Запускайте workers в отдельных терминалах при проверке Kafka-интеграции:

```powershell
python manage.py publish_people_outbox
```

```powershell
python manage.py consume_operations_performer
```

## Локальный запуск

Нужны PostgreSQL/PostGIS и значения DATABASE_URL, SECRET_KEY, OMS1_AUTH_BASE_URL, OMS1_JWKS_URL, PERSON_DATA_ENCRYPTION_KEY и PERSON_IDENTIFIER_HMAC_KEY в локальном .env. Кэш JWKS настраивается через OMS1_JWKS_CACHE_TTL_SECONDS (по умолчанию 300), OMS1_JWKS_FAILURE_BACKOFF_SECONDS (30) и OMS1_JWKS_TIMEOUT_SECONDS (3). Не добавляйте ключи в Git.

```powershell
python -m venv .venv
.venv/Scripts/Activate.ps1
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver 0.0.0.0:8002
```

HTML и legacy API: http://localhost:8002/employees/ и http://localhost:8002/api/employees/.
