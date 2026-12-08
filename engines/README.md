# Движки

Движок означает программу автора, которая работает на видеокартах сети и отвечает на запросы. Что она считает и как говорит с клиентом, решает автор.
На Looma Float есть движки площадки, а свой движок может принести любой автор. Здесь
лежат образцы движков и расширение к учебному: с них удобно начать свой.

| Папка | Что это |
|---|---|
| [`own-api`](own-api/) | движок со своим API, общий случай: свои адреса, двоичное тело, ответ по частям, своя единица счёта. Площадка передаёт запросы как есть |
| [`echo`](echo/) | учебный движок: повторяет последнее сообщение. Без весов и без видеокарты, весь договор с площадкой в одном файле |
| [`echo-upper`](echo-upper/) | расширение учебного движка: делает ответ заглавными |
| [`echo-box`](echo-box/) | тот же учебный движок образом в песочнице: площадка собирает его по Dockerfile и запускает на своих машинах, без ревью кода |
| [`card-box`](card-box/) | образ в песочнице на видеокарте: отвечает, какую карту видит. Образец того, как служба в песочнице получает карту |
| [`llm`](llm/) | настоящий движок: чат на открытых весах с HuggingFace через `transformers`. Скачивает веса, грузит модель на видеокарту, отвечает целиком и потоком |
| [`llm-box`](llm-box/) | тот же движок образом в песочнице: `torch` ставится в Dockerfile, веса лежат в постоянном каталоге службы |
| [`ring`](ring/) | реплика из двух рангов: текст обходит ранги по каналу программы узла и возвращается к рангу 0. Без весов, работает и на процессоре |
| [`layers`](layers/) | конвейер слоёв языковой модели на 2–4 рангах: у каждого ранга своя доля слоёв и весов, состояния идут по каналу |
| [`llama-cpp`](llama-cpp/) | движок не на Python: готовый сервер llama.cpp в образе с CUDA, по отпечатку из открытого реестра. Чат на весах GGUF с HuggingFace, веса в постоянном каталоге `/cache` |
| [`perl-api`](perl-api/) | движок без окружения: служба со своим API на Perl. Команда запускается тем `perl`, что уже есть на узле, порт подставлен в неё |
| [`ring-image`](ring-image/) | эхо по кругу на двух рангах в своём образе: образ по Dockerfile собирает kit и подаёт по отпечатку, ранги говорят через канал программы узла |
| [`cpu-image`](cpu-image/) | язык изображений: рисует пейзаж по промпту на процессоре, без весов и без пакетов. Модели на нём отвечают на `/v1/images/generations` вместе с моделями сети |
| [`mini-embed`](mini-embed/) | языки эмбеддингов и rerank на небольшой модели с HuggingFace (`intfloat/multilingual-e5-small`), работает и на процессоре |
| [`frames-video`](frames-video/) | язык видео без весов: собирает короткий ролик из нарисованных кадров, кодирует ffmpeg из пакета `imageio-ffmpeg` |
| [`recipe-doc`](recipe-doc/) | принимает рецепт-документ: палитру JSON-ом и файл цветов, проверяет его при сохранении версии и рисует его цветами. Пример документа `palette.json` |

## Как устроен движок

Движок состоит из папки, окружения и команды. В корне папки лежит `looma-engine.yaml`:
имя, как движок вызывают (`kinds`), окружение (`environment`), команда запуска,
требования к узлу и поля, которые автор модели задаёт в форме. Окружение одно из трёх:

- `python`: пакеты pip поверх Python узла. `echo`, `llm`, `own-api`, `ring` и `layers`
  написаны прежним манифестом без блока `environment` (пакет в `package`, зависимости в
  `requirements`): это то же окружение, и оно работает и на узлах с прежней программой узла;
- `none`: команда в папке движка тем, что уже есть на узле (`perl-api`);
- `image`: свой образ по отпечатку (`llama-cpp`, `ring-image`). Образ с одним Dockerfile
  на ревью площадка собирает сама и запускает в песочнице (`*-box`).

Команда любая; `${LOOMA_SERVE_PORT}` и другие переменные задачи узел подставляет в неё
до запуска. Реплика движка запускается одним процессом на одном узле, а у движка с
блоком `topology` несколькими процессами, рангами (ниже). От любого движка площадке
нужны две вещи:

- слушать порт из `LOOMA_SERVE_PORT` на `127.0.0.1`; образ в песочнице слушает все
  адреса (`0.0.0.0`) и порт из манифеста;
- `GET /health`: 200 и `{"status": "ok"}`, когда движок готов отвечать, и 503, пока он
  грузится.

На каких языках движок вызывают, он называет в манифесте полем `kinds`:

- свой API (`api`) есть у любого движка: свои адреса и свой формат запроса и ответа,
  площадка передаёт их как есть. Образец `own-api`;
- `text`: чат в формате OpenAI, `POST /v1/chat/completions` целиком и потоком,
  со счётчиками `usage`. Образцы `echo` и `llm`;
- `image`: `POST /v1/images/generations`, ответ `b64_json`. Образец `cpu-image`;
- `video`: `POST /v1/videos`, ответ файлом mp4. Образец `frames-video`;
- `embedding` и `rerank`: `POST /v1/embeddings` и `POST /v1/rerank`, токены в `usage`.
  Образец `mini-embed`.

Модели такого движка отвечают по общим адресам площадки вместе с моделями сети.
Движок с блоком `recipes` принимает рецепт-документ (`recipe-doc`). Договор каждого
языка и рецепта: [Свой движок](../docs/engines.md#languages).

Запустить у себя:

```bash
cd engines/echo
LOOMA_SERVE_PORT=8000 python -m echo_engine.server
```

```bash
curl http://127.0.0.1:8000/v1/chat/completions -d '{"messages":[{"role":"user","content":"привет"}]}'
```

Любой движок у себя, с подстановкой `${ИМЯ}` в команду, как на узле, запускает `looma
engine run`. Образ он запускает Docker'ом с сетью машины, поэтому только на Linux:

```bash
looma engine run engines/perl-api --port 8000
curl -X POST --data-binary 'раз два три' http://127.0.0.1:8000/wc
```

## Реплика из нескольких рангов

Движок, которому мало одной карты или машины, объявляет топологию: сколько рангов у
реплики, сколько карт у ранга и делятся ли веса между рангами.

```yaml
topology:
  ranks: {min: 2, max: 4}   # или числом
  cards: 1
  weights: split            # у движка с weights: hf
```

Каждый ранг запускается той же командой и узнаёт свой номер из `LOOMA_RANK`, число рангов
из `LOOMA_GROUP_SIZE`. Вызовы идут рангу 0. Соседу ранг пишет `POST
$LOOMA_AGENT_URL/send` с заголовками `X-Looma-Task: $LOOMA_TASK_ID` и `X-Looma-To-Rank`,
а получает его сообщения запросом `POST /looma/message` на свой порт.

Запустить ранги у себя, с каналом вместо программы узла:

```bash
looma engine run engines/ring                  # ранг 0 на порту 8000
curl http://127.0.0.1:8000/v1/chat/completions -d '{"messages":[{"role":"user","content":"привет"}]}'
```

```bash
pip install -r engines/layers/requirements.txt
looma engine run engines/layers --ranks 2 --weights Qwen/Qwen3-0.6B
```

## Проверить на своём узле

Движок подают папкой, как сервис, GitHub не нужен. На свои узлы версия встаёт без
ревью. В командах ниже `anna` замените своим именем автора (`looma model name`), в
`extends` расширения `echo-upper` тоже.

```bash
looma engine try engines/echo                  # версия на свои узлы, без ревью
looma model add parrot --engine anna/echo      # модель на этом движке
looma call anna/parrot "привет"                # пробный вызов
looma model logs parrot                        # если модель не отвечает
```

Движок с топологией ставят на свои узлы с `--own`: ранги разложатся по ним.

```bash
looma engine try engines/ring
looma model check --engine anna/ring --own     # встанут ли ранги и почему нет
looma model add circle --engine anna/ring --own
looma call anna/circle "привет"
```

Движок без окружения и готовый образ по отпечатку ставятся так же:

```bash
looma engine try engines/perl-api
looma model add words --engine anna/perl-api --own
looma call anna/words --path /wc --data 'раз два три'

looma engine try engines/llama-cpp
looma model add qwen-gguf --engine anna/llama-cpp --repo Qwen/Qwen3-0.6B-GGUF --own
looma call anna/qwen-gguf "привет"
```

Образ по Dockerfile kit собирает на вашей машине (Docker с buildx), отправляет в ваш
реестр и подаёт по отпечатку; ghcr.io создаёт пакет закрытым, откройте его один раз
(Package settings → Change visibility → Public):

```bash
docker login ghcr.io
looma engine try engines/ring-image --image-repo ghcr.io/anna/ring-image
looma model add circle-image --engine anna/ring-image --own
looma call anna/circle-image "привет"
```

В сборку идут только файлы подачи: без `.git`, `.env` и того, что в `.loomaignore`.
После правок папки подавайте снова с `--image-repo`: kit сверит тег образа с папкой и
соберёт новый.

Образы в песочнице (`*-box`) на свои узлы так не ставятся: они работают на машинах
площадки, одним рангом.

Движки на языках площадки ставятся так же. `looma engine try` печатает, как звать
модель на каждом языке движка:

```bash
looma engine try engines/cpu-image
looma model add sketch --engine anna/cpu-image
looma call anna/sketch --image "маяк в тумане" --out lighthouse.png

looma engine try engines/mini-embed
looma model add mini --engine anna/mini-embed --repo intfloat/multilingual-e5-small --own
looma call anna/mini --embed "первый текст"
looma call anna/mini --rerank "что ищем" --doc "первый" --doc "второй"

looma engine try engines/frames-video
looma model add frames --engine anna/frames-video
looma call anna/frames --video "волна" --out wave.mp4
```

Рецепт-документ на движке `recipe-doc`: цель модель на нём или сам движок.

```bash
looma engine try engines/recipe-doc
looma model add stripes --engine anna/recipe-doc
looma recipe add warm --base anna/stripes --document engines/recipe-doc/palette.json
looma call anna/warm --image "маяк" --out warm.png
looma recipe add cold --engine anna/recipe-doc --document engines/recipe-doc/palette.json
echo '{"palette": []}' > bad.json
looma recipe add broken --base anna/stripes --document bad.json   # отказ словами движка
```

## Опубликовать

В сеть и другим авторам движок уходит той же папкой через `looma engine submit`. Код
движка и образ по отпечатку читает ревью площадки; образ с одним Dockerfile площадка
собирает и запускает в песочнице без ревью кода, а с `--image-repo` kit соберёт его сам
и подаст по отпечатку.

```bash
looma engine submit engines/echo               # версия на ревью
looma engine submit engines/echo-upper         # расширение, папка с looma-extension.yaml
looma build list                               # свой код: версии и решения ревью
```

Если код лежит в открытом репозитории на GitHub, по желанию вместо папки называют
репозиторий, коммит целиком и папку:

```bash
looma engine submit --repo https://github.com/вы/репозиторий --commit <коммит> --path engines/echo
```

Подробно: [Свой движок](https://docs.loomafloat.ru/authors/engines/).
