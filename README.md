# AgentsMind — мост между Codex, Claude Code и Antigravity

AgentsMind читает локальную историю трёх агентов, ищет по ней и передаёт задачу
от одного агента другому через файл `.agent-context/HANDOFF.md` в папке проекта.
Агенты подключают его как MCP-сервер.

> **0.9.0, бета.** Основное работает и покрыто тестами, но формат индекса и команды ещё могут
> измениться. Проект не связан с Anthropic, OpenAI и Google.

*In English: a local, read-only bridge between Codex, Claude Code and Antigravity. It indexes their
session history on your computer, gives every agent full-text search over it through MCP, and hands
tasks over through `.agent-context/HANDOFF.md`. No dependencies, no network access by default.
The documentation is in Russian.*

## Что он делает и чего не делает

- **Только читает историю.** Файлы агентов открываются на чтение, базу Antigravity
  он копирует во временную папку и читает копию. Тест проверяет хэши всех файлов
  агентов до и после работы.
- **Дочитывает только новое.** Для каждого файла запоминается, сколько байт уже
  прочитано. Строку, которую агент ещё дописывает, он не берёт.
- **Маскирует секреты до записи в индекс:** ключи API, токены GitHub и Telegram,
  Stripe, Google OAuth, npm, Tavily, JWT, приватные ключи, переменные вида `AWS_SECRET_ACCESS_KEY=` и `NPM_TOKEN_CI=`, заголовки `Cookie`/`Set-Cookie`, `client_id`/`client_secret`,
  ссылки `vless://` и `vmess://`, UUID и ключи Reality (`privateKey`, `publicKey`,
  `pbk`, `sid`, `shortIds`) в конфигах Xray, пароли в строках подключения, паспорт,
  ИНН, СНИЛС, номера карт. Маскировка работает по известным шаблонам и не даёт полной
  гарантии: не передавайте файл индекса другим.
- **Ничего не отправляет в сеть.** Внешних пакетов нет. Векторный поиск
  включается только вручную и по умолчанию принимает только сервер на этом
  компьютере (например, ваш llama.cpp).
- **Не трогает сами приложения:** без портов отладки, без патчей `app.asar`,
  без автообновления.
- **Забывает удалённое.** Если вы удалили разговор в агенте, при следующем обновлении
  индекса (не чаще раза в 30 секунд, при запросе агента или `agentsmind index`) из
  него пропадают текст, название и карточка сессии, а освободившееся место в файле
  индекса затирается. Архив Codex (`archived_sessions`) удалением не считается.
  Если вся папка агента недоступна (неверный путь, отключённый диск), индекс не
  трогается, а в отчёте появляется ошибка. Записки `HANDOFF.md` в папках проектов
  остаются: это ваши файлы. `agentsmind vacuum` переписывает файл индекса целиком,
  например после обновления со старой версии, которая место не затирала.
- **Несколько агентов сразу.** Codex, Antigravity и Claude Code могут одновременно
  запускать свои копии сервера: индекс дочитывает только одна из них, остальные в
  это время отвечают по уже собранному индексу и не ждут.
- **Пересборка одной командой.** Если индекс повреждён (сбой диска, выключение
  посреди записи), инструменты так и скажут и предложат
  `agentsmind index --rebuild`. Команда собирает индекс заново из папок агентов;
  записки `HANDOFF.md` не трогает. Если она сообщит, что файл занят, закройте
  Codex, Antigravity и Claude Code и повторите. `agentsmind doctor` показывает,
  цел ли индекс.
- **Переживает смену формата.** Если агент записал в историю что-то незнакомое, AgentsMind
  пропускает только эту запись и продолжает искать по остальным. Сколько записей пропущено
  и какие файлы не прочитались, показывают `agentsmind doctor` и `index_status`
  (`skipped_records`, `last_errors`). После обновления AgentsMind прочитать пропущенное
  можно командой `agentsmind index --rebuild`.
- **Ведёт журнал ошибок.** Сбои записываются в `%USERPROFILE%\.agentsmind\errors.log`: время,
  версия, место в коде. Секреты в нём замаскированы, но пути и имена файлов остаются, поэтому
  просмотрите журнал, прежде чем кому-то его отправить. Повторяющаяся ошибка пишется один раз,
  старые записи уходят в `errors.log.1` (каждый файл около 512 КБ). Последние записи показывает
  `agentsmind doctor` (`recent_errors`).
- **Знает версию индекса.** Индекс старой версии обновляется сам при первом открытии, целиком
  или никак. Индекс, сделанный более новой версией AgentsMind, старая не трогает, а просит
  перезапустить агента или обновить AgentsMind. Чтобы вернуться на старую версию, закройте
  агентов и выполните `agentsmind index --rebuild`: файл индекса будет создан заново, записки
  `HANDOFF.md` в проектах останутся.
- **Фильтр по проекту закрыт по умолчанию:** если проект не найден, поиск
  возвращает пустой ответ, а не всю историю.

## Что читается

| Агент | Где лежит история (Windows) | Что берётся |
|---|---|---|
| Claude Code (и вкладка Code в Claude Desktop) | `%USERPROFILE%\.claude\projects\*\*.jsonl` | сообщения, вызовы инструментов, ошибки, сводки после сжатия |
| Codex (CLI и приложение) | `%USERPROFILE%\.codex\sessions\**\rollout-*.jsonl`, `archived_sessions`, `session_index.jsonl`; для сжатых `.jsonl.zst` — `thread_history_*.sqlite` и `state_*.sqlite` | сообщения (вкл. `agent_message`), команды и их коды выхода, патчи, сводки `compacted`, названия сессий |
| Antigravity (IDE и `agy`) | `%USERPROFILE%\.gemini\antigravity\brain\<id>\.system_generated\logs\transcript.jsonl`, `antigravity-cli` | шаги агента (вкл. `ERROR_MESSAGE` и имена инструментов для `GENERIC`), все `*.md` в корне `brain\<id>\` (до 256 КБ), папка проекта и название |

Не читаются: обычные чаты claude.ai, файлы `conversations\*.db` Antigravity
(внутри protobuf), отдельные файлы субагентов Claude Code.

**Сжатые сессии Codex.** Старые сессии Codex сжимает в `rollout-*.jsonl.zst`. Их текст
AgentsMind берёт из базы самого Codex `thread_history_*.sqlite`: открывает её без блокировок
и только когда Codex в неё не пишет. Поэтому для первой индексации закройте Codex. Пока
сессия не прочитана, `doctor` и `index_status` показывают её в `skipped_zst_files`, а то,
что было в индексе раньше, сохраняется. Сводок сжатия контекста в этой базе нет. На Python
3.14+ файл, которого нет в базе, распаковывается напрямую. Сессии субагентов Codex помечены
`subagent` и в поиске стоят ниже обычных.

## Установка на Windows

Нужен Python 3.10 или новее. Проверьте: `py --version`.
Если его нет: `winget install Python.Python.3.12`.

```powershell
# 1. Отдельное окружение и установка (внешних зависимостей нет)
py -m venv C:\Tools\AgentsMind
cd C:\Tools\AgentsMind
Scripts\python -m pip install https://github.com/Kritik37/AgentsMind/releases/download/v0.9.0/agentsmind-0.9.0-py3-none-any.whl

# 2. Проверка: какие папки агентов найдены
Scripts\agentsmind doctor

# 3. Первая индексация и пробный поиск
Scripts\agentsmind index
Scripts\agentsmind search "эмбеддер vulkan"
Scripts\agentsmind sessions --limit 10
```

На Linux то же самое: `python3 -m venv ~/agentsmind`, дальше команды из `~/agentsmind/bin`.

Если `doctor` не нашёл папку, задайте путь переменной окружения
(список ниже) и запустите `doctor` ещё раз.

### Обновление и возврат на старую версию

Закройте агентов и выполните ту же команду `pip install` со ссылкой на нужную версию со страницы
[Releases](https://github.com/Kritik37/AgentsMind/releases), затем запустите агентов снова.
Индекс обновится сам. Если после возврата на старую версию программа сообщит, что индекс сделан
более новой, выполните `Scripts\agentsmind index --rebuild`.

### Подключение к агентам

```powershell
Scripts\agentsmind snippets
```

Команда печатает три готовых блока с полными путями к вашему Python и папкам:

1. **Claude Code:** одна команда `claude mcp add --scope user ...`, выполните её в терминале.
2. **Codex:** блок `[mcp_servers.agentsmind]`, добавьте его в `%USERPROFILE%\.codex\config.toml`.
3. **Antigravity:** блок `"agentsmind": {...}`. В панели агента откройте
   `... → MCP Servers → Manage MCP Servers → View raw config`
   (обычно `%USERPROFILE%\.gemini\config\mcp_config.json`) и добавьте блок внутрь `"mcpServers"`.

После этого перезапустите агентов. В каждом должен появиться сервер
`agentsmind` с 8 инструментами.

### Правило для агентов в проекте

```powershell
Scripts\agentsmind init-project C:\Projects\demo            # показать, что будет добавлено
Scripts\agentsmind init-project C:\Projects\demo --write    # добавить в AGENTS.md
```

В `AGENTS.md` добавится короткий блок: перед работой прочитать передачу,
искать прошлые решения через `search_history`, перед остановкой записать передачу.
Codex и Antigravity читают `AGENTS.md` сами. Для Claude Code добавьте в
`CLAUDE.md` проекта строку `@AGENTS.md`.

## Как пользоваться

Инструменты MCP-сервера:

| Инструмент | Что делает |
|---|---|
| `search_history` | поиск по всем агентам и названиям сессий; вопросительные слова отбрасываются, ходы со всеми словами запроса идут первыми; если редкое название из запроса вытеснили обычные слова, последнее место получает лучший ход о нём; на вопрос со словами «последний», «недавний», «latest» первым идёт самое свежее сообщение по теме; фильтры: агент, проект, дата |
| `read_session` | ходы сессии вокруг найденного места |
| `list_sessions` | последние сессии |
| `handoff_draft` | черновик передачи из истории сессии: цель (в длинной сессии последний содержательный запрос), последняя сводка сжатия, изменённые файлы, упавшие команды без повторов, последний ответ и артефакты отдельно |
| `handoff_write` | записать `.agent-context/HANDOFF.md`; прошлый файл уходит в `.agent-context/history/` |
| `handoff_read` | прочитать текущую передачу |
| `index_status`, `refresh_index` | состояние индекса и ручное обновление |

Сервер сам дочитывает новые строки не чаще раза в 30 секунд при поиске. Если в этот момент
индекс обновляет другой агент, ответ придёт по уже собранному индексу.

**Передача задачи.** В конце работы скажите агенту:
«Передай задачу: сделай handoff_draft по этой сессии и запиши handoff_write для Claude Code».
В новом агенте: «Прочитай передачу для этого проекта и продолжай».

**Поиск.** «Найди в истории, почему мы отказались от ROCm» — агент вызовет
`search_history`, затем `read_session` по нужному месту.

Из командной строки то же самое:

```powershell
Scripts\agentsmind handoff draft <id сессии>
Scripts\agentsmind handoff write C:\Projects\demo --goal "Перевести эмбеддер на Vulkan" --failed "ROCm: gfx1150 не найден" --next "Замерить скорость"
Scripts\agentsmind handoff read C:\Projects\demo
```

## Поиск по смыслу (по желанию)

Если у вас запущен llama.cpp с эмбеддером (OpenAI-совместимый `/v1/embeddings`):

```powershell
setx AGENTSMIND_EMBED_URL "http://127.0.0.1:8080/v1/embeddings"
setx AGENTSMIND_EMBED_MODEL "qwen3-embedding-0.6b"
```

Затем откройте новый терминал, запустите `agentsmind index --rebuild`, чтобы посчитать
векторы для старой истории, и обновите настройки
агентов по новому выводу `agentsmind snippets`. Поиск объединит слова и смысл через RRF.
Если сервер эмбеддингов выключен, поиск по словам продолжает работать.
Векторы перебираются целиком, это нормально до сотни тысяч ходов.

## Переменные окружения

| Переменная | По умолчанию |
|---|---|
| `AGENTSMIND_HOME` (индекс и журнал ошибок) | `%USERPROFILE%\.agentsmind` |
| `AGENTSMIND_CLAUDE_DIR` | `%USERPROFILE%\.claude` |
| `AGENTSMIND_CODEX_DIR` | `%CODEX_HOME%` или `%USERPROFILE%\.codex` |
| `AGENTSMIND_ANTIGRAVITY_DIRS` (через `;`) | `%USERPROFILE%\.gemini\antigravity;%USERPROFILE%\.gemini\antigravity-cli` |
| `AGENTSMIND_EMBED_URL`, `AGENTSMIND_EMBED_MODEL` | выключено |
| `AGENTSMIND_ALLOW_REMOTE_EMBED=1` | разрешить сервер эмбеддингов не на этом компьютере |

## Проверка на ваших данных

Тесты в репозитории работают на искусственной истории в форматах трёх агентов.
На вашей реальной истории стоит проверить:

1. `doctor` находит все три папки, `index` без ошибок.
2. 10 вопросов, ответ на которые вы знаете: правильная сессия в первых 5 результатах хотя бы в 8 случаях.
3. Три передачи: Codex → Claude Code, Claude Code → Antigravity, после сжатия контекста.
   Цель, открытые вопросы и неудачные попытки названы верно.
4. `select text from turns` в `index.db` не содержит ваших ключей и ссылок `vless://`
   (откройте базу через DB Browser for SQLite и поищите).
5. В «Мониторе ресурсов → Сеть» у `python.exe` нет соединений, пока векторы выключены.

Если в Antigravity нашлось 0 разговоров, а папка `brain` не пустая, пришлите
структуру одной папки разговора (только имена файлов, без содержимого):
формат могли поменять.

## Удаление

Удалите блоки `agentsmind` из настроек агентов (`claude mcp remove agentsmind`,
`config.toml`, `mcp_config.json`), затем папки `%USERPROFILE%\.agentsmind` и `C:\Tools\AgentsMind`.

## Разработка

```powershell
git clone https://github.com/Kritik37/AgentsMind.git
cd AgentsMind
py -m venv .venv
.venv\Scripts\python -m pip install -e ".[test]"
.venv\Scripts\python -m pytest -q
```

Тесты проверяют разбор всех трёх форматов, дочитывание и перечитывание файлов,
маскировку секретов, неизменность папок агентов, поиск с русскими окончаниями,
фильтр по проекту, передачу задачи, протокол MCP и работу с официальным
клиентом MCP (если установлен пакет `mcp`). GitHub Actions гоняет их на Windows и Linux.

Что изменилось в версиях: [CHANGELOG.md](CHANGELOG.md).

## Лицензия

[MIT](LICENSE)
