# Форк

Форк [`dryeab/mcp-telegram`](https://github.com/dryeab/mcp-telegram) (MIT) с нашими
правками поверх: отложенные сообщения, теги участников, rich-сообщения, прокси,
один клиент Telegram на процесс. Прод — контейнер на NAS, обвязка в
[`x-projects/mcp-telegram-nas`](https://git.nas.xsk.in/x-projects/mcp-telegram-nas).

## Копия на GitHub

Основной репозиторий — внутренний Forgejo (`x-projects/mcp-telegram`). GitHub
([`xandr0s/mcp-telegram`](https://github.com/xandr0s/mcp-telegram)) — копия одного
`main`: после каждого пуша в `main` её обновляет
`.forgejo/workflows/mirror-github.yml`, только перемоткой вперёд, по deploy key с
записью в один этот репозиторий (секрет `GH_DEPLOY_KEY`).

Правки вносить только во внутреннем репозитории. В `main` на GitHub напрямую не
пушить: ветки разойдутся, задание копирования начнёт падать и будет падать, пока
расхождение не сведут мержем во внутреннем `main`. Остальные ветки на GitHub задание
не трогает.
