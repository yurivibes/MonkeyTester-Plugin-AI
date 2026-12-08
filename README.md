# MonkeyTester-Plugin-AI

Runs a vision model on your Mac so that MonkeyTester
can understand screenshots from your phones. It has three providers:

- **Local** (the default): Qwen2.5-VL through a private copy of Ollama. With Local selected,
  everything stays on your machine.
- **Remote server**: forwards each request to an OpenAI-compatible model server at an address
  you enter, for example llama.cpp's `llama-server` on a GPU machine. Screenshots go to that
  server. See [Remote server](#remote-server).
- **GitHub Copilot**: the service signs in to your GitHub account and forwards each request to
  Copilot's vision models (GPT-4o by default). With Copilot selected, **screenshots are sent to
  GitHub's Copilot API**. See [GitHub Copilot](#github-copilot).

Everything it installs goes in a `.runtime/` folder inside this project. It won't touch any
Ollama you already have, and deleting the folder removes it.

To learn how it works, see [ARCHITECTURE.md](ARCHITECTURE.md). For the HTTP contract, see [API.md](API.md).

## Install

The code uses only the Python standard library, so there is no `pip install` step.

| Dependency | Why | Where |
|---|---|---|
| Python 3.9 or newer | everything | macOS: comes with the Xcode command line tools (`xcode-select --install`); Linux: the OS package `python3` |
| macOS on Apple silicon | `setup` and `serve` (Ollama with Metal, `sips` for resizing) | Linux and Intel Macs can run the tests and `status`, not the service |
| 16GB of memory or more | the default model (8GB works with the smaller model, see [Settings](#settings)) | for `serve` |
| About 8GB of free disk space | Ollama and the model in `.runtime/` | for `setup` |

Ollama is **not** a dependency to install: `setup` downloads its own pinned copy into
`.runtime/` (see below). Don't install it with Homebrew or Nix for this project.

```bash
git clone <repo-url> MonkeyTester-Plugin-AI
cd MonkeyTester-Plugin-AI
```

### With Nix (macOS or Linux)

Needs Nix with flakes enabled (`experimental-features = nix-command flakes` in
`~/.config/nix/nix.conf`). Run these from the repo root, because `.runtime/` lives in the
checkout (or set `MTAI_RUNTIME_DIR`):

```bash
nix run .#tests            # the unit tests (any OS)
nix run . -- setup         # = bin/monkeytester-ai setup (Apple silicon)
nix run . -- serve         # = bin/monkeytester-ai serve
nix develop                # a shell with python3
```

### Without Nix

**macOS:** `python3 --version`; if it's missing, run `xcode-select --install`.

**Debian / Ubuntu (tests only):** `sudo apt-get install -y python3`

### Verify

```bash
python3 --version                       # 3.9 or newer
python3 -m unittest discover tests      # or: nix run .#tests
```

The tests use a fake Ollama, a fake GitHub and a fake remote server, so they download
nothing and work on Linux too. On a Mac, continue with Setup to install the model.

## Setup

From this folder:

```bash
bin/monkeytester-ai setup
```

This downloads Ollama and the model (about 6GB) and verifies both. You can safely rerun it.

Then start the service and leave it running:

```bash
bin/monkeytester-ai serve
```

In a second terminal, check that it can see:

```bash
bin/monkeytester-ai ask tests/fixtures/target.png \
  'Find the red rectangle. Return ONLY JSON: {"found": true/false, "coordinates": [x, y], "bbox": [x1, y1, x2, y2]}'
```

`coordinates` should be close to `[585, 1280]`, the center of the rectangle in that image.

## Connect MonkeyTester

How you start the service depends on where MonkeyTester runs.

MonkeyTester talks to this service as its `AI` test plugin. You add it on the MonkeyTester
viewer's **Plugins** page, in the **Test Plugins** section, and everything else is set in the
**Configure** panel of the AI row there: the vision provider, the model (the panel lists the
models installed here with `GET /models` and switches with `POST /config`), the remote server,
the GitHub Copilot sign-in and the plugin name. This service owns those choices; the `model`
field of a chat request is ignored, and the service answers with the selected model.

MonkeyTester's **Plugins** page shows a **Documentation** link under this plugin's address: it
opens this README, which the service renders at `GET /docs` (see API.md). The service reads
README.md from the checkout it runs from, so keep the file there; if it's missing, `/health`
stops advertising `docs` and the link disappears.

You can rename the plugin: the **Name** field in this plugin's **Configure** panel on
MonkeyTester's **Plugins** page changes the name the service reports (`POST /config
{"name": ...}`, see API.md → Plugin name). A name is 1–64 **uppercase** letters, digits, `_` or `-`,
starting with a letter or digit; a lowercase name is refused. It is saved in
`.runtime/settings.json` and survives restarts; **Reset to default** brings back
`AI`. MonkeyTester still recognises the plugin as this AI plugin whatever it is
called. A lowercase name saved by an older version is uppercased when the service starts, and a
saved old default (`monkeytester-ai` or `MONKEYTESTER-AI`) becomes `AI`.

Tests call the plugin by its name, like a built-in command. The vision steps and the plugin's one
action (switching the model) are all written under it:

```
AI: VERIFY the login screen is shown
AI: CLICK Login
AI: INPUT Search field at the top of the screen "hello"
AI: set-model model=qwen2.5vl:3b-q4_K_M
```

The three vision steps are also advertised in `/health` as `commands` (one constant,
`COMMANDS` in `monkeytester_ai/gateway.py`), so MonkeyTester's **Record test** on the Devices page
can turn recorded taps, typed text and checks into these steps:

| Command | Usage | Recorded action |
|---|---|---|
| `CLICK` | `<element description>` | `tap` |
| `INPUT` | `<field description> "<text>"` | `text` |
| `VERIFY` | `<what must be on screen>` | `check` |

See API.md → Step commands. MonkeyTester's runner also accepts `AI: CLICK <element> TIMES <n>`,
which finds the element once and taps it n times (1–10), for gestures like a triple tap. That
form is handled by the runner and is not part of the `commands` list.

(This replaces the bare `VERIFY:` / `CLICK:` / `INPUT:` steps and the old
`PLUGIN: monkeytester-ai set-model ...` form. If you renamed the plugin, use the new name, e.g.
`VISION: CLICK Login`.) Only the plugin name is uppercase: the CLI
(`bin/monkeytester-ai`), the login service and the `.runtime/` paths are unchanged.

### MonkeyTester for Mac

The app includes this service and runs it for you, so there's nothing to connect. Open **Window > Tool Status** and click **Set Up Vision Model** to download the model once.

### MonkeyTester on the same Mac, without the app

Run `bin/monkeytester-ai serve`, then on MonkeyTester's **Plugins** page, in the **Test
Plugins** section's **Add** row, enter:

| Field | Value |
|---|---|
| Address | `http://127.0.0.1:8091` |
| Pairing token | Leave empty, unless you set `MTAI_TOKEN` |

The service reports its own name (`AI`), so there is no name to enter. Before it saves
anything, MonkeyTester checks that `/health` reports this plugin and that `/config` accepts the
token.

### MonkeyTester on another machine

Create a token and listen on the network:

```bash
export MTAI_TOKEN=$(openssl rand -hex 32)
echo $MTAI_TOKEN
bin/monkeytester-ai serve --lan
```

Then on MonkeyTester's **Plugins** page, in the **Test Plugins** section's **Add** row, enter:

| Field | Value |
|---|---|
| Address | `http://<mac-ip>:8091`, for example `http://192.168.1.20:8091` |
| Pairing token | The token |

The address is only an example; use your Mac's. You can change the token later in the AI row's
**Configure** panel (**Plugin** section).

`--lan` refuses to start without `MTAI_TOKEN`: on the network the token is mandatory, on
`127.0.0.1` it is optional. Traffic isn't encrypted, so only do this on a network you trust.
See [SECURITY.md](SECURITY.md) for the threat model, token setup and what is not covered.

When the plugin is added, its row shows its status; the
[`ask` check](#setup) above confirms that the model answers.

## Remote server

Use this when the model runs on another machine: typically llama.cpp's `llama-server` (or vLLM, or
another Ollama's `/v1`) on a box with a GPU, e.g. `http://192.168.1.10:8080` (an example address;
use your server's). Choose **Remote** as the vision provider in the AI row's **Configure**
panel on MonkeyTester's **Plugins** page; the controls map to `POST /config` keys (see
[API.md](API.md)):

- **Remote server address** (`remote_url`): `http(s)://host:port`, optionally with a path. A trailing `/`, `/v1`
  or `/v1/chat/completions` is stripped. The address is only saved if `GET <address>/v1/models`
  answers within 5 seconds, and the model list comes from there.
- **Remote model** (`remote_model`): one of the ids that server lists.
- **Resize screenshots for Qwen2.5-VL** (`remote_resize`, on by default): runs the same resize,
  system hint and coordinate rescale as Local. Keep it on when the remote model is Qwen2.5-VL
  (it answers in pixels of the resized image). Turn it off for models that answer in pixels of
  the image they were sent (GPT-class, Gemma, most others); then the request goes through
  unchanged except for the model, like Copilot.
- **API key** (`remote_api_key`, optional): for a server started with `--api-key`. It is sent as
  `Authorization: Bearer <key>` to that server only, stored in `.runtime/remote.json` (mode 600;
  `MTAI_REMOTE_CONFIG` moves it) and is write-only: no route returns it, you only see whether one
  is set and its last four characters. A server that refuses the key gets
  "the remote server rejected the API key".

Clearing the address switches back to Local. `/health` reports a remote provider as ready when an
address and a model are set; it never contacts the remote server. Traffic to the remote server is
plain HTTP unless you give an `https://` address.

## GitHub Copilot

The AI row's **Configure** panel on MonkeyTester's **Plugins** page can switch the vision
provider to GitHub Copilot. The sign-in is
GitHub's device flow, run by this service (`POST /copilot/device/start` and `/copilot/device/poll`,
see [API.md](API.md)): you enter a short code at `github.com/login/device`, and the service checks
that the account really has Copilot before it stores anything. The sign-in is kept in
`.runtime/copilot.json` (mode 600; `MTAI_COPILOT_CONFIG` moves it) and no route ever returns it.
Signing out (`POST /copilot/remove`) deletes it and switches back to Local.

Be aware of what this path is:

- With Copilot selected, every screenshot MonkeyTester asks about goes to GitHub.
- It uses the OAuth client of GitHub's own editor plugins and sends editor headers, because there
  is no official public Copilot API. GitHub can change or block this at any time, and then the
  Copilot provider stops working until this code is updated. Local is unaffected.
- Copilot requests are passed through unchanged except for the model: no resizing and no
  coordinate rescaling, because GPT-class models answer in pixels of the image they were sent.

The provider, the model of each provider and the remote address and resize switch are saved in
`.runtime/settings.json` and survive restarts.

## Start it automatically at login

```bash
bin/monkeytester-ai service install
```

For network access, export `MTAI_TOKEN` first and run `service install --lan` (it refuses
without a token). The token is written to the LaunchAgent plist's `EnvironmentVariables`
(`MTAI_TOKEN` key, file mode 600). The service runs with the settings in your shell at the
time you install it, so reinstall it to change them.

To turn it off:

```bash
bin/monkeytester-ai service uninstall
```

## Commands

Run these as `bin/monkeytester-ai <command>`.

| Command | What it does |
|---|---|
| `setup` | Installs Ollama and the model |
| `serve [--lan]` | Runs the service until you press Ctrl-C |
| `status [--json]` | Shows what's installed and running. `--json` prints one object for programs, and exits 1 until setup has been done |
| `ask <image> "<question>"` | Asks the running service about a PNG or JPEG. If the service uses a token, export `MTAI_TOKEN` first |
| `service install [--lan]` | Starts the service now and at every login |
| `service uninstall` | Stops that and removes it |
| `clean [--yes]` | Deletes `.runtime/` and the login item, including the Copilot sign-in, the remote API key and the saved model choice. You'd need to run `setup` again. Refuses while a `serve` started by hand is running; stop it first |

## Settings

Set these as environment variables, for example `MTAI_PORT=9000 bin/monkeytester-ai serve`.

| Variable | Default | What it does |
|---|---|---|
| `MTAI_MODEL` | `qwen2.5vl:7b-q4_K_M` | The **starting** Local selection, used until something is saved in `.runtime/settings.json`. The AI plugin's Configure panel in MonkeyTester can switch the model later through the config API without restarting; only models already installed in `.runtime/` can be picked. If a saved model is no longer installed, the service falls back to `MTAI_MODEL`. For Macs under 16GB, use `qwen2.5vl:3b-q4_K_M` (3.2GB) and rerun `setup` |
| `MTAI_TOKEN` | None | The password clients must send (`Authorization: Bearer` or `X-Plugin-Token`) on every route except `/health`. **Mandatory with `--lan`** (any non-loopback bind): `serve --lan` and `service install --lan` refuse to start without it. Optional on the default `127.0.0.1` bind. Never passed to Ollama, `sips` or `curl` |
| `MTAI_PORT` | `8091` | The port MonkeyTester connects to |
| `MTAI_OLLAMA_PORT` | `11435` | Ollama's private port |
| `MTAI_MAX_PIXELS` | `1000000` | The largest image the model sees. Raising it can help with tiny icons but is slower and uses more memory. Stay under about 3M |
| `MTAI_RUNTIME_DIR` | `.runtime` | Where everything is stored, including `settings.json`, `copilot.json` and `remote.json` |
| `MTAI_COPILOT_CONFIG` | `<runtime>/copilot.json` | Where the GitHub Copilot sign-in is stored |
| `MTAI_REMOTE_CONFIG` | `<runtime>/remote.json` | Where the remote server's API key is stored |
| `MTAI_GITHUB_URL`, `MTAI_GITHUB_API`, `MTAI_COPILOT_API` | GitHub's | Base URLs for the Copilot sign-in and API. Only for tests against a fake GitHub |

Set `MTAI_MODEL` the same way for `setup`, `serve` and `service install`; it only picks
where the service starts, a later switch in MonkeyTester doesn't need any of them rerun.
`serve` still needs Ollama and the `MTAI_MODEL` model installed even when Copilot or a remote
server is selected.

## Troubleshooting

Logs are in `.runtime/logs/`: `ollama.log` for the model, and `service.log` when it runs at login.

| Problem | Fix |
|---|---|
| `Ollama is not installed` or `<model> is not installed` | Run `setup` |
| `Port 11435 is already in use` | A previous run may still be alive. Find it with `lsof -i :11435` and stop it, or set `MTAI_OLLAMA_PORT` |
| `Address already in use` on start | Something's on port 8091, possibly the login service. Check `status`, or set `MTAI_PORT` |
| `401` from `ask` or MonkeyTester | The token doesn't match. Check `MTAI_TOKEN` and the AI plugin's pairing token in MonkeyTester |
| `503 model backend unavailable` | Ollama is down or restarting. Check `ollama.log` |
| `503 GitHub Copilot is not signed in` | Copilot is selected but the sign-in is gone. Sign in again in the AI plugin's Configure panel, or switch to Local |
| Copilot `401`/`403` `upstream_error` | GitHub refused the sign-in (Copilot subscription ended, token revoked, or GitHub changed the editor API). Remove and sign in again |
| `could not reach <address>/v1/models` | The remote server is off, the address or port is wrong, or it isn't OpenAI-compatible. Try `curl <address>/v1/models` from the Mac |
| `the remote server rejected the API key` | The remote server needs a key (`--api-key`) and none or the wrong one is set. Replace the key |
| `503 remote server ... unavailable` | The remote server went away after it was set up. Start it, or switch to Local |
| MonkeyTester can't add the plugin (unreachable or token rejected) | It waits only 5 seconds for `/health` and `/config`. Check the address and port, that the service runs (`status`), and that the pairing token matches `MTAI_TOKEN` |
| The first vision step after a long pause is slow | The model unloads after 30 minutes idle and reloads on the next request. `status` shows whether it is loaded |
| Other machines can't connect | Confirm you used `--lan`, and that the macOS firewall allows incoming connections for Python |
| Digest error | Ollama republished the model. If you trust the new version, update the pin in `monkeytester_ai/config.py` |
| Slow answers or heavy swapping | Close memory-heavy apps such as Xcode, or use the smaller model |
| Taps land in the wrong place | Run the `ask` check above. If that's right, the problem is with that screen, not the setup |

## Limitations

- It has only been tested on a generated image so far, not real app screens or a real device.
- The model can be too agreeable, for example calling a plain red rectangle a "red button".
  Write test descriptions as specifically as you can.
- It handles one request at a time, so parallel test runs wait in line.
- MonkeyTester's loaded-model display won't reflect this service.

## Running the tests

```bash
python3 -m unittest discover tests      # or: nix run .#tests
```

These work on Linux too, and use a fake Ollama, a fake GitHub/Copilot server and a fake
OpenAI-compatible remote server, so they don't download anything or contact GitHub. They don't
check the real model's answers; the `ask` check above does that.
