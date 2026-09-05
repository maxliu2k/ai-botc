# Clocktower Arena

A Blood on the Clocktower table where every seat is a different frontier model,
refereed by a human Storyteller through a browser UI.

Twelve model aliases are available; eight are dealt by default. Each seat keeps
its own private, subjective read of the table, talks to other seats in
one-on-one whispers the others never see, argues in public discussion, and
votes. Seats speak aloud through per-model ElevenLabs voices. Behind the town
square, a procedurally generated city renders in a Web Worker.

## Running it

```bash
pip install -r requirements.txt
```

```bash
uvicorn app.botc_server:app --port 8010
```

Then open <http://127.0.0.1:8010/>. There is no `__main__` block — launch it
through uvicorn.

For a run with no API keys and no network calls, POST to `/start` with
`{"use_llm": false}`; every seat is played by the built-in heuristic agent.

## API keys

Keys are read from a `keys/` directory at the repository root, or from the
environment if the variable is set. **`keys/` is gitignored** and must stay that
way — the files in it are live credentials.

| File | Environment variable | Used for |
| --- | --- | --- |
| `keys/openkey.txt` | `OPENROUTER_API_KEY` | Every model, via OpenRouter. The main path. |
| `keys/claudekey.txt` | `ANTHROPIC_API_KEY` | First-party Sonnet / Opus / Haiku |
| `keys/geminikey.txt` | `GEMINI_API_KEY` | First-party Flash / Pro |
| `keys/gptkey.txt` | `OPENAI_API_KEY` | First-party GPT aliases |
| `keys/11key.txt` | `ELEVENLABS_API_KEY` | Voice narration (optional) |

Nine of the twelve aliases are OpenRouter-only and will raise rather than
silently degrade if no OpenRouter key is present. Voice narration is the one
genuinely optional key: without it the arena runs silently.

## Character art

**The role icons are not in this repository, and the UI will show broken images
until you supply them.** Everything else works -- the game, the voices, the 3D
backdrop -- only the token art is missing.

They are left out deliberately. The icons are The Pandemonium Institute's
original visual assets, and [TPI's Terms of
Use](https://bloodontheclocktower.com/pages/terms-of-use) state you are "not
permitted to commercialise, monetise, or distribute the original visual assets
for Blood on the Clocktower", nor to "incorporate them into any digital tool or
app, online or otherwise". That rules out shipping them here regardless of
whether the project makes any money. The same policy does approve "use of the
original visual assets for your own personal use, fan art, or other creative
personal projects" -- so obtaining a copy for your own local install is fine.
Each user fetching their own copy is the arrangement the policy allows; this
repo redistributing them is not.

`ccc.png` **is** included: that is TPI's Community Created Content badge, which
the [Community Created Content
Policy](https://bloodontheclocktower.com/pages/community-created-content-policy)
explicitly grants permission to use.

### What to put where

Drop the files in `app/static/botc/`. The UI builds each path as
`/assets/<character_id>_<g|e>.webp`, where `g` is the good-team recolour and `e`
the evil one -- so `baron_g.webp`, `baron_e.webp`, and so on. Every role needs
both, because a role's alignment can change mid-game.

Twenty-two roles, the Trouble Brewing script:

| | |
| --- | --- |
| **Townsfolk** | `washerwoman` `librarian` `investigator` `chef` `empath` `fortuneteller` `undertaker` `monk` `ravenkeeper` `virgin` `slayer` `soldier` `mayor` |
| **Outsiders** | `butler` `drunk` `recluse` `saint` |
| **Minions** | `poisoner` `spy` `scarletwoman` `baron` |
| **Demon** | `imp` |

Plus one more, `custom.webp` -- the generic gold squiggle shown for a role the
UI does not recognise. That makes 45 files in total (22 x 2, plus `custom`).

Source them from the official Blood on the Clocktower app or the official
online Grimoire, both of which serve the current icon set. Save each at roughly
400x400 with transparency.

### Check what you are missing

```bash
python -c "
import pathlib
d = pathlib.Path('app/static/botc')
roles = 'washerwoman librarian investigator chef empath fortuneteller undertaker monk ravenkeeper virgin slayer soldier mayor butler drunk recluse saint poisoner spy scarletwoman baron imp'.split()
want = [f'{r}_{a}.webp' for r in roles for a in ('g','e')] + ['custom.webp']
missing = [f for f in want if not (d / f).exists()]
print(f'{len(want)-len(missing)}/{len(want)} present')
print('missing:', ' '.join(missing) if missing else 'none')
"
```

## Running local models (Ollama)

Eight seats run the **same** local model. Duplicating one model rather than
running eight different ones is deliberate: the weights load once and stay
resident, instead of Ollama swapping a multi-GB file between every turn.

```bash
ollama pull qwen3.5:9b
ollama serve
```

The eight seats are already the default lineup, so pressing **5** deals them.
Verify the tag against `ollama list`; override with `BOTC_LOCAL_MODEL` if the
registry names it differently.

### The rainbow table

Seats are named for colours, so the models address each other as "Blue" or
"Magenta" rather than by a model name that is identical for all eight. Each
carries a distinct persona -- with the same weights, the same prompt and the
same temperature, eight seats otherwise converge on near-identical phrasing and
every bluff reads the same. The persona is the only thing making them play like
different people.

| Seat | Colour | Manner |
| --- | --- | --- |
| `Red` | #e6314a | Blunt and forward |
| `Orange` | #ef7f1a | Warm and talkative |
| `Yellow` | #e3c317 | Cheerful and a little scattered, but you remember exactly what people claimed and you bring up old contradictions at awkward moments. |
| `Green` | #3aad4e | Steady and evidence-driven |
| `Cyan` | #17aebc | Precise and a little cold |
| `Blue` | #3070d4 | Calm and organised |
| `Purple` | #8b3fd4 | Quiet and watchful |
| `Magenta` | #d6339c | Contrarian and provocative |

Personas describe *how* a seat argues, never what it knows and never its
alignment -- the game deals that. A persona that leaked team information would
hand the table a free read.

Each seat's colour is its identity throughout the UI: the avatar tile is a dark
tint of it, the nametag is drawn in it, and the Qwen logo is painted in it via a
CSS mask (the mask uses the image's alpha as a stencil, so it works whatever
colours the source file contains).

**Supply `app/logos/qwen.png`.** It is not shipped. Any square image with
transparency works -- only its alpha channel is used, since the colour comes
from the mask. Without it each seat falls back to a text badge.

### Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `BOTC_LOCAL_MODEL` | `qwen3.5:9b` | Model all eight local seats use |
| `OLLAMA_BASE_URL` | `http://localhost:11434/v1` | Ollama's OpenAI-compatible endpoint |
| `BOTC_LOCAL_TIMEOUT` | `1800` | Per-call timeout, seconds |
| `BOTC_LOCAL_MAX_TOKENS` | `1200` | Output ceiling for local calls |
| `BOTC_TALK_TIMEOUT` | `90` | Private-talk / discussion call timeout |
| `BOTC_REFLECT_TIMEOUT` | `240` | Belief-grimoire call timeout |
| `BOTC_BELIEF_BASE` / `BOTC_BELIEF_PER_SEAT` | `3000` / `200` | Grimoire token ceiling |
| `BOTC_SKIP_REFLECT` | unset | Set to `1` to disable grimoires entirely |

`BOTC_LOCAL_MAX_TOKENS` is applied automatically: callers ask for budgets sized
for a frontier model (up to 4,400 tokens), which on a CPU at single-digit
tokens/sec would be a twenty-minute call. Local requests are clamped to it.

**The timeout defaults are tuned for cloud models and will not work locally.** A
grimoire at a full table is ~5,400 tokens; at single-digit tokens/sec that is
roughly 18 minutes against a 240-second timeout, so every reflect times out and
seats play with permanently empty memory. Raise the timeouts, or turn reflects
off:

```bash
BOTC_SKIP_REFLECT=1 BOTC_TALK_TIMEOUT=600 BOTC_REFLECT_TIMEOUT=1800 OLLAMA_KEEP_ALIVE=-1 OLLAMA_NUM_PARALLEL=1 uvicorn app.botc_server:app --port 8010
```

Expect a day cycle in tens of minutes with reflects off, and several hours with
them on. This is an overnight-batch setup, not something to watch live.

## Layout

```
app/
  botc.py            engine — roles, night order, win conditions
  botc_agents.py     LLM seat agents (speak / nominate / vote / night / reflect)
  botc_server.py     FastAPI app + the entire browser UI, inline
  avalon.py          provider client layer — call_model_json, streaming, usage
  model_registry.py  alias -> provider model ID tables
  static/botc/       3D city Web Worker (role art goes here -- see above)
  logos/             per-model seat avatars
  test_botc.py       engine tests
keys/                gitignored; see above
```

`botc_server.py` holds the UI as one inline HTML string rather than separate
asset files. It is a large module for that reason.

`avalon.py` is the shared provider client — `call_model_json`,
`stream_model_text`, and usage accounting all live there. It also still carries
the Avalon game logic it was named for, which this project does not use; see
Provenance.

## Tests

No pytest dependency. The suite is plain `test_*` functions:

```bash
python -c "import inspect, asyncio, app.test_botc as t; [ (asyncio.run(f()) if inspect.iscoroutinefunction(f) else f()) for n,f in inspect.getmembers(t, inspect.isfunction) if n.startswith('test_') ]; print('ok')"
```

## Provenance

Extracted from a larger multi-mode arena that also hosted Mafia, Secret Hitler,
and Avalon. The extraction dropped `mafia.py`, `mafia_memory.py`,
`secret_hitler.py`, the multi-mode `server.py`, and `db.py` (a SQLite layer only
the seminar mode used). `agents.py` shrank from ~148KB of seminar-orchestration
machinery to the ~90-line `model_registry.py`, because the Clocktower code
referenced exactly four tables from it.

`avalon.py` came across whole and is the one piece of remaining dead weight: the
Clocktower arena uses nine symbols from it, all in the provider-client layer,
but the Avalon game logic still ships alongside them. Splitting the two is the
obvious next cleanup and was deliberately not attempted here — the engine tests
would not catch a subtle break in the client layer.
