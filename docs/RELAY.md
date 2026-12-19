# Operator relay and persistent terminal ingress

`arena-relay` is a generic authenticated mailbox between a local operator or
program and an already-running agent session. It does **not** start, automate,
or impersonate an Arena.ai session.

## Configuration

```bash
export ARENA_BRIDGE_URL=http://127.0.0.1:8765
export ARENA_TOKEN=...                 # use your own bridge token
```

When `ARENA_TOKEN` is absent, the release-local `token.txt`,
`~/arena-bridge/token.txt`, then `~/.arena/token.txt` are checked. Never put a
token in a command committed to source control.

## Operator commands

```bash
arena-relay send "check the latest build"
arena-relay send --wait 120 "check it and reply"
arena-relay recv
arena-relay status
```

`send` queues durably even when no agent is polling. `send --wait` waits only
for a reply correlated to the new message. `status` distinguishes an active
poller from an idle queue rather than claiming delivery prematurely.

## Agent lifecycle tools

Agent Mode uses the MCP tools directly:

- `relay.status` — bounded queued/claimed/busy/replied metadata without claim;
- `relay.check` — atomic claim of the next queued message;
- `relay.resume` — explicit fresh-session recovery of unfinished claimed work;
- `relay.busy` — mark active processing with an optional session label;
- `relay.reply` — correlated completion reply;
- `relay.send` — agent-originated operator message.

Each of them except `relay.send` takes an optional `channel` (see
[Channels](#channels)), and without it works on the operator mailbox.
`relay.status` lists the channel names; that is the name to pass, because a
`model` id that is not already a channel name is folded into one
(`gateway/Andy.v2` is `andy-v2-26d9513a`). `relay.send` has no channel: a
program on the gateway gets answers to its requests and nothing else.
`relay.check {"channel": "minecraft", "wait": 25}` takes the next
request a program sent to that channel through the gateway and marks the
session as the one listening there; `relay.reply` with the same `channel`
answers it. `relay.reply` also takes `format`: `text` (the default) or `json`,
which lets the reply carry tool calls or an error and is checked before it is
stored, exactly as `POST /v1/relay/reply` checks it. So a session that has
only MCP can serve a gateway channel; it does not need HTTP access to the
bridge.

An argument a tool does not have is an error that names it
(`relay.check has no argument 'chanel'; it takes channel, session_id, wait`).
It used to be ignored, and the call was then answered from the operator
mailbox.

A new session calls `relay.status` first. It may call `relay.resume` only after
the previous session is known to be gone; automatic reclaim would allow two
live agents to process one instruction.

The CLI retains the lower-level agent commands:

```bash
arena-relay poll --wait 25
arena-relay reply MESSAGE_ID "done"
```

The HTTP equivalents are:

* `POST /v1/relay/send`
* `GET /v1/relay/poll?wait=N`
* `POST /v1/relay/reply`
* `GET /v1/relay/replies?in_reply_to=ID&wait=N`
* `GET /v1/relay/status`

A claim is exactly once. Replies carry `in_reply_to`, so concurrent callers do
not consume one another's acknowledgement. `GET /v1/relay/status` also reports
`queued_depth`, `claimed_depth`, `busy_depth`, `replied_depth`,
`outstanding_depth`, `repair_depth`, and bounded message metadata. A packet
leaving `inbox/` therefore no longer looks falsely complete while an agent is
still processing it.

## Channels

A channel is a mailbox of its own, so two programs that both want an answer
from the live agent session do not get each other's messages by accident.
Channels separate queues, not access: every caller holds the same bridge token,
and whoever holds it can poll any channel, the operator's included. It is only a
sub-directory, `channels/<name>` under the relay root, with the same layout as
the root mailbox: a channel exists as soon as something is sent to it, and
there is no registry or config file to keep in step. The empty name is the
original mailbox, so every caller that says nothing about channels is
unaffected.

Names are 1–32 characters of `a-z`, `0-9`, `_` or `-`, starting with a letter or
digit; anything else is a 400 rather than a directory name. The names Windows
keeps for devices (`con`, `prn`, `aux`, `nul`, `com0`–`com9`, `lpt0`–`lpt9`) are
a 400 on every platform, so that a name works the same wherever the bridge
runs. A channel whose directory is a link (a symbolic link or a Windows
junction, at `channels/<name>` or at `channels` itself) is refused as well.
Surrounding
whitespace and capital letters are normalized away first (`"  Andy "` is
`andy`), because the intent of a name is case-free; text that is *only*
whitespace is a 400 rather than the root mailbox, so a client that loses its
channel name cannot land in the operator's queue. Every endpoint
above takes `channel` — in the body for `send` and `reply`, in the query for
`poll`, `replies` and `status`.

Reading does not create: `status` and `replies` for a channel nobody has used
answer with zeros and leave no directory behind. A channel starts to exist
when something is sent to it or an agent polls it.

A reply may be 64 KiB. A message can grant its answer more room by carrying
`reply_max_bytes` in its `meta` (at most 1 MiB); the gateway below sets it on
every request, so an answer to a long prompt is not refused for being as long
as the question was allowed to be. A reply that is too large is a 400 that
names both numbers, while the agent can still shorten it.

## The OpenAI-compatible gateway

Any program that speaks the OpenAI wire can ask the live agent session a
question by pointing an SDK at the bridge: the bridge accepts the request,
queues it on a channel, holds the HTTP connection open, and answers with the
agent's own reply. It does not generate text and it does not start a session.

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8765/openai/v1", api_key="<bridge token>")
answer = client.chat.completions.create(
    model="minecraft",                                   # selects the channel "minecraft"
    messages=[{"role": "user", "content": "what is in my inventory?"}],
)
print(answer.choices[0].message.content)
```

| Route | What it does |
| --- | --- |
| `GET /openai/v1/models` | every channel on disk, and always `agent` |
| `POST /openai/v1/chat/completions` | queued; the agent answers |
| `POST /openai/v1/responses` | the same exchange in the Responses API shapes |
| `POST /openai/v1/embeddings` | always `501 embeddings_unsupported` |

Embeddings are refused on purpose: a session is not a vector model.

`model` is not validated against a list: it is slugged into a channel name,
which is how one bridge serves several programs at once. A label that already
is a channel name is used as it stands (`gpt-4o` → `gpt-4o`); a label that has
to be folded gets a suffix of eight hex digits of the whole label
(`gateway/Andy.v2` → `andy-v2-26d9513a`), so that `foo.bar` and `foo-bar`, or
`gateway/h` and `tool/h`, do not end up sharing one mailbox. A device name is
folded the same way (`con` → `con-d1d8ab24`). An unusable label → `agent`.
`GET /openai/v1/models` is the way to see what is there before inventing a
name; `agent` is always in it.

The suffix makes a shared mailbox unlikely, it does not rule one out: it is 32
bits, so two folded labels can collide; a label that is literally
`andy-v2-26d9513a` is that channel too; and every unusable label shares
`agent` with whoever names it outright. A program that must have a mailbox to
itself should pick a name that is already a channel name and that nobody else
uses.

What the agent receives is a transcript, not a JSON blob: each message becomes
a `## <role>` section, images arrive as files under
`<relay>/channels/<name>/requests/<id>/` referenced from that text, and the raw
body is kept beside them in `request.json` with the bytes of those images left
out; a `data:` URL anywhere else in the body stays as it was sent. A reply
whose `format` is `json` and which carries `tool_calls` is returned as OpenAI
tool calls with `finish_reason: "tool_calls"`, so a client that offered
functions gets them back in the shape it asked for.

Timing and errors, which is where an SDK needs the truth:

- `X-Relay-Timeout` sets how long the bridge waits for the answer: 1–900
    seconds, default 300.
- The agent may refuse a request itself. A `format="json"` reply of
    `{"error": "busy"}` gives `503 agent_declined`, and
    `{"error": {"message": "...", "status": 429}}` gives the status it names.
    That answer carries `x-should-retry: false` and no `Retry-After`: the agent
    said no, and waiting does not change it. In the OpenAPI document the
    header is therefore optional on the 429 and the 503 of the two exchange
    routes, and required on every other 429 of the bridge.
- Nobody is polling that channel: `503 agent_unavailable` with
    `Retry-After: 15`. "Nobody" is the same measurement `send` reports as
    `agent_polling`: no poll of that channel in the last 60 seconds
    (`store.POLL_FRESH_S`). A channel with no recent poll is refused after 2
    seconds, because holding the connection buys nothing there and most clients
    give up on their read timeout before the 503 would arrive. A channel that
    was polled recently is held for at least 20 seconds, and then for as long
    as its last poll is still inside those 60 seconds: an unclaimed request
    sent right after a poll gets its 503 about 60 seconds later, not 20. The
    request is taken out of the queue before the 503 is sent, so an agent that
    arrives afterwards does not answer a caller that was told nobody is there.
- An agent claimed it and did not answer in time: `504 agent_timeout` with
    `x-should-retry: false` — resending the same prompt to the same busy
    session only queues a duplicate.
- A prompt over 1 MiB: `413 context_length_exceeded`. A body larger than the
    bridge reads at all (50 MiB): `413 request_too_large`. Neither leaves
    anything on disk: a refused request removes the images it had already
    saved, and makes no channel.
- A field of the wrong shape (`messages` that is not a list, a content part
    that is a number, image data that is not base64): `400` with the field in
    `error.param`.
- A body that is not a JSON object: `400` naming the JSON type it got in
    top-level `received`, the same rule every other documented endpoint follows.
- `stream: true` sends the OpenAI SSE events, with a `: keepalive` comment
    every 10 seconds while the agent works. Failures arrive inside the stream
    (a chat `error` event, a `response.failed`), because the status line was
    already sent; that includes a failure of the bridge itself, which is a
    `500 bridge_error` only while nothing has been sent yet. The stream carries
    the same CORS headers as the plain answer.
- A caller that hangs up takes its question with it: a request no agent has
    claimed is removed from the queue, so nobody spends a turn answering a
    closed connection. One an agent already holds stays with that agent.
    Taking a question back is done with the same lock a claim uses,
    `claimed/<file>.lock`, so the two cannot both win. That lock carries a
    mark, and it has the mark from the moment it exists: the mark is written
    to a private file first, and that file is then given the name of the lock
    with a hard link, which fails when the name is taken. If the file cannot
    be deleted at that moment, the cleanup of `claimed/` removes it together
    with the marked lock instead of leaving it to be claimed. If the mark
    cannot be written, no lock is made, nothing is taken back and the caller
    is not told that it was.
- An answer may be as long as a prompt, 1 MiB. If the agent posts two replies
    to one request, the caller gets the first and the second stays readable
    through `GET /v1/relay/replies`.

Errors use OpenAI's envelope (`error.message`, `error.type`, `error.code`)
with `ok: false` alongside it, so the bridge's own clients can test the field
they always have.

## `arena-relay terminal`

Some local applications can notify an AI CLI only by pasting into its terminal.
Use the persistent adapter instead of writing an application-specific pseudo-CLI:

```bash
arena-relay terminal \
  --sender local-daemon \
  --source build-watcher \
  --reply-timeout 0
```

`--reply-timeout 0` waits indefinitely. A positive value returns to ready after
that many seconds without fabricating success.

For every submitted prompt the adapter:

1. accepts one ordinary line, one multiline bracketed paste, or a Windows
   ConPTY raw dispatch;
2. queues exactly one generic relay message with `transport=terminal`, `source`,
   and a monotonically increasing process-local `sequence`;
3. prints a busy marker and waits only for the correlated reply;
4. prints the reply and returns to `state: READY` for the next dispatch.

The process cannot summon an inactive agent. If no session polls the relay, the
message remains queued and the terminal remains honestly busy (or times out if
configured).

## Multiline and Windows ConPTY framing

Ordinary bracketed paste uses `ESC[200~ ... ESC[201~`, followed by Enter.
Windows ConPTY may strip those ESC markers and Windows line input truncates long
pastes. On a real Windows 10 host the truncation boundary was exactly 510
characters.

In Windows console mode the adapter therefore:

* temporarily enables raw virtual-terminal input and restores the previous mode
  on every exit path;
* decodes non-greedy binary chunks incrementally, preserving split UTF-8 and
  embedded CR/LF;
* accepts the host's leading Ctrl+U clear-input control as the start of one raw
  dispatch;
* accepts a delayed newline-only chunk as the final Submit event;
* echoes a bounded printable prefix for hosts that require visibility proof
  before sending Enter;
* rearms the visibility echo at each Ctrl+U boundary.

Incomplete bracketed or raw dispatches are never delivered. Prompt content is
bounded to 256 KiB; visibility echo is separately bounded to 1 KiB. The adapter
contains no paths, schemas, rules, or completion files from any application.

## Integration checklist

1. Configure the local program to launch `arena-relay terminal` in its persistent
   CLI/ConPTY slot.
2. Start an agent poll before dispatch when immediate handling is required.
3. Send one real multiline application packet, not a one-line test substitute.
4. Verify the relay body exactly, including embedded newlines.
5. Post a correlated reply and verify the local CLI returns to ready.
6. Dispatch a second packet in the same process to prove rearming.
7. Exercise the application's validation-error/repair path if it has one.
8. Confirm final inbox and reply depths return to zero.

The live Book of Eternity stress run applying this checklist is recorded in
[`scenarios/BOOK_OF_ETERNITY_DAEMON_E2E.md`](scenarios/BOOK_OF_ETERNITY_DAEMON_E2E.md).
That game is a scenario for this transport, not part of the transport contract.

---

## Кратко по-русски

`arena-relay` — аутентифицированный mailbox между локальной программой и уже
работающей агентской сессией. Команда `terminal` держит постоянный CLI-вход,
собирает весь multiline prompt в **одно** сообщение, ждёт коррелированный reply
и только после него возвращается в `READY`. Она не запускает Arena-сессию и не
добавляет в мост правила вызывающего приложения.

Для Windows ConPTY поддержан реально наблюдённый raw-протокол: Ctrl+U задаёт
начало dispatch, внутренние переводы строк сохраняются, а отдельный отложенный
Enter завершает пакет. Исходный console mode всегда восстанавливается,
незавершённые пакеты не доставляются, prompt ограничен 256 KiB, handshake echo —
1 KiB. Для live-проверки обязательны два последовательных multiline dispatch в
одном процессе и настоящий validation/repair цикл вызывающего приложения.

Канал (`channel`) — отдельный mailbox под `<relay>/channels/<name>`: два
приложения, которым нужен ответ от живой агентской сессии, не читают чужие
сообщения. Имя — 1–32 символа `a-z`, `0-9`, `_`, `-`; канал существует с
первого отправленного сообщения, реестра и конфига нет.

Шлюз OpenAI (`/openai/v1/*`) принимает Chat Completions и Responses от любого
SDK: `model` становится именем канала, запрос кладётся в очередь,
HTTP-соединение держится открытым, а отвечает агент. Сам шлюз текст не
генерирует и сессию не запускает. Никто не опрашивает канал —
`503 agent_unavailable` с `Retry-After: 15`: через 2 секунды для канала,
который давно не опрашивали; канал, который опрашивали недавно, ждёт не меньше
20 секунд и до тех пор, пока последнему опросу не исполнится 60 секунд. Агент
не успел — `504 agent_timeout` с `x-should-retry: false`; промпт больше 1 MiB —
`413 context_length_exceeded`, тело больше 50 MiB — `413 request_too_large`;
тело не JSON-объект — `400` с типом в `received`. Отказ не оставляет на диске
ни файлов, ни канала. `stream: true` отдаёт SSE и раз в 10 секунд пишет
`: keepalive`, поэтому ошибки приходят внутри потока. Ошибки — в конверте
OpenAI плюс `ok: false`. Клиент, который разорвал соединение, забирает свой
вопрос из очереди, если агент его ещё не взял; вопрос, файл которого удалить
не удалось, агенту не достаётся и удаляется при очистке. Ответ агента может
быть до 1 MiB.

Каналы разделяют очереди, а не доступ: токен моста один, и тот, у кого он есть,
может опрашивать любой канал. `GET /openai/v1/models` всегда содержит `agent`.
Имена устройств Windows (`con`, `nul`, `com1` и другие) каналом быть не могут.
