"""MCP-фасад моста: бизнес-инструменты вместо сырых REST-вызовов.

Зачем поверх CLI (решение 2026-07-20):
- ЭРГОНОМИКА. Агент зовёт `tasks_list(role="responsible")` вместо
  90-символьной bash-строки с экранированием пробела в пути. Меньше токенов,
  уходит класс ошибок «сломал кавычки».
- ТОКЕН-ГИГИЕНА КАК БАРЬЕР, а не как правило. Вебхук читается внутри этого
  процесса и не покидает его: у модели нет инструмента прочитать .env и нет
  raw-REST, чтобы дёрнуть произвольный метод. Раньше это держалось на
  дисциплине («не делай cat .env»).
- ALLOWLIST. Инструменты чтения создают клиент с allow_write=False.
  Запись включается владельцем и использует отдельный клиент после confirm.
- ГОЧИ ЗАШИТЫ ОДИН РАЗ. Пагинация, batch, нормализация ответа, кламп лимитов
  живут в ядре, а не в памяти агента.

Что СОЗНАТЕЛЬНО осталось в CLI (и почему): тяжёлые резюмируемые прогоны —
полный прочёс IM, отчёты за квартал, backfill за период. MCP-вызов живёт внутри
одного tool-call: там лимит времени и негде держать чекпоинт. CLI с
чекпоинтами переживает обрыв, MCP — нет.

Запуск: `python -m b24_mcp.server` после `pip install -e .` (см. README).
Зависимости (mcp SDK, pydantic) нужны только серверу; ядро b24_mcp остаётся
stdlib-only.
"""
from __future__ import annotations

import functools
import inspect
import logging
import sys
import time
import traceback
from pathlib import Path
from typing import Annotated, Any, Literal

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.fastmcp import FastMCP  # noqa: E402
from pydantic import Field  # noqa: E402

from b24_mcp import api, config  # noqa: E402
from b24_mcp.authorization import redact_authorization  # noqa: E402
from b24_mcp.client import B24Error, Client  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,  # stdout занят протоколом MCP
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("b24-mcp")

mcp = FastMCP("b24-mcp")


def _client() -> Client:
    """Read-only клиент.

    config.load() при отсутствии/кривых правах настройки делает sys.exit(2) — для CLI
    это правильно, но в долго живущем MCP-процессе убило бы сервер. Поэтому ловим
    SystemExit и превращаем в понятную ошибку инструмента.
    """
    try:
        cfg = config.load()
    except SystemExit:
        raise RuntimeError(
            "мост не настроен: проверь источник вебхука и права файла "
            "(chmod 600). Подробности настройки — в README; сам файл не показывай."
        ) from None
    return Client(cfg, allow_write=False)


def _redact(s: str) -> str:
    """Та же очистка авторизации, что в успешных ответах инструментов."""
    return redact_authorization(s)


def b24_tool(fn):
    """Регистрация инструмента + лог вызова с таймингом.

    В лог идут имя, имена аргументов, длительность и код ошибки Битрикса. Вебхук и
    токен скрываются в текстах ошибок, включая traceback.
    """

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        started = time.monotonic()
        logger.info("tool.start %s arguments=%s", fn.__name__, sorted(kwargs))
        try:
            from b24_mcp.read_support import sanitize_file_links

            result = sanitize_file_links(fn(*args, **kwargs))
        except B24Error as e:  # структурная ошибка портала — отдаём код как есть
            logger.warning(
                "tool.b24_error %s code=%s elapsed_ms=%d",
                fn.__name__, _redact(str(e.code)), int((time.monotonic() - started) * 1000),
            )
            raise RuntimeError(_redact(f"Битрикс24 ответил ошибкой {e.code}: {e}")) from None
        except Exception as e:
            logger.error(
                "tool.error %s elapsed_ms=%d\n%s", fn.__name__,
                int((time.monotonic() - started) * 1000),
                _redact("".join(traceback.format_exception(type(e), e, e.__traceback__))),
            )
            raise RuntimeError(_redact(f"{fn.__name__}: {e}")) from None
        logger.info(
            "tool.done %s elapsed_ms=%d", fn.__name__,
            int((time.monotonic() - started) * 1000),
        )
        return result

    # eval_str: аннотации-строки (from __future__) вычисляем здесь, в globals
    # модуля. Иначе FastMCP отдаёт строки pydantic, и тот ищет имена в своём
    # модуле: Annotated/Any там есть случайно, а Literal — нет.
    wrapped.__signature__ = inspect.signature(fn, eval_str=True)
    return mcp.tool()(wrapped)


# ------------------------------------------------------------------ люди


@b24_tool
def whoami() -> dict[str, Any]:
    """Кто владелец подключённого вебхука. Быстрая проверка, что мост живой."""
    return api.whoami(_client())


@b24_tool
def person_find(
    query: Annotated[str, Field(description="ID, email или часть имени/фамилии")],
    limit: Annotated[int, Field(ge=1, le=50)] = 10,
) -> dict[str, Any]:
    """Найти человека на портале: должность, отдел, контакты, активен ли.

    Зови ЭТО до обращения по ID — в крупной компании есть однофамильцы.
    """
    return api.person_find(_client(), query, limit=limit)


# ------------------------------------------------------------------ согласования


@b24_tool
def approvals() -> list[dict[str, Any]]:
    """Что ждёт моего решения: активные задания согласования (только чтение).

    Нужен B24_USER_ID владельца вебхука. `url` — ссылка на документ задания.
    """
    return api.approvals(_client())


# ------------------------------------------------------------------ календарь


@b24_tool
def calendar_events(
    days: Annotated[int, Field(ge=1, le=31, description="Сколько дней от start")] = 1,
    user_id: Annotated[int | None, Field(ge=1)] = None,
    start: Annotated[str | None, Field(description="YYYY-MM-DD, по умолчанию сегодня")] = None,
) -> dict[str, Any]:
    """События календаря: время, участники, кто host.

    `is_meeting` + `attendees` дают отличить структурную встречу от личного
    блока. Одиночное событие с проектным названием — спроси владельца, с кем
    это, не классифицируй молча.
    """
    return api.calendar_events(_client(), user_id=user_id, days=days, start=start)


# ------------------------------------------------------------------ задачи


@b24_tool
def tasks_list(
    user_id: Annotated[int | None, Field(ge=1)] = None,
    role: Annotated[
        str, Field(description="responsible | originator | auditor | accomplice | member")
    ] = "responsible",
    include_done: bool = False,
    limit: Annotated[int, Field(ge=1, le=100)] = 50,
    group_id: Annotated[int | None, Field(ge=1)] = None,
    include_relations: bool = False,
    relation_limit: Annotated[int, Field(ge=1, le=100)] = 50,
    max_chars: Annotated[int, Field(ge=40, le=1000)] = 200,
) -> dict[str, Any]:
    """Задачи человека в выбранной роли или все задачи группы group_id.

    При group_id user_id сужает список по ответственному; role — responsible.

    Дефолт `responsible` = «висит лично на нём». У руководителя почти все
    видимые задачи чужие (он постановщик/наблюдатель) — без роли список шумит.
    Поле `self_note` помечает «заметки сам себе» (постановщик = исполнитель).
    include_relations добавляет родителя, зависимости и прямые подзадачи только
    для текущего окна; relation_limit и max_chars ограничивают связи и заголовки.
    """
    from b24_mcp.task_relations import tasks_list as read

    return read(_client(), user_id=user_id, group_id=group_id, role=role,
                include_done=include_done, limit=limit, include_relations=include_relations,
                relation_limit=relation_limit, max_chars=max_chars)


@b24_tool
def group_get(group_id: Annotated[int, Field(ge=1)]) -> dict[str, Any]:
    """Карточка группы или проекта: имя, владелец, видимость."""
    return api.group_get(_client(), group_id)


@b24_tool
def task_stages(group_id: Annotated[int, Field(ge=1)]) -> list[dict[str, Any]]:
    """Колонки канбана группы по порядку; колонка не является статусом задачи.

    На доске без стадий портал при первом вызове создаёт стадии по умолчанию;
    tasks_list этот метод на такой доске не вызывает.
    """
    return api.group_stages(_client(), group_id)


@b24_tool
def task_get(
    task_id: Annotated[int, Field(ge=1)],
    include_relations: bool = True,
    relation_limit: Annotated[int, Field(ge=1, le=100)] = 50,
    max_chars: Annotated[int, Field(ge=40, le=1000)] = 200,
    subtasks_start: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """Шапка задачи и связи: родитель, предыдущие задачи, прямые подзадачи.

    Зови первым с include_relations=False для дешёвого обзора (один запрос).
    null — неизвестно/не загружено, [] — нет видимых связей. Ошибки дозагрузки
    в warnings. relation_limit и max_chars ограничивают связи и их заголовки;
    subtasks_next передай в subtasks_start для продолжения. Тело задачи прежнее.
    """
    from b24_mcp.task_relations import task_get as read

    return read(_client(), task_id, include_relations=include_relations,
                        relation_limit=relation_limit, max_chars=max_chars, subtasks_start=subtasks_start)


@b24_tool
def task_chat(
    task_id: Annotated[int, Field(ge=1)],
    limit: Annotated[int, Field(ge=1, le=200)] = 40,
    full: Annotated[bool, Field(description="Вся история, а не последнее окно")] = False,
    include_system: Annotated[bool, Field(description="Показать системные записи")] = False,
) -> dict[str, Any]:
    """Обсуждение внутри задачи — там суть, а не в полях.

    Системные записи (назначения, смены сроков) по умолчанию скрыты.
    """
    return api.task_chat(
        _client(), task_id, limit=limit, full=full, include_system=include_system
    )


@b24_tool
def task_result(
    task_id: Annotated[int, Field(ge=1)],
) -> dict[str, Any]:
    """Результаты задачи — их НЕТ в чате, там только системная строка без текста.

    Читай, когда в переписке мелькнуло «добавил результат задачи»: содержимое
    может быть отчётом о выкатке, спецификацией или решением по спорному
    вопросу, и по чату этого не видно. `comment_id: 0` — результат написан сам
    по себе, ненулевой — сделан из комментария (тогда текст обычно повторяет
    ту реплику).
    """
    return api.task_result(_client(), task_id)


@b24_tool
def tasks_updates(
    days: Annotated[int, Field(ge=1, le=30)] = 2,
    deep: Annotated[bool, Field(description="Дочитать треды, а не последнюю реплику")] = False,
) -> dict[str, Any]:
    """Что шевелится в СВОИХ задачах за окно + какие появились новые.

    Идёт по recent-хвосту, а не по списку своих member-задач (их тысячи →
    таймаут). Дёшево: последняя реплика уже приходит в recent.
    """
    return api.tasks_updates(_client(), days=days, deep=deep)


# ------------------------------------------------------------------ чаты и проекты


@b24_tool
def chat_read(
    chat_id: Annotated[int | None, Field(ge=1, description="Групповой/проектный чат")] = None,
    user_id: Annotated[int | None, Field(ge=1, description="Личка с человеком")] = None,
    limit: Annotated[int, Field(ge=1, le=200)] = 50,
    full: bool = False,
    include_system: bool = False,
) -> dict[str, Any]:
    """Прочитать диалог, где ты участник: групповой чат или личку.

    Вложения отдаются списком (имя, размер, disk_id) — ссылки на скачивание
    сюда не попадают, они могут нести auth-параметр.
    """
    return api.chat_read(
        _client(), chat_id=chat_id, user_id=user_id, limit=limit,
        full=full, include_system=include_system,
    )


@b24_tool
def projects_list(limit: Annotated[int, Field(ge=1, le=50)] = 10) -> dict[str, Any]:
    """Проекты-коллабы по свежести активности.

    Проект группирует чаты (задачи, синки, под-чаты); их содержания обычно нет
    в заметках — это прямой слой слепых пятен.
    """
    return api.projects_list(_client(), limit=limit)


@b24_tool
def project_chats(project_id: Annotated[int, Field(ge=1)]) -> dict[str, Any]:
    """Из чего состоит проект: дочерние чаты (задачи, синки, под-чаты).

    Главный чат проекта сюда не входит — это и есть `project_id`.
    """
    return api.project_chats(_client(), project_id)


@b24_tool
def project_read(
    chat_id: Annotated[int, Field(ge=1, description="Чат проекта: главный или дочерний")],
    days: Annotated[int | None, Field(ge=1, le=90, description="Окно; без него — последнее")] = None,
    limit: Annotated[int, Field(ge=1, le=200)] = 50,
    live_only: Annotated[bool, Field(description="Отбросить системные записи")] = True,
) -> dict[str, Any]:
    """Прочитать обсуждение в чате проекта."""
    return api.project_read(
        _client(), chat_id, days=days, limit=limit, live_only=live_only
    )


# ------------------------------------------------------------------ звонки


@b24_tool
def followups_list(
    days: Annotated[int, Field(ge=1, le=90)] = 7,
    user_id: Annotated[
        int | None, Field(ge=1, description="Только звонки Б24 и только под админскими правами")
    ] = None,
    max_items: Annotated[int, Field(ge=1, le=100)] = 20,
    source: Annotated[
        Literal["all", "call", "sync"],
        Field(description="all — звонки Б24 и встречи Синка; call — только Б24; sync — только Синк"),
    ] = "all",
) -> dict[str, Any]:
    """Завершённые звонки с ГОТОВЫМ AI-разбором за окно: звонки Б24 и встречи Синка.

    Звонки без разбора портал не возвращает — пустой список это норма, а не сбой.
    У каждой строки `source` — передай его в followup_get. `sources` говорит,
    какой источник не ответил (например, нет скоупа syncconnector у вебхука).
    """
    return api.followups_list(
        _client(), days=days, user_id=user_id, max_items=max_items, source=source
    )


@b24_tool
def followup_get(
    call_id: Annotated[int, Field(ge=1)],
    source: Annotated[
        Literal["call", "sync"],
        Field(description="`source` из строки followups_list: call — звонок Б24, sync — Синк"),
    ],
    transcript: Annotated[bool, Field(description="Добавить полную расшифровку (тяжело)")] = False,
) -> dict[str, Any]:
    """Разбор звонка или встречи Синка: тема, повестка, договорённости, action items, участники.

    `source` обязателен: бери его из строки followups_list. Номера звонков Б24
    и Синка могут совпадать: без верного `source` найдётся чужой звонок.

    ⚠️ `action_items` — СЫРЬЁ портала, а не готовый список твоих задач. Кому
    принадлежит задача, решай по говорящему и адресату: «ты сделай» → владелец
    адресат, «я сделаю» → владелец говорящий. Для этого бери `transcript=True`.
    """
    return api.followup_get(_client(), call_id, transcript=transcript, source=source)


@b24_tool
def im_overview(
    include_muted: bool = False,
    limit: Annotated[int, Field(ge=1, le=100)] = 30,
    max_chars: Annotated[int, Field(ge=1, le=500)] = 160,
    offset: Annotated[int, Field(ge=0)] = 0,
    mentions_only: bool = False,
) -> dict[str, Any]:
    """Непрочитанное — зови первым: максимум 2 REST-вызова, без истории сообщений.

    Одна страница recent со сниппетами и общие счётчики; muted скрыты по умолчанию.
    next_offset продолжает recent. Неизвестные поля — null + warnings.
    mentioned=null, если recent не подтверждает упоминание; mentions_only использует
    серверный фильтр. Ничего не отмечает прочитанным.
    """
    from b24_mcp.im_read import im_overview as read
    return read(_client(), include_muted=include_muted, limit=limit,
                max_chars=max_chars, offset=offset, mentions_only=mentions_only)


@b24_tool
def im_unread(
    max_chats: Annotated[int, Field(ge=1, le=30)] = 10,
    per_chat: Annotated[int, Field(ge=1, le=50)] = 20,
    max_chars: Annotated[int, Field(ge=1, le=4000)] = 1000,
    mentions_only: bool = False,
    include_muted: bool = False,
    offset: Annotated[int, Field(ge=0)] = 0,
    first_ids: Annotated[dict[str, int] | None, Field(max_length=30)] = None,
) -> dict[str, Any]:
    """Непрочитанные из ограниченной страницы recent: сначала зови im_overview.

    Максимум 30 чатов × 50 сообщений, текст до 4000 символов. mentions_only
    проверяет USER-упоминание владельца. next_offset — следующая страница чатов;
    next_first_id в чате — продолжение через first_ids={"chatN": id}.
    Никогда не отмечает прочитанным; это ограниченное окно, не весь архив.
    """
    from b24_mcp.im_read import im_unread as read
    return read(_client(), max_chats=max_chats, per_chat=per_chat, max_chars=max_chars,
                mentions_only=mentions_only, include_muted=include_muted, offset=offset,
                first_ids=first_ids)


@b24_tool
def im_search(
    text: Annotated[str, Field(max_length=1000)] = "",
    author_id: Annotated[int | None, Field(ge=1)] = None,
    chat_id: Annotated[int | None, Field(ge=1)] = None,
    dialog_id: Annotated[str | None, Field(max_length=64)] = None,
    max_chats: Annotated[int, Field(ge=1, le=30)] = 10,
    per_chat: Annotated[int, Field(ge=1, le=50)] = 20,
    max_chars: Annotated[int, Field(ge=1, le=4000)] = 1000,
    last_id: Annotated[int | None, Field(ge=1)] = None,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """Серверный поиск im.dialog.messages.search в чате или странице недавних диалогов.

    Это не глобальный поиск: без chat_id/dialog_id обходит до max_chats recent.
    Текст >2 символов ищет сервер; автор и строки 1–2 символа фильтруются внутри
    окна per_chat (≤50). Ответ сообщает scanned_chats/scanned_messages.
    chat_cursors продолжать с dialog_id + last_id; recent продолжать offset.
    """
    from b24_mcp.im_read import im_search as read
    return read(_client(), text=text, author_id=author_id, chat_id=chat_id,
                dialog_id=dialog_id, max_chats=max_chats, per_chat=per_chat,
                max_chars=max_chars, last_id=last_id, offset=offset)


@b24_tool
def chat_file(
    disk_id: Annotated[int, Field(ge=1)],
    saved_path: Annotated[str | None, Field(max_length=4096)] = None,
) -> dict[str, Any]:
    """Скачать вложение Disk ≤10 МиБ в песочницу B24_CHAT_FILE_DIR (по умолчанию ~/.local/share/b24-mcp/chat-files).

    saved_path — имя/путь внутри песочницы; выход за неё и symlink запрещены.
    Существующий файл не перезаписывается. Размер проверяется ДО скачивания.
    Только saved_path, name, size, type; авторизованная ссылка не возвращается.
    Права вебхука: disk. Файл локальный; в портал ничего не записывается.
    """
    from b24_mcp.im_read import chat_file as read
    return read(_client(), disk_id, saved_path=saved_path)


@b24_tool
def post_comments(
    post_id: Annotated[int | None, Field(ge=1)] = None,
    url: Annotated[str | None, Field(max_length=4096)] = None,
    chat_id: Annotated[int | None, Field(ge=1)] = None,
    text: Annotated[str, Field(max_length=1000)] = "",
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
    max_chars: Annotated[int, Field(ge=1, le=4000)] = 1000,
    last_id: Annotated[int | None, Field(ge=1)] = None,
    max_chats: Annotated[int, Field(ge=1, le=30)] = 10,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """Комментарии поста канала по post_id + chat_id или online/?IM_DIALOG=chatN&IM_MESSAGE=id.

    Без chat_id ищет post_id только в ограниченной странице recent-каналов.
    До 50 комментариев; text фильтрует внутри страницы ветки, next_last_id
    продолжает страницу даже при пустом фильтре. commentInfo отсутствует —
    null + warnings: комментариев может ещё не быть. Ничего не отмечает прочитанным.
    """
    from b24_mcp.im_read import post_comments as read
    return read(_client(), post_id=post_id, url=url, chat_id=chat_id, text=text,
                limit=limit, max_chars=max_chars, last_id=last_id,
                max_chats=max_chats, offset=offset)


@b24_tool
def kb_bases(
    scope: Literal["KNOWLEDGE", "GROUP"] = "KNOWLEDGE",
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """Зови первым: доступные базы знаний (один REST-вызов), id и названия.

    GROUP — базы рабочих групп. Следующее окно — next_offset.
    """
    from b24_mcp import kb_read
    return kb_read.kb_bases(_client(), scope=scope, limit=limit, offset=offset)


@b24_tool
def kb_search(
    query: Annotated[str, Field(min_length=1, max_length=500)],
    site_id: Annotated[int | None, Field(ge=1)] = None,
    scope: Literal["KNOWLEDGE", "GROUP"] = "KNOWLEDGE",
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """Поиск страниц базы знаний по названию. Это не полнотекстовый поиск.

    Зови kb_bases первым; id или url страницы передай в kb_article.
    """
    from b24_mcp import kb_read
    return kb_read.kb_search(_client(), query, site_id=site_id, scope=scope, limit=limit, offset=offset)


@b24_tool
def kb_article(
    article: Annotated[str | int, Field(description="id либо ссылка статьи из kb_search")],
    scope: Literal["KNOWLEDGE", "GROUP"] = "KNOWLEDGE",
    offset: Annotated[int, Field(ge=0)] = 0,
    max_chars: Annotated[int, Field(ge=1, le=20000)] = 8000,
) -> dict[str, Any]:
    """Опубликованная статья базы знаний в Markdown, окном символов.

    Продолжение — next_offset. URL не открывается: статья находится через REST.
    HTML преобразуется в базовый Markdown; служебные скрипты и стили удаляются.
    """
    from b24_mcp import kb_read
    return kb_read.kb_article(_client(), article, scope=scope, offset=offset, max_chars=max_chars)


@b24_tool
def kb_tree(
    site_id: Annotated[int, Field(ge=1)],
    scope: Literal["KNOWLEDGE", "GROUP"] = "KNOWLEDGE",
    depth: Annotated[int, Field(ge=1, le=6)] = 3,
    max_nodes: Annotated[int, Field(ge=1, le=100)] = 50,
) -> dict[str, Any]:
    """Дерево папок и страниц базы знаний. Зови kb_bases первым.

    Плоские узлы с parent_id и depth; truncated означает достигнутый предел.
    """
    from b24_mcp import kb_read
    return kb_read.kb_tree(_client(), site_id, scope=scope, depth=depth, max_nodes=max_nodes)


@b24_tool
def crm_types(
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
    cursor: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Зови первым: типы смарт-процессов, id, entityTypeId и названия (один REST).

    Для CRM используй entity_type_id: лид 1, сделка 2, контакт 3, компания 4.
    next_cursor передаётся без изменений; типы видны при праве управления SPA.
    """
    from b24_mcp import crm_read
    return crm_read.crm_types(_client(), limit=limit, cursor=cursor)


@b24_tool
def crm_fields(
    entity_type_id: Annotated[int, Field(ge=1)],
    offset: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=100)] = 50,
    choices_offset: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """Схема CRM/SPA: коды полей, человеческие подписи, типы и значения списков.

    Страницы полей — next_offset; значения перечисления — next_choices_offset
    (по 50). Для недостающих enum-подписей нужен scope userfieldconfig + crm.
    """
    from b24_mcp import crm_read
    return crm_read.crm_fields(_client(), entity_type_id, offset=offset, limit=limit, choices_offset=choices_offset)


@b24_tool
def crm_items(
    entity_type_id: Annotated[int, Field(ge=1)],
    fields: Annotated[list[str] | None, Field(max_length=20)] = None,
    filters: dict[str, Any] | None = None,
    cursor: dict[str, int] | None = None,
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
    max_chars: Annotated[int, Field(ge=1, le=2000)] = 500,
) -> dict[str, Any]:
    """Элементы CRM/SPA с фильтром, подписью людей, стадий, воронок и enum.

    Без fields — меню полей, элементы не читаются. Выбери до 20 кодов из
    crm_fields; '*' запрещён. labels сопоставляет код с названием. next_cursor
    передай без изменений. max_chars ограничивает каждое текстовое значение.
    """
    from b24_mcp import crm_read
    return crm_read.crm_items(_client(), entity_type_id, fields=fields, filters=filters,
                              cursor=cursor, limit=limit, max_chars=max_chars)


@b24_tool
def lists_catalog(
    iblock_type: Literal["lists", "bitrix_processes", "lists_socnet"] = "lists",
    group_id: Annotated[int | None, Field(ge=1)] = None,
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
    cursor: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Зови первым: каталог универсальных списков или процессов (один REST).

    lists_socnet требует group_id; для остальных типов его передавать нельзя.
    Задания согласования читает существующий approvals, не этот инструмент.
    """
    from b24_mcp import crm_read
    return crm_read.lists_catalog(_client(), iblock_type=iblock_type, group_id=group_id, limit=limit, cursor=cursor)


@b24_tool
def list_fields(
    list_id: Annotated[int, Field(ge=1)],
    iblock_type: Literal["lists", "bitrix_processes", "lists_socnet"] = "lists",
    group_id: Annotated[int | None, Field(ge=1)] = None,
    offset: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=100)] = 50,
    choices_offset: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """Схема списка: PROPERTY_123 → название и подписи перечислений.

    Зови lists_catalog первым. Пагинация схемы — next_offset; enum —
    next_choices_offset (по 50 значений). group_id — только lists_socnet.
    """
    from b24_mcp import crm_read
    return crm_read.list_fields(_client(), list_id, iblock_type=iblock_type, group_id=group_id,
                                offset=offset, limit=limit, choices_offset=choices_offset)


@b24_tool
def list_items(
    list_id: Annotated[int, Field(ge=1)],
    iblock_type: Literal["lists", "bitrix_processes", "lists_socnet"] = "lists",
    group_id: Annotated[int | None, Field(ge=1)] = None,
    fields: Annotated[list[str] | None, Field(max_length=20)] = None,
    filters: dict[str, Any] | None = None,
    author_id: Annotated[int | None, Field(ge=1)] = None,
    date_from: str | None = None,
    date_to: str | None = None,
    cursor: dict[str, int] | None = None,
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
    max_chars: Annotated[int, Field(ge=1, le=2000)] = 500,
) -> dict[str, Any]:
    """Элементы списка/процесса: поля с подписями, фильтр автора и даты создания.

    Без fields возвращается меню, без чтения элементов. Выбери до 20 кодов
    list_fields. Даты — ISO 8601, обе границы включены. Произвольный filters
    использует синтаксис lists.element.get. next_cursor передай без изменений.
    """
    from b24_mcp import crm_read
    return crm_read.list_items(_client(), list_id, iblock_type=iblock_type, group_id=group_id,
                               fields=fields, filters=filters, author_id=author_id, date_from=date_from,
                               date_to=date_to, cursor=cursor, limit=limit, max_chars=max_chars)


@b24_tool
def task_checklists(
    task_id: Annotated[int, Field(ge=1)],
    limit: Annotated[int, Field(ge=1, le=200)] = 100,
    max_chars: Annotated[int, Field(ge=40, le=2000)] = 500,
    start: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """Чек-листы задачи деревом, в порядке карточки; зови первым для прогресса.

    Один read-запрос. done/total не считают названия чек-листов; прогресс
    рассчитан до обрезки. limit ограничивает все узлы окна, max_chars — текст
    каждого узла. next_start — локальное продолжение (REST отдаёт весь список).
    У продолжения родитель может быть вне окна: смотри parent_id. Пропущенные
    поля дают null и warnings, а не ложный нулевой прогресс.
    """
    from b24_mcp.task_relations import task_checklists as read_checklists

    return read_checklists(_client(), task_id, limit=limit, max_chars=max_chars, start=start)



# Writes stay discoverable so an agent receives a useful opt-in explanation.
# main() sets this process-local switch after parsing --allow-write.
allow_write: bool = False


def _write_client(cfg) -> Client:
    """Separate factory; evaluated only by a confirmed write protocol."""
    return Client(cfg, allow_write=True)


def _run_write(operation: str, confirm: bool, **kwargs) -> dict[str, Any]:
    if not allow_write:
        return {"status": "disabled", "sent": False,
                "message": "Запись выключена, включает владелец флагом --allow-write."}
    from b24_mcp.writes import Protocol
    from b24_mcp.read_support import sanitize_file_links
    try:
        cfg = config.load()
        reader = Client(cfg, allow_write=False)
        return sanitize_file_links(
            Protocol(reader, lambda: _write_client(cfg), cfg).run(operation, confirm=confirm, **kwargs))
    except (RuntimeError, SystemExit):
        return {"status": "error", "sent": False, "message": "Server configuration unavailable."}


# Do not use b24_tool: write payloads must never reach traceback logging.
# Write tools never log request text, attachment paths, or remote descriptions.
@mcp.tool()
def message_send(user_id: Annotated[int, Field(ge=1)], text: str = "",
                 attachments: list[str] | None = None, confirm: bool = False) -> dict[str, Any]:
    """Preview a private message and local files; confirm=True sends once and reads back. Requires --allow-write."""
    return _run_write("message_send", confirm, user_id=user_id, text=text, attachments=attachments)


@mcp.tool()
def chat_message_send(chat_id: Annotated[int, Field(ge=1)], text: str = "",
                      attachments: list[str] | None = None, confirm: bool = False) -> dict[str, Any]:
    """Preview a message to an existing group chat; confirm=True sends and reads back. Channels require channel_reply."""
    return _run_write("chat_message_send", confirm, chat_id=chat_id, text=text, attachments=attachments)


@mcp.tool()
def channel_reply(chat_id: Annotated[int, Field(ge=1)], post_id: Annotated[int, Field(ge=1)],
                  text: str = "", attachments: list[str] | None = None,
                  confirm: bool = False) -> dict[str, Any]:
    """Preview a reply in a channel post's existing comment thread; confirm=True sends there and reads back."""
    return _run_write("channel_reply", confirm, chat_id=chat_id, post_id=post_id, text=text, attachments=attachments)


@mcp.tool()
def task_create(title: str, responsible_id: Annotated[int, Field(ge=1)],
                description: str = "", group_id: Annotated[int | None, Field(ge=1)] = None,
                deadline: str | None = None, auditors: list[int] | None = None,
                accomplices: list[int] | None = None, confirm: bool = False) -> dict[str, Any]:
    """Preview a new task and participants; confirm=True creates once and verifies fields. Date-only deadlines mean 18:00."""
    return _run_write("task_create", confirm, title=title, responsible_id=responsible_id,
                      description=description, group_id=group_id, deadline=deadline,
                      auditors=auditors or [], accomplices=accomplices or [])


@mcp.tool()
def task_comment(task_id: Annotated[int, Field(ge=1)], text: str,
                 confirm: bool = False) -> dict[str, Any]:
    """Preview a comment in the task chat; confirm=True sends once and verifies in that chat."""
    return _run_write("task_comment", confirm, task_id=task_id, text=text)


@mcp.tool()
def task_move(task_id: Annotated[int, Field(ge=1)], stage_id: Annotated[int, Field(ge=1)],
              confirm: bool = False) -> dict[str, Any]:
    """Preview moving a task to an existing stage of its group; confirm=True moves and verifies."""
    return _run_write("task_move", confirm, task_id=task_id, stage_id=stage_id)


@mcp.tool()
def task_deadline_set(task_id: Annotated[int, Field(ge=1)], deadline: str,
                      confirm: bool = False) -> dict[str, Any]:
    """Preview a task deadline change (empty string clears it); confirm=True updates and verifies. Date-only means 18:00."""
    return _run_write("task_deadline_set", confirm, task_id=task_id, deadline=deadline)


@mcp.tool()
def task_complete(task_id: Annotated[int, Field(ge=1)], confirm: bool = False) -> dict[str, Any]:
    """Preview completing a task; confirm=True completes once and reads status. Awaiting control is reported separately."""
    return _run_write("task_complete", confirm, task_id=task_id)


@mcp.tool()
def task_members_add(task_id: Annotated[int, Field(ge=1)], auditors: list[int] | None = None,
                     accomplices: list[int] | None = None, confirm: bool = False) -> dict[str, Any]:
    """Preview adding task observers/co-executors without removing existing members; confirm=True applies and verifies."""
    return _run_write("task_members_add", confirm, task_id=task_id,
                      auditors=auditors or [], accomplices=accomplices or [])


@mcp.tool()
def approval_decide(approval_id: Annotated[int, Field(ge=1)], decision: Literal["approve", "reject"],
                    comment: str = "", confirm: bool = False) -> dict[str, Any]:
    """Preview the webhook owner's active document approval decision; confirm=True decides once and verifies USER_STATUS."""
    return _run_write("approval_decide", confirm, approval_id=approval_id, decision=decision, comment=comment)


def main(argv: list[str] | None = None) -> None:
    """Run the MCP server, an offline installer, or a single-read healthcheck."""
    global allow_write
    import argparse
    import os

    parser = argparse.ArgumentParser(prog="b24-mcp")
    parser.add_argument("--healthcheck", action="store_true", help="Check webhook with one user.current read")
    parser.add_argument("--allow-write", action="store_true", help="Enable preview/confirmation write tools")
    parser.add_argument("--chat-file-dir", type=Path, help="Sandbox directory for chat_file downloads")
    subparsers = parser.add_subparsers(dest="command")
    installer = subparsers.add_parser("install", help="Register this server with local agents")
    installer.add_argument("--agent", choices=("claude", "codex", "all"), default="all")
    installer.add_argument("--allow-write", action="store_true", default=argparse.SUPPRESS)
    installer.add_argument("--force", action="store_true", help="Replace an existing registration")
    args = parser.parse_args(argv)
    if args.command == "install":
        if args.healthcheck:
            parser.error("--healthcheck cannot be combined with install")
        from b24_mcp.install import install
        raise SystemExit(install(agent=args.agent, allow_write=args.allow_write, force=args.force))
    if args.healthcheck:
        cfg = config.load()
        try:
            owner = Client(cfg, allow_write=False).call("user.current")
            if not isinstance(owner, dict):
                raise ValueError("Invalid user.current response")
            name = " ".join(str(owner.get(key) or "").strip() for key in ("NAME", "LAST_NAME")).strip()
            if not name:
                name = "unknown owner"
                sys.stderr.write("[b24-mcp] warning: user.current returned no owner name.\n")
            print(config.redact(f"OK — {name} — source: {cfg.webhook_source}", cfg))
        except Exception as exc:
            message = config.redact(str(exc), cfg)
            if isinstance(exc, B24Error) and exc.kind == "auth":
                message += "; check webhook validity and the user (Users) scope for user.current"
            sys.stderr.write("[b24-mcp] Healthcheck failed: " + message + "\n")
            raise SystemExit(1) from None
        raise SystemExit(0)
    if args.chat_file_dir is not None:
        os.environ["B24_CHAT_FILE_DIR"] = str(args.chat_file_dir.expanduser().resolve())
    # The write facade reads this same process-local switch. Read clients
    # continue to enforce allow_write=False independently.
    allow_write = args.allow_write
    logger.info("b24-mcp: starting (allow_write=%s)", args.allow_write)
    mcp.run()


if __name__ == "__main__":
    main()
