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
- GET /metrics — Prometheus text exposition счётчиков/gauges OMS2, включая рейтинговые `oms2_rating_*`, без персональных данных
- POST /api/v1/people/{personId}/performer-rating/unblock — ручная разблокировка администратором (`target_rating` 4.00 или 2.00, `reason` 1..255) возвращает `202 pending` и применяется ближайшим ежедневным пересчётом; повтор с тем же телом до пересчёта — no-op, запрос с другим телом заменяет единственный pending-слот
- GET /api/v1/internal/people/{personId}/booking-state — внутренний service-only маршрут OMS5: service JWT OMS1 с `typ=service`, `sub=OMS5`, `aud=OMS5` и scope `employees:blocking:read`; пользовательские JWT отклоняются
- POST /api/v1/people
- POST /api/v1/people/registration — внутренняя регистрация персоны от OMS1 по service JWT (scope `employees:register`, `aud=OMS2`) с обязательным `Idempotency-Key`
- GET /api/v1/me/performer-profile — self-service профиль исполнителя с рейтингом и `booking_eligibility`
- POST /api/v1/me/documents и PUT /api/v1/me/identifiers/{inn|snils} — документы и ИНН/СНИЛС исполнителя
- PUT /api/v1/me/performer-profile/engagement-type — выбор или смена типа занятости исполнителем
- GET и PUT /api/v1/people/{personId}/performer-profile
- POST /api/v1/people/{personId}/performer-profile/engagement-type/verify
- POST /api/v1/people/{personId}/contacts/{contactId}/verify — подтверждение или отклонение email оператором
- POST /api/v1/people/{personId}/work-periods и POST /api/v1/work-periods/{workPeriodId}/terminate
- GET и POST /api/v1/people/{personId}/addresses; POST .../set-primary
- Документы, идентификаторы, смена юридического имени и merge доступны под /api/v1/people/{personId}/...

API проверяет пользовательский Bearer JWT локально по RS256 и cached JWKS OMS1. Проверяются подпись, `iss=urn:it-spectr:oms1`, `aud=oms-api`, `typ=user`, `exp` и `uid`; service token проверяется теми же ключами и должен иметь scope `employees`. OMS1 `/auth/verify` на каждом запросе не вызывается. Ключи загружаются при старте процесса и обновляются по TTL; при неизвестном `kid` выполняется одно обновление key set. Если холодный кэш пуст и JWKS недоступен, API возвращает `503 auth_keys_unavailable`; при недоступности OMS1 с загруженным ключом запрос продолжает обрабатываться.

Чтение Person, профиля и адресов доступно ролям `manager`, `supervisor` и `administrator`; изменения, документы, идентификаторы, merge, смена имени и периоды работы требуют роль `administrator`. Service callers используют JWT со scope `employees` для чтения. Self-service маршруты `/api/v1/me/*` требуют пользовательский JWT с ролью `performer` и `person_id`; `person_id` берётся только из токена. Внутренняя регистрация принимает только service JWT OMS1 с `aud=OMS2` и scope `employees:register`; пользовательские JWT и другие service scopes отклоняются. Событие `people.performer_profile.changed` содержит `rating`, `rating_updated_at`, `booking_blocked`, `block_reason` и `documents_status`; `email` передаётся только после подтверждения оператором.

## Kafka

OMS2 публикует события из transactional outbox после commit:

- people.access.v1: people.identity.changed, people.merged
- people.performer.v1: people.performer_profile.changed, people.merged

Envelope содержит event_id, schema_version и aggregate_version. Kafka key равен person_id. Доставка может повторяться.

OMS2 читает operations.performer.v1 в consumer group oms2.operations.performer. События operations.shift.assigned и operations.shift.completed обновляют shift facts и performer funnel statistics. Ошибки обработки ограничены `OPERATIONS_CONSUMER_MAX_ATTEMPTS` (по умолчанию 5), после исчерпания событие фиксируется в `OperationsEventInbox` со статусом `failed`, offset коммитится после фиксации; партиция не блокируется бесконечно.

Рейтинг читает operations.shift.v1 в отдельной consumer group oms2.rating. События `operations.shift.completed`, `operations.shift.assignment_cancelled` (только `cancelled_by=performer`, `late_cancellation=true`), `operations.shift.no_show` и `operations.shift.outcome_corrected` пишутся в `rating_event_inbox` и, при рейтинговом движении, ставят персону в `rating_recalc_queue`. Рейтинг и `booking_blocked` в консьюмере не меняются. `operations.shift.absence_pending_review` фиксируется со статусом `ignored`. Повтор `event_id`/`source_event_id` — no-op; невалидные события получают статус `invalid`/`failed` без остановки партиции.

Ежедневный пересчёт запускается в 03:00 UTC командой `recalculate_performer_ratings` через CronJob `k8s/cronjob-rating-recalc.yaml` (`concurrencyPolicy: Forbid`, `startingDeadlineSeconds: 3600`, `backoffLimit: 1`). Command берёт PostgreSQL advisory lock, фиксирует `cutoff_at = now()` и обрабатывает только персон с необработанными inbox-событиями `received_at <= cutoff_at`, пачками по `RATING_RECALC_BATCH_SIZE`. После применения правил `completed +0.20`, `late_cancel -1.00`, `no_show -2.00`, `manual_adjustment` и `manual_unblock` обновляются профиль и `performer_rating_events`, через outbox публикуются `people.performer.rating_applied.v1` в `people.performer.rating.v1` (key `assignment_id`) и `people.performer_profile.changed` в `people.performer.v1` один раз на персону. При достижении 0.00 профиль блокируется до ручной разблокировки. Ошибка одной персоны откатывает только её транзакцию и увеличивает `attempts`/`last_error`; по SIGTERM command завершает текущую персону и не начинает новую.

Запускайте workers в отдельных терминалах при проверке Kafka-интеграции:

```powershell
python manage.py publish_people_outbox
```

```powershell
python manage.py consume_operations_performer
```

```powershell
python manage.py consume_performer_rating
```

```powershell
python manage.py recalculate_performer_ratings
```

В Kind применяются дополнительные манифесты `k8s/rating-consumer.yaml` и `k8s/cronjob-rating-recalc.yaml`. Настройки ConfigMap: `RATING_RECALC_BATCH_SIZE=100`, `RATING_INBOX_MAX_ATTEMPTS=5`, `RATING_RECALC_LOCK_KEY=2026120703`, `OPERATIONS_CONSUMER_MAX_ATTEMPTS=5`, `OMS5_SERVICE_JWT_AUDIENCE=OMS5`. Нулевые и отрицательные значения этих настроек не дают приложению стартовать.

Метрики рейтинга: `oms2_rating_inbox_total{event_type,result}`, `oms2_rating_queue_size`, `oms2_rating_recalc_run_total{status}`, `oms2_rating_recalc_persons_total`, `oms2_rating_recalc_events_total{reason}`, `oms2_rating_recalc_failed_persons`, `oms2_rating_unprocessed_oldest_age_seconds`. Алерты: возраст старейшего необработанного события больше 26 часов (`oms2_rating_unprocessed_oldest_age_seconds > 93600`), есть failed-персоны (`oms2_rating_recalc_failed_persons > 0`) или failed/invalid-события (`increase(oms2_rating_inbox_total{result=~"failed|invalid"}[5m]) > 0`), запуск пересчёта не успешен (`increase(oms2_rating_recalc_run_total{status="failed"}[1h]) > 0`), очередь растёт (`oms2_rating_queue_size`). В логах есть `event_id`, `person_id`, `reason`, `result`; payload с контактами не логируется.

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
