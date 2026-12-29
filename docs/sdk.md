# SDK loomafloat

SDK `loomafloat` вызывает модели сети Looma Float из кода сервиса на Python и отмечает
действия клиентов каталога. Зависимостей нет, нужен Python 3.10 или новее.

## Установка

В `requirements.txt` сервиса:

```text
loomafloat @ git+https://github.com/LoomaFloat/looma-kit
```

Шаблонам с моделями `looma init` кладёт копию SDK в папку `loomafloat/` проекта, и
релиз на площадке собирается без похода за ним в PyPI. Обновить копию: `looma sdk`. Если код
импортирует `loomafloat`, а копии нет, `looma deploy` положит её сам. Команды описаны в
справке [CLI](cli.md).

## Класс `Looma`

```python
from loomafloat import Looma

looma = Looma()
text = looma.chat("nvidia/Qwen3.8-Flash-Next-NVFP4", "Придумай имя коту")
png = looma.image("Qwen/Qwen-Image-2.1", "рыжий кот в скафандре", size="1024x1024")[0]
edit = looma.image("Qwen/Qwen-Image-2.1", "надень на кота шляпу", images=["cat.png"])[0]
vectors = looma.embed("BAAI/bge-m3", ["первый кусок", "второй кусок"], input_type="document")
best = looma.rerank("BAAI/bge-reranker-v2-m3", "вопрос", ["кусок 1", "кусок 2"], top_n=1)
mp4 = looma.video("MiniMaxAI/MiniMax-H3", "A red fox in a snowy forest", quality="fast").content()
```

`Looma()` берёт адрес и токен из `LOOMA_API_URL` и `LOOMA_APP_TOKEN`: их кладёт в
окружение процесса площадка. Внутри процесса `LOOMA_API_URL` уже оканчивается на `/v1`.
Вне сервиса `Looma()` берёт ключ из `LOOMA_API_KEY` или из `looma login`. Адрес и ключ
можно передать явно: `Looma(api_url=…, key=…)`.

Сервис вызывает только модели, объявленные в разделе `gpu` манифеста
[looma.yaml](../skills/looma-port/references/manifest.md). Вызов другой модели ответит
`403`. Имена моделей показывает `looma models`.

| Метод | Что делает |
|---|---|
| `chat(model, messages=None, **params)` | Чат с моделью. Параметр `build` закрепляет сборку |
| `chat_stream(model, messages, **params)` | ответ кусками по мере генерации, для чатов, где текст печатается на глазах |
| `chat_raw(model, messages, **params)` | ответ целиком, как его отдаёт API |
| `image(model, prompt="", *, images=None, n=None, size=None, **params)` | список изображений PNG байтами. С `images` (файлы, байты, ссылки) правка по ним. Поля движка, например `seed` и `num_inference_steps`, передаются как есть |
| `embed(model, texts, *, input_type=None, dimensions=None, build="")` | векторы текстов по порядку; строка даёт список из одного вектора. `input_type`: `query` для поиска, `document` для индексации; префиксы моделей e5 и Qwen3 подставляет сервер. `dimensions` укорачивает вектор у моделей с Matryoshka |
| `rerank(model, query, documents, *, top_n=None, build="")` | документы по убыванию оценки: список `{"index", "relevance_score"}`, где `index` указывает в `documents`; `top_n` оставляет столько лучших |
| `video(model, prompt="", *, seconds=None, wait=False, **params)` | задание на видео; с `wait=True` дождаться готового ролика. Поля как у `POST /v1/videos`: `quality`, `size`, `seed`, `conditions` и другие |
| модели на движках авторов | `chat`, `chat_stream`, `image`, `video`, `embed`, `rerank` зовут и модели на движках авторов, если язык есть в `kinds` движка. Какие языки у модели, пишет поле `kinds` в `/v1/models`. Свой API любой модели на движке автора: `run(…)`, раздел «Модель со своим API» ниже |
| `run(model, path="/", *, method="POST", body=None, headers=None, wait=True, build="")` | вызов модели со своим API (движок автора, `автор/модель`): запрос уходит службе как есть, ответ `Answer` (`status`, `headers`, `content`, `text`, `json()`). `body`: байты, строка или объект (уйдёт JSON). С `wait=False` долгое вычисление: ответ `Job` |
| `job(id)` | задание по номеру (`run_…`, `cmp_…`): `status`, `progress`, `refresh()`, `wait()`, `content()`, `save(путь)`, `cancel()`; выходы файлами (граф ComfyUI и другие службы с несколькими файлами): `outputs`, `output(номер)`, `save_outputs(папка)` |
| `jobs(kind="", *, limit=50)` | Список заданий. Значение `method` выбирает методы, `run` выбирает пробы редактора |
| `upload(path, purpose="input")` | положить файл в хранилище площадки (`/v1/files`): в ответе придёт идентификатор файла `id` |
| `income(period="month")` | доход автора: сервисы, свои модели, доли движков, узлы (ключом автора, не токеном сервиса) |
| `models(query="")` | модели каталога; `query`: имя или адрес весов (`Qwen/Qwen3-8B`): так ищут модель до того, как заводить свою |
| `builds` | сборки: `list()`, `get(ref)`, `add(name, engine=…, extensions=[…], summary=, cards=, surcharge=)`, `update(ref, summary=, cards=, surcharge=)`, `attach(model, build, own=False, name="")`, `detach(id)` (номер строки сборки: `id` из ответа `attach` или из `builds` своей модели) или `detach(model=…, build=…)` (по имени модели и сборки: так отцепляет тот, кто присоединил сборку к модели площадки). Раздел [Сборки](builds.md#builds) |
| `hf_accounts()`, `hf_forget(name)` | подтверждённые аккаунты HuggingFace (`{enabled, accounts, login_url}`) и снять подтверждение; модели на их весах принадлежат автору |
| `for_client(client)` | копия `Looma` с тем же ключом и адресом; связывает вызовы моделей с клиентом для статистики сервиса |
| `for_person(key)` | Клиент для работы с каталогом человека в пределах выданных прав |
| `access` | доступы сервисов к своему каталогу: `list()`, `revoke(id)` (ключом человека, как `looma access`) |
| `charge(event, client=None, *, quantity=1, id=None)` | отметить событие из раздела `events` для клиента |

Ответ чата, изображения, векторы и оценки SDK ждёт до 15 минут: спящую модель будит первый вызов.

Все присоединённые сборки перечислены в `builds`. Для вызова без закрепления площадка выбирает совместимый вариант из `automatic_builds`. Параметр `build`
любого вызова (`chat(…, build="bob/v100")`, у `run` заголовок `X-Looma-Build`)
закрепляет сборку: ответит только она. Закрепляют, только когда сервису нужно поведение
именно этой сборки; то же в манифесте: `build` в шаге `gpu:` ([Закрепить
сборку](builds.md#builds-pin)).

## Клиенты каталога

Клиент, вошедший на витрине или пришедший с ключом клиента, приходит к сервису с
заголовком `X-Looma-Client`. Это псевдоним, свой у каждого сервиса; почты и имени
сервис не получает. Заголовок ставит шлюз площадки.

```python
from loomafloat import Looma, client_of

looma = Looma()
client = client_of(request.headers)     # псевдоним из X-Looma-Client или None
answer = looma.for_client(client).chat("nvidia/Qwen3.8-Flash-Next-NVFP4", question)  # расход сервиса с привязкой к клиенту
looma.charge("answer", client, id=request_id)   # событие из раздела events
```

`client_of` возвращает `None`, если пришёл не клиент каталога.

```yaml
events:
  - { name: answer, title: Ответ, price: 2 }   # цена события в рублях; без цены событие бесплатное
```

`charge` записывает событие на клиента, а если у события есть цена, то и расход
клиента, и доход автора; `quantity` умножает цену. Цена берётся из одобренной страницы сервиса:
новая цена действует после `looma publish` и модерации. Пополнений и выплат пока нет,
поэтому `charge` не отказывает из-за баланса. С `id="…"` повтор не запишется дважды. Так
делают шаблоны `assistant` и `video-studio`.

Без клиента, с чужим клиентом и для события, которого нет в `events` релиза, `charge`
отвечает ошибкой `LoomaError`.

Без SDK событие отмечает `POST $LOOMA_API_URL/charge` с телом
`{"client", "event", "quantity", "id"}` и токеном сервиса в `Authorization: Bearer`.

Подробно о ценах и доходе: [Клиенты и цены](https://docs.loomafloat.ru/authors/prices/).

### Только для клиентов

`access: clients` в `looma.yaml` открывает сервис только клиентам. Посетителя без входа
шлюз сам отправляет войти в каталог: человеку показывает страницу со ссылкой, программе
отвечает `401`. В запросах через шлюз `client_of` тогда не `None`. На странице сервиса витрина
пишет «Доступ: после входа». Внешний доступ к вебу открывается только на prod
после одобрения страницы сервиса с этим каналом. С `access: public` (по умолчанию) после публикации
возможен гостевой доступ. Для просмотра staging нужна сессия владельца с правом deploy.

### Каналы

Кроме веба, сервис может объявить каналы в разделе `channels`. Они видны на странице сервиса в
каталоге.

```yaml
channels:
  api: { docs: /docs }                     # API по ключу клиента
  mcp:                                     # инструменты для Claude, Cursor и других агентов
    tools:
      - { name: ask, description: Ответить на вопрос, path: /api/ask,
          input: { type: object, properties: { question: { type: string } }, required: [question] } }
```

MCP-сервер сервиса находится по адресу `https://api.loomafloat.ru/mcp/<имя>`, клиенты
подключаются к нему со своим ключом. Вызов инструмента приходит как POST на его `path` с
`X-Looma-Client`. Подробно: [Каналы](https://docs.loomafloat.ru/authors/channels/).

## Действия в каталоге человека {#person}

Сервис с правами в разделе [account](../skills/looma-port/references/manifest.md#account)
заводит записи в каталоге человека, когда тот разрешил. Шлюз кладёт ключ человека в
каждый его запрос к сервису, сервис зовёт API своим токеном вместе с этим ключом.

```python
from loomafloat import Looma, consent_url, person_of, rights_of

looma = Looma()

def handle(request):
    person = person_of(request.headers)          # X-Looma-Account-Key или None
    if person is None:
        return redirect(consent_url("/made"))     # страница согласия площадки и обратно
```

| Функция | Что делает |
|---|---|
| `person_of(headers)` | ключ человека из запроса к сервису; живёт десять минут, свежий приходит с каждым запросом. `None`: согласия нет, человек не вошёл или отозвал доступ |
| `rights_of(headers)` | права, которые человек дал: `["catalog.draft", …]` |
| `consent_url(next="/")` | адрес согласия на адресе сервиса, `/.looma/consent?next=…`: туда ведут человека, обратно он вернётся на `next` |

Что умеет копия `for_person(key)`, с правом `catalog.draft`:

| Метод | Что делает |
|---|---|
| `weights.add("владелец/репозиторий", summary=…)`, `weights.view()` | запись весов человека; другим авторам она закрыта, открыть её может он сам или сервис с правом `catalog.publish` |
| `entries.create({"name", "repo"})` | модель человека: те же поля, что у `looma model add`; `min_replicas` больше 0 и цена закрыты |
| `entries.publish(id)` | предложить модель на проверку с правом `catalog.publish` |

Запись сохраняет имя создавшего её сервиса. Причины отказа
различают по `LoomaError.kind`: `consent_required` (отозвали, истёк: ведите за согласием
снова) и `insufficient_rights` (закрыто правами: покажите причину). Ключ живёт десять
минут: долгую работу делайте до записи, а запись отдельным запросом. Подробно:
[account](../skills/looma-port/references/manifest.md#account). Образец:
[`examples/curator`](../examples/curator/).

## Модель со своим API

Свой API есть у любой модели на движке автора, даже если движок говорит и на языках
площадки. Сервис объявляет её в `gpu` так же, как модели сети, и зовёт методом `run`. Площадка не разбирает ни запрос, ни ответ.

```python
answer = looma.run("anna/solver", "/primes?upto=1000000")
count = answer.json()["count"]

job = looma.for_client(client).run("anna/render", "/video", body={"scene": 7}, wait=False)
save(job.id)                       # номер в базу: процесс сервиса может уснуть
...
job = looma.job(saved_id)
if job.status == "succeeded":
    mp4 = job.content()
```

Ответ службы со статусом 400 и выше SDK поднимает `LoomaError` с её текстом. Долгое
задание кончилось отказом службы: `job.doc["result"]["status"]` и тело в `content()`.
Как устроены движки и долгие вычисления: [Свой движок](engines.md#long).

## Видео

`video()` возвращает задание. Для модели и опубликованного метода готовому ролику
на `/v1/videos` соответствует статус `completed`. У того же задания на `/v1/jobs`
статус `succeeded`. При восстановлении сохраняйте клиента, например
`Video(looma.for_client(client), {"id": video_id}).refresh()`.

У задания есть `id`, `status` и методы `refresh()`,
`wait()`, `content()`, `save(path)`.

```python
job = looma.video("MiniMaxAI/MiniMax-H3", "A red fox in a snowy forest")
job.wait().save("fox.mp4")
```

`wait()` опрашивает задание раз в 15 секунд и ждёт до трёх часов. `content()` и `save()`
сами дождутся готового ролика. Если задание не удалось, `wait()` поднимает `LoomaError`
с причиной.

## Ошибки

Ошибка API приходит исключением `LoomaError` с кодом и причиной словами:
`exc.status`, `exc.message`. При `429` SDK повторяет чтение до трёх раз с учётом
`Retry-After`. Для записи решение о повторе после ответа принимает вызывающий.
Для повторов вызова метода с побочными эффектами сохраняйте ключ идемпотентности.

## Методы сервисов

У существующего сервиса метод можно выпустить из одного манифеста без архива.
Вызов `Looma().apps.release_methods("demo", text)` принимает содержимое `looma.yaml`
и создаёт релиз в staging. Для проектов с файлами или процессами используйте
`looma deploy`. Доступ для внешних клиентов требует публикации страницы сервиса.

Если обработчик ASGI вызывает методы других сервисов, оберните его в middleware.

```python
from loomafloat import MethodContext

app = MethodContext(app)
```

SDK возьмёт идентификатор родительской операции из запроса и передаст его
зависимому методу. В других фреймворках передайте входящий `X-Looma-Operation`
в аргументе `parent_operation`. Не пересылайте токен клиента другому сервису.
Общий срок цепочки до начала фоновой работы или окончания потока составляет
15 минут. Глубина цепочки ограничена восемью вызовами.


```python
from loomafloat import Looma

answer = Looma().method("translator", "translate", 1, {"text": "hello"},
                        retry_key="order-145-translate")
print(answer.status, answer.headers.get("x-looma-operation"))
print(answer.content)
```

Для платного метода передайте `max_price=25`, если готовы потратить до 25 копеек на вызов. По умолчанию допустимы только бесплатные вызовы. При вызове из сервиса цену ограничивает также `max_price` зависимости релиза.

`environment="staging"` выбирает проверочный релиз собственного проекта. Для передачи байтов укажите `content_type` и передайте байты вместо словаря. При повторе одного запроса сохраните ключ и тело. Если уже принятый вызов ещё выполняется, ответ 409 содержит идентификатор операции. Для нового вызова нужен новый ключ.

### Результат фонового метода

Для метода с `target.mode: job` первый ответ содержит ID задания. Свой HTTP-обработчик
тоже может вернуть 202. Свойство `answer.job_id` проверяет ID операции и адрес задания
из заголовков площадки.

```python
api = Looma()
answer = api.method("route", "solve", 1, {"points": [[1, 2], [3, 4]]})
if answer.job_id:
    job = api.job(answer.job_id).wait()
    if job.doc["has_result"]:
        job.save("result.bin")
else:
    print(answer.content)
```

Сохраните ID операции, чтобы продолжить после перезапуска процесса. Если исходный
вызов сделан через `api = Looma().for_client(ref)`, запрашивайте статус, результат и
отмену с тем же `ref`. Метод возвращает HTTP-статус ответа модели в `job.doc["http_status"]`.
Сохранённый ответ может содержать ошибку модели.

Для опубликованного метода SDK передаёт `n` и `seconds`, только если они заданы при вызове.
Для прямых вызовов моделей по умолчанию запрашивается одно изображение или пять секунд видео.

## Авторские операции и документы

```python
from loomafloat import Looma

client = Looma()
job = client.run("author/scenes", operation="studio/render@1",
                 body={"scene": {"title": "demo"}, "tracks": 8},
                 wait=False, retry_key="demo-render-1")
```

Подставьте имя доступной модели. SDK передаёт `X-Looma-Interface`.
Путь определяет выбранный движок. Стандартные профили доступны через `client.profiles()`.

Для выпуска из редактора используйте `api = client.apps` с ключом проекта автора.

```python
app = api.new_document("short-film", retry_key="new-film-1")
source = {"format": "studio/scene@1", "content": {"title": "demo"},
          "files": {"scene.json": {"title": "demo"}}}
saved = api.save_document(app["id"], app["revision"], source, retry_key="save-film-1")
```

`api.document(app_id)` возвращает актуальную ревизию. При 409 перечитайте её и разрешите
конфликт. `api.prepare_method(app_id, revision, manifest, retry_key=...)` принимает текст
`looma.yaml`. В нём укажите `files: {data: scene.json}` и подставьте `{$file: data}`
в шаблон операции. Номер из `release` используйте для `api.try_method(app_id, revision,
release, "render", {"tracks": 8}, retry_key=...)` и `api.submit_method(app_id, revision,
release, retry_key=...)`. Для разных действий нужны разные ключи. Для точного повтора
используйте тот же ключ. Проверить пробу можно через `api.trial(app_id, job_id)`,
отменить через `api.cancel_trial(app_id, job_id)`.

Для входных файлов есть `upload_input(name, data)`, `document_inputs()` и
`download_input(ident)`. Передавайте соответствие имён и ID в `try_method(files=...)`.
Вложения пробы не становятся публичными файлами релиза.

Редактор, действующий от имени пользователя, передаёт одновременно токен своего
развёртывания и полученный от шлюза `X-Looma-Account-Key` в запросах к `/v1/apps`.
Ключ действует в рамках выданного согласия. Хранить его в исходнике или файлах нельзя.
