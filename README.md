# FoundryProxy

A small local proxy that lets normal **Anthropic** and **OpenAI** API clients use your company's **Azure AI Foundry** models. That covers Claude Code, the Codex CLI, the SDKs and your own scripts. It signs in with your Entra ID (`az login`) instead of a personal API key. It runs in Docker, or without Docker on Linux, macOS and Windows, and only this machine can reach it.

> **Status:** built, with an automated test suite that runs against a simulated Foundry. It has not been checked yet against a real Foundry tenant, or on a real Mac or Windows PC.

## Contents

1. [What it is and how it works](#1-what-it-is-and-how-it-works)
   - [How a request flows](#how-a-request-flows)
   - [What you need before you start](#what-you-need-before-you-start)
   - [The two settings files](#the-two-settings-files)
2. [Running it in Docker](#2-running-it-in-docker)
   - [What you need for Docker](#what-you-need-for-docker)
   - [Start it in Docker](#start-it-in-docker)
   - [Everyday Docker commands](#everyday-docker-commands)
   - [What the container uses from your machine](#what-the-container-uses-from-your-machine)
   - [Docker behind a proxy server](#docker-behind-a-proxy-server)
   - [Docker Desktop on macOS and Windows](#docker-desktop-on-macos-and-windows)
3. [Running it without Docker](#3-running-it-without-docker)
   - [The launcher: scripts/run_local.py](#the-launcher-scriptsrun_localpy)
   - [How it differs from Docker](#how-it-differs-from-docker)
4. [Linux (without Docker)](#4-linux-without-docker)
5. [macOS (without Docker)](#5-macos-without-docker)
6. [Windows (without Docker)](#6-windows-without-docker)
7. [Testing](#7-testing)
   - [Is my proxy working?](#is-my-proxy-working)
   - [The smoke test against your real Foundry](#the-smoke-test-against-your-real-foundry)
   - [The automated test suite](#the-automated-test-suite)
8. [Connecting your apps](#8-connecting-your-apps)
   - [Claude Code](#claude-code)
   - [Codex CLI](#codex-cli)
   - [Anthropic SDK](#anthropic-sdk)
   - [OpenAI SDK](#openai-sdk)
9. [Client API keys](#9-client-api-keys)
10. [Signing in to Azure (AUTH_MODE)](#10-signing-in-to-azure-auth_mode)
    - [Recipes, one per mode](#recipes-one-per-mode)
    - [Giving access: the role assignment](#giving-access-the-role-assignment)
    - [Machines with no browser](#machines-with-no-browser)
11. [Models: models.yaml](#11-models-modelsyaml)
    - [Add a model](#add-a-model)
12. [Settings reference: .env](#12-settings-reference-env)
13. [Corporate networks](#13-corporate-networks)
    - [Certificates](#certificates)
    - [Proxy server](#proxy-server)
14. [Endpoints and how the proxy behaves](#14-endpoints-and-how-the-proxy-behaves)
15. [Logs](#15-logs)
16. [Troubleshooting](#16-troubleshooting)
    - [Start here: foundryproxy-doctor](#start-here-foundryproxy-doctor)
    - [Common problems](#common-problems)
17. [Project layout](#17-project-layout)
18. [Developer setup](#18-developer-setup)

---

## 1. What it is and how it works

Your company has Claude and GPT models deployed in Azure AI Foundry. Tools such as Claude Code and the Codex CLI expect to talk to Anthropic or OpenAI directly with an API key. They don't know about Azure sign-in or Foundry's URLs.

FoundryProxy sits in between, on your own machine:

- **It speaks both APIs.** It offers the normal Anthropic API (`/v1/messages`) and OpenAI API (`/v1/chat/completions`, `/v1/responses`, `/v1/embeddings`) on `http://127.0.0.1:8080`. Your tools only need their "base URL" changed.
- **It signs in to Azure for you.** It uses your `az login` or another Entra ID sign-in, and adds a fresh Azure token to every request. No Foundry API keys are used.
- **It routes by model name.** A small file, `models.yaml`, says which model names your tools may ask for and which Foundry deployment each one goes to.
- **It locks the door.** Every client needs a proxy key that you make up yourself, so other programs on your machine can't use your Foundry access. It only listens on `127.0.0.1`.
- **It works on company networks.** It handles HTTPS inspection with company CA certificates and outbound proxy servers.

### How a request flows

```
 Claude Code / Codex / SDK                FoundryProxy (127.0.0.1:8080)                     Azure AI Foundry
 ─────────────────────────                ─────────────────────────────                     ────────────────
 POST /v1/messages          ──────────▶   1. checks the proxy key (x-api-key or Bearer)
 model: "sonnet"                          2. looks up "sonnet" in models.yaml
 x-api-key: fp-...                        3. swaps the model name for the deployment name
                                          4. removes your proxy key, adds an Azure token   ──▶  .../anthropic/v1/messages
                                          5. goes through your company proxy / CAs if set
                            ◀──────────   6. streams the answer back unchanged             ◀──
```

Your proxy key never leaves your machine. Prompts and answers are not logged unless you turn that on for debugging.

### What you need before you start

These are the same wherever you run it:

1. **A Foundry deployment.** In the [Azure AI Foundry portal](https://ai.azure.com), open your project > "Models + endpoints". Note each deployment's **name** and the resource's **endpoint**, e.g. `https://my-foundry.services.ai.azure.com`.
2. **Access to it.** Your Azure account (or service principal) needs the **Cognitive Services User** role on the Foundry resource. See [Giving access: the role assignment](#giving-access-the-role-assignment).
3. **The Azure CLI** (`az`), for `az login`. Install steps are in each platform's section.
4. **This project's folder** on your machine.

Then pick one way to run it:

| | Choose this when |
|---|---|
| [Docker](#2-running-it-in-docker) | you have Docker. This is the main way, and it's the same everywhere |
| [Linux](#4-linux-without-docker), [macOS](#5-macos-without-docker) or [Windows](#6-windows-without-docker) without Docker | you can't or don't want to use Docker. You need Python 3.12; the launcher does the rest |

### The two settings files

Both ways use the same two files, made from the examples. Every setting is explained inside them:

- **`.env`** (from [env.example](env.example)): your client keys, how to sign in to Azure, the default Foundry endpoint, company network settings. See [Settings reference: .env](#12-settings-reference-env).
- **`models.yaml`** (from [models.example.yaml](models.example.yaml)): the model names your tools can use and where each lives. See [Models: models.yaml](#11-models-modelsyaml).

At a minimum you set `PROXY_API_KEYS` and `FOUNDRY_DEFAULT_ENDPOINT` in `.env`, and one model in `models.yaml`.

---

## 2. Running it in Docker

### What you need for Docker

- **Docker Engine with the Compose plugin.** Check with `docker compose version`. On Linux, follow the [Docker Engine install guide](https://docs.docker.com/engine/install/). On macOS and Windows, see [Docker Desktop on macOS and Windows](#docker-desktop-on-macos-and-windows).
- **The Azure CLI on the machine itself**, not in the container, for `az login`. See the install line for [Linux](#4-linux-without-docker), [macOS](#5-macos-without-docker) or [Windows](#6-windows-without-docker).
- **Bash and curl** for the helper scripts. Every Linux and macOS machine has them.
- **On a company network with a proxy server:** the Docker daemon may need its own proxy setting to download the base image. See [Docker behind a proxy server](#docker-behind-a-proxy-server).

### Start it in Docker

Run these in a terminal, in this project's folder:

```bash
# 1. Only on a company network that inspects HTTPS: save its CA certificates into certs/
scripts/fetch-corp-certs.sh

# 2. Settings. Both files explain every setting; start at the top of each.
cp env.example .env                      # then set PROXY_API_KEYS and FOUNDRY_DEFAULT_ENDPOINT
cp models.example.yaml models.yaml       # then follow "ADD A MODEL IN 3 STEPS" at its top

# 3. Sign in to Azure on this machine (the container uses your ~/.azure)
az login

# 4. Build and start
scripts/compose.sh up -d --build

# 5. Check it (more in "Testing")
curl http://127.0.0.1:8080/healthz       # {"status":"ok"}
scripts/smoke.sh                         # 4 real requests to Foundry
```

Then [connect your apps](#8-connecting-your-apps).

### Everyday Docker commands

`scripts/compose.sh` runs `docker compose` for this project. It works from any folder, and anything after it goes to `docker compose`:

| Command | What it does |
|---|---|
| `scripts/compose.sh up -d --build` | build (when needed) and start in the background |
| `scripts/compose.sh logs -f` | follow the logs (Ctrl+C stops watching, not the proxy) |
| `scripts/compose.sh restart` | restart, e.g. after changing `.env` or adding certificates |
| `scripts/compose.sh ps` | is it running, and is it healthy? |
| `scripts/compose.sh down` | stop and remove the container |
| `scripts/compose.sh exec -u app foundryproxy foundryproxy-doctor` | run the [doctor](#start-here-foundryproxy-doctor) inside the container |

**Without the wrapper**, run this from the project folder. It's the same thing:

```bash
docker compose --project-directory . -f docker/docker-compose.yml up -d --build
```

The wrapper also does two more things for you:
- It builds the image with your own user ID, so files in `~/.azure` stay yours.
- It adds `PROXY_USERNAME`/`PROXY_PASSWORD` to the build's proxy URL.

**After changing settings:**

| You changed | Do this |
|---|---|
| `models.yaml` | nothing: it's re-read within a few seconds |
| the keys file (`PROXY_API_KEYS_FILE`) | nothing: it's re-read when you save it |
| `.env` | `scripts/compose.sh up -d` (it picks up the new settings) |
| a certificate in `certs/` | `scripts/compose.sh restart` (no rebuild needed) |
| the code, or `requirements.txt` | `scripts/compose.sh up -d --build` |

### What the container uses from your machine

- **Port:** `127.0.0.1:8080` only, so only this machine can reach it. `PORT` and `BIND_ADDRESS` in `.env` change this. The proxy warns if `BIND_ADDRESS` isn't a loopback address.
- **`~/.azure`:** your `az login`. It's mounted read-write because `az` refreshes its tokens. The container's `app` user has your user ID.
- **`models.yaml`:** read-only.
- **`certs/`:** read-only, your company CA certificates. They're checked at every start.
- **`secrets/`:** read-only, for service principal certificates and secret files. In `.env`, write them as `secrets/<name>`.
- **A `msal-cache` volume:** the `device_code` sign-in, kept across restarts. Treat it like a password.

Commands inside the container should run as the `app` user, so files keep the right owner. For example: `scripts/compose.sh exec -u app foundryproxy az account show`.

### Docker behind a proxy server

There are three separate things that may need the proxy. Set your proxy in `.env` first (see [Proxy server](#proxy-server)).

1. **The running proxy.** It uses `HTTPS_PROXY`, `NO_PROXY`, `PROXY_USERNAME` and `PROXY_PASSWORD` from `.env`. There's nothing else to do.
2. **The image build** (downloading Debian and Python packages). It uses the same `.env` settings, through `scripts/compose.sh`.
   - Set `PROXY_APPLY_TO_BUILD=false` to build without the proxy.
   - The proxy settings and passwords are **not** stored in the image.
   - Debian's mirrors are used over HTTPS, so proxies that only allow `CONNECT` work.
3. **Pulling the base image** (`python:3.12-slim-bookworm`). This is done by the Docker daemon, which doesn't read `.env`. If `docker pull python:3.12-slim-bookworm` hangs or fails, give the daemon its own proxy with a systemd drop-in:

   ```bash
   sudo mkdir -p /etc/systemd/system/docker.service.d
   printf '[Service]\nEnvironment="HTTPS_PROXY=http://proxy.example.com:8080"\nEnvironment="NO_PROXY=localhost,127.0.0.1"\n' \
     | sudo tee /etc/systemd/system/docker.service.d/http-proxy.conf
   sudo systemctl daemon-reload && sudo systemctl restart docker
   docker info | grep -i proxy             # should show your proxy
   ```

   If the proxy needs a login, write it into the URL: `http://user:password@proxy.example.com:8080`. Characters like `@` or `:` in the password must be written as `%40` and `%3A`.

**`~/.docker/config.json`.** Docker also has a per-user `"proxies"` setting in this file. It is **not** needed for FoundryProxy, because the build and the container already get the proxy from `.env`. If you already have one, be aware that Docker adds it to every container you start, including this one:
- If `.env` also sets a proxy, the `.env` value wins.
- If `.env` leaves the proxy empty, the container still gets the `config.json` proxy.

The file looks like this:

```json
{ "proxies": { "default": { "httpsProxy": "http://proxy.example.com:8080", "noProxy": "localhost,127.0.0.1" } } }
```

**A proxy relay on your own machine** (px or cntlm on `127.0.0.1:3128`, for NTLM proxies) works for the build, which uses the host network. The running container can't reach your machine's `127.0.0.1`. Instead:
- set `HTTPS_PROXY=http://host.docker.internal:3128`;
- make the relay accept connections from Docker, e.g. by listening on `0.0.0.0`. That's only safe behind a firewall.

### Docker Desktop on macOS and Windows

The Docker setup is built and tested on Linux. Docker Desktop on macOS and Windows should work the same way, but that hasn't been checked yet. The differences:

- **The commands.**
  - macOS: the commands above work as they are.
  - Windows: `scripts/compose.sh`, `fetch-corp-certs.sh` and `smoke.sh` need bash, so run them in WSL or Git Bash. From PowerShell, use the raw `docker compose --project-directory . -f docker/docker-compose.yml up -d --build` from the project folder instead. Fetch certificates with `py scripts\run_local.py --fetch-certs`.
- **The daemon's proxy:** use Docker Desktop's Settings > Resources > Proxies instead of the systemd drop-in.
- **Company CAs:** Docker Desktop usually trusts the CAs in your system's store for pulling images. FoundryProxy still needs them in `certs/` for its own connections.
- **Your Azure sign-in:** `~/.azure` is your home folder's `.azure` (`%USERPROFILE%\.azure` on Windows).

---

## 3. Running it without Docker

You don't need Docker. The same `.env` and `models.yaml` work for both, so you can switch between them. Each system has its own section below: [Linux](#4-linux-without-docker), [macOS](#5-macos-without-docker) and [Windows](#6-windows-without-docker). This part explains what they share.

### The launcher: scripts/run_local.py

One launcher sets everything up and starts the proxy on every system:

1. **Python.** Any Python 3 can start it. It then finds Python 3.12 itself: the one running it, `py -3.12` on Windows, pyenv's, or `python3.12` on the `PATH`.
2. **`.venv`.** It creates it with Python 3.12 and installs the pinned `requirements.txt`. It redoes that whenever `requirements.txt` or `pyproject.toml` change.
3. **Company networks.** pip uses the proxy server from `.env` and trusts the CAs in `certs/`, so installing works there too.
4. **Start.** It starts the proxy, or runs the command you asked for:

| Command | What it does |
|---|---|
| `run_local.py` | sets up `.venv` when needed, then starts the proxy. Ctrl+C stops it |
| `run_local.py --check` | checks `.env`, `models.yaml`, the keys and the sign-in settings, then exits |
| `run_local.py --doctor` | the [doctor](#start-here-foundryproxy-doctor): certificates, proxy server, endpoints and sign-in, with what to fix |
| `run_local.py --fetch-certs` | saves your company's CA certificates into `certs/`. This is the same as `scripts/fetch-corp-certs.sh`, without bash or openssl |
| `run_local.py --test` | runs the [test suite](#the-automated-test-suite) (installs the test tools into `.venv` first) |
| `run_local.py --setup` | reinstalls into `.venv`, even if nothing changed |

- **Extra options** after the command are passed on, e.g. `--doctor --no-token` or `--fetch-certs --dry-run`.
- **Another settings file:** `--env-file PATH` reads it instead of `.env`.
- **Shortcuts:** `scripts/run-local.sh` (Linux, macOS) and `scripts\run-local` (Windows) do the same as `python scripts/run_local.py`.

### How it differs from Docker

- **Where it listens:** `BIND_ADDRESS:PORT` from `.env`, which is `127.0.0.1:8080` by default. It warns you if other machines could reach that address.
- **Settings:** the proxy reads `.env` itself, and a setting in your shell wins, as with Docker.
  - Relative paths in `.env` are taken from the folder `.env` is in. So `secrets/proxy-password.txt` means this project's `secrets/` folder, here and in Docker alike.
  - Single-quoted values are taken as written, with no `${VAR}` replacement.
- **Certificates:** it trusts your computer's own certificate store, plus the `.crt`, `.pem` and `.cer` files in `certs/`, **without admin rights**. Each platform section shows how to trust a company CA system-wide instead, if you'd rather.
- **Sign-in:** your normal `az login` on this machine is used directly. The `device_code` sign-in is kept in your user's cache folder (listed per platform below).
- **Background running:** each platform has a ready-made example in `examples/background/`.

---

## 4. Linux (without Docker)

**1. Install Python 3.12 and the Azure CLI**

```bash
# Python 3.12, either with pyenv (reads .python-version in this folder) ...
curl -fsSL https://pyenv.run | bash      # then follow its note about your shell, and open a new terminal
pyenv install                            # run in this project's folder
# ... or from your distribution, e.g. Debian/Ubuntu:
sudo apt install python3.12 python3.12-venv

# Azure CLI: see https://learn.microsoft.com/cli/azure/install-azure-cli-linux
# e.g. Debian/Ubuntu:
curl -sL https://aka.ms/InstallAzureCLIDeb | sudo bash
```

**2. Settings, sign-in and start** (in this project's folder)

```bash
cp env.example .env                      # then set PROXY_API_KEYS and FOUNDRY_DEFAULT_ENDPOINT
cp models.example.yaml models.yaml       # then add your models
python3 scripts/run_local.py --fetch-certs   # only on a company network that inspects HTTPS
az login
python3 scripts/run_local.py --check     # first time: sets up .venv (about a minute), then checks everything
python3 scripts/run_local.py             # starts the proxy on http://127.0.0.1:8080; Ctrl+C stops it
```

`scripts/run-local.sh` is a shortcut for `python3 scripts/run_local.py`. Next: [check it works](#is-my-proxy-working) and [connect your apps](#8-connecting-your-apps).

**Paths on Linux**

- Azure sign-in: `~/.azure`
- `device_code` cache: `~/.cache/foundryproxy`

**Trusting a company CA system-wide** (optional; `certs/` is enough for the proxy):

```bash
sudo cp certs/*.crt /usr/local/share/ca-certificates/ && sudo update-ca-certificates   # Debian/Ubuntu
```

**Running in the background:** `examples/background/foundryproxy.service` is a `systemd --user` service, so no root is needed. The steps are at the top of the file:

```bash
mkdir -p ~/.config/systemd/user
cp examples/background/foundryproxy.service ~/.config/systemd/user/   # then edit the two paths in it
systemctl --user daemon-reload && systemctl --user enable --now foundryproxy
journalctl --user -u foundryproxy -f     # logs
```

---

## 5. macOS (without Docker)

**1. Install Python 3.12 and the Azure CLI** (with [Homebrew](https://brew.sh))

```bash
brew install pyenv && pyenv install      # in this project's folder (reads .python-version)
# or: brew install python@3.12
brew install azure-cli
```

**2. Settings, sign-in and start** (in this project's folder)

```bash
cp env.example .env                      # then set PROXY_API_KEYS and FOUNDRY_DEFAULT_ENDPOINT
cp models.example.yaml models.yaml       # then add your models
python3 scripts/run_local.py --fetch-certs   # only on a company network that inspects HTTPS
az login
python3 scripts/run_local.py --check     # first time: sets up .venv (about a minute), then checks everything
python3 scripts/run_local.py             # starts the proxy on http://127.0.0.1:8080; Ctrl+C stops it
```

`scripts/run-local.sh` is a shortcut for `python3 scripts/run_local.py`. Next: [check it works](#is-my-proxy-working) and [connect your apps](#8-connecting-your-apps).

**Paths on macOS**

- Azure sign-in: `~/.azure`
- `device_code` cache: `~/Library/Caches/foundryproxy`

The proxy trusts certificates in your Keychain too. If IT installed the company CA there, `--fetch-certs --from-system --match "Your Company"` copies it into `certs/`.

**Trusting a company CA system-wide** (optional):

```bash
sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain certs/<name>.crt
```

**Running in the background:** `examples/background/com.foundryproxy.plist` is a `launchd` agent that starts when you log in, so no admin is needed. The steps are at the top of the file:

```bash
cp examples/background/com.foundryproxy.plist ~/Library/LaunchAgents/   # then replace /Users/you/FoundryProxy in it
launchctl load -w ~/Library/LaunchAgents/com.foundryproxy.plist
tail -f foundryproxy.log                 # logs, in the project folder
```

---

## 6. Windows (without Docker)

**1. Install Python 3.12 and the Azure CLI**

- **Python 3.12:** the [python.org installer](https://www.python.org/downloads/). Tick "Add python.exe to PATH". Or use [pyenv-win](https://github.com/pyenv-win/pyenv-win) and `pyenv install 3.12.10`.
- **Azure CLI:** `winget install -e --id Microsoft.AzureCLI`, then open a new terminal.

**2. Settings, sign-in and start** (in PowerShell or cmd, in this project's folder)

```powershell
copy env.example .env                    # then set PROXY_API_KEYS and FOUNDRY_DEFAULT_ENDPOINT (e.g. in Notepad)
copy models.example.yaml models.yaml     # then add your models
scripts\run-local --fetch-certs          # only on a company network that inspects HTTPS
az login
scripts\run-local --check                # first time: sets up .venv (about a minute), then checks everything
scripts\run-local                        # starts the proxy on http://127.0.0.1:8080; Ctrl+C stops it
```

- **The shortcut.** `scripts\run-local` works the same from cmd and PowerShell. You can also double-click `scripts\run-local.cmd`.
- **If PowerShell refuses to run scripts,** use `scripts\run-local.cmd`, or run this once: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.
- **Without the shortcut:** `py scripts\run_local.py` is the same.

Next: [check it works](#is-my-proxy-working) and [connect your apps](#8-connecting-your-apps).

**Paths on Windows**

- Azure sign-in: `%USERPROFILE%\.azure`
- `device_code` cache: `%LOCALAPPDATA%\foundryproxy`

**Paths in `.env`.** Write them without quotes, or with forward slashes (`C:/Users/me/key.pem`). Inside "double quotes" a backslash is read as a special character.

The proxy trusts the Windows certificate store too. If IT installed the company CA there, `scripts\run-local --fetch-certs --from-system --match "Your Company"` copies it into `certs/`.

**Trusting a company CA system-wide** (optional): double-click the `.crt` file in `certs\`. Then choose "Install Certificate" > "Current User" (or "Local Machine") > "Place all certificates in the following store" > "Trusted Root Certification Authorities".

**Running in the background:** `examples\background\register-task.ps1` registers a Task Scheduler task that starts the proxy when you log in, so no admin is needed:

```powershell
powershell -ExecutionPolicy Bypass -File examples\background\register-task.ps1
Start-ScheduledTask -TaskName FoundryProxy                       # start it now
Get-Content foundryproxy.log -Wait                               # logs, in the project folder
Unregister-ScheduledTask -TaskName FoundryProxy -Confirm:$false  # remove it
```

---

## 7. Testing

There are three levels:
- [quick checks](#is-my-proxy-working) that your running proxy works;
- a [smoke test](#the-smoke-test-against-your-real-foundry) against your real Foundry;
- the [automated test suite](#the-automated-test-suite) for the code itself.

### Is my proxy working?

Replace `fp-your-key` with one of your `PROXY_API_KEYS`, and `claude-sonnet-4-5` with a name from your `models.yaml`. These work the same whether the proxy runs in Docker or not.

**Linux and macOS** (and Windows in Git Bash or WSL):

```bash
KEY=fp-your-key
curl http://127.0.0.1:8080/healthz                                       # 1. running?   {"status":"ok"}
curl -H "Authorization: Bearer $KEY" http://127.0.0.1:8080/readyz        # 2. signed in to Azure?  "ready"
curl -H "Authorization: Bearer $KEY" http://127.0.0.1:8080/v1/models     # 3. your models
curl http://127.0.0.1:8080/v1/messages -H "x-api-key: $KEY" -H "content-type: application/json" \
  -d '{"model":"claude-sonnet-4-5","max_tokens":50,"messages":[{"role":"user","content":"Say hello"}]}'   # 4. a real answer
```

**Windows (PowerShell):**

```powershell
$h = @{ Authorization = "Bearer fp-your-key" }
Invoke-RestMethod http://127.0.0.1:8080/healthz                          # 1. running?
Invoke-RestMethod http://127.0.0.1:8080/readyz -Headers $h               # 2. signed in to Azure?
(Invoke-RestMethod http://127.0.0.1:8080/v1/models -Headers $h).data     # 3. your models
$body = @{ model = "claude-sonnet-4-5"; max_tokens = 50; messages = @(@{ role = "user"; content = "Say hello" }) } | ConvertTo-Json -Depth 5
Invoke-RestMethod http://127.0.0.1:8080/v1/messages -Method Post -Headers $h -ContentType application/json -Body $body   # 4. a real answer
```

What each step tells you:
1. `healthz` fails: the proxy isn't running. Check the logs.
2. `readyz` returns 503: the Azure sign-in doesn't work yet. The answer says what to do, e.g. run `az login`, or the device code to enter.
3. `/v1/models` returns 401: the key is wrong. If it's empty, `models.yaml` has no models.
4. A failure here has the details in the answer. See [Troubleshooting](#16-troubleshooting).

For a GPT model, step 4 is `POST /v1/chat/completions` with `{"model":"gpt-4o","messages":[{"role":"user","content":"Say hello"}]}`.

### The smoke test against your real Foundry

`scripts/smoke.sh` sends four small requests through your running proxy: Anthropic and OpenAI, each streaming and not. It checks every answer. Each request asks for a tiny answer, so it costs almost nothing.

```bash
scripts/smoke.sh                                         # first Claude and first GPT model in models.yaml
scripts/smoke.sh --anthropic claude-sonnet-4-5 --openai gpt-4o
scripts/smoke.sh --only anthropic                        # when you have no GPT model (or --only openai)
scripts/smoke.sh --url http://127.0.0.1:8090 --key fp-...
```

- **Where it connects:** it reads the port and the first key from `.env`.
- **Exit codes:** `0` when everything passed, `1` when something failed, `2` for bad arguments.
- **Requirements:** bash, curl and python3. On Windows, run it in Git Bash or WSL, or use the PowerShell checks above.

### The automated test suite

The suite needs no Foundry, no Azure account and no network:
- fake Foundry servers and proxies run on your machine;
- the shell scripts run against a stand-in `docker` that records what it was asked to do.

**On Linux and macOS, one command runs everything:**

```bash
scripts/test-all.sh               # unit tests with coverage, then the Docker tests if Docker is there
scripts/test-all.sh --no-docker   # only the unit tests (about 1.5 minutes)
scripts/test-all.sh --docker-only # only the Docker tests (builds the image: several minutes)
```

It uses `.venv` (set it up with `python3 scripts/run_local.py --test` once, or see [Developer setup](#18-developer-setup)). It exits with `0` when everything passed.

**On Windows (or any system without bash):**

```powershell
scripts\run-local --test          # Linux/macOS: python3 scripts/run_local.py --test
```

This runs the unit tests with coverage. Tests that need bash are skipped on Windows.

**What's tested:**

1. **The unit tests: 485 tests**, run with `pytest --cov`. They cover:
   - the proxy itself: config, routing, headers and URLs, every sign-in mode, errors, client keys, logging, the doctor and `--check`;
   - the example files, the shell scripts and `smoke.sh` (against a real proxy in front of a fake Foundry);
   - running without Docker: the `.env` loader, Windows paths, `certs/` without admin rights, the launcher and its wrappers, and the certificate fetcher.

   The run **fails if coverage drops below 95%**. It's 98% now.
2. **The Docker tests: 4 tests**, run with `pytest -m docker`. They're skipped when Docker isn't available. They build the image as `foundryproxy:local`, using your proxy settings, then check that:
   - the container gets healthy and runs as the `app` user, not root;
   - a new CA put in `certs/` is trusted at start-up, without a rebuild;
   - **`scripts/tls-test.sh`** passes. It starts mitmproxy (a TLS-inspecting proxy with its own CA, like a company one), a fake Foundry and the real image. It checks that the CA is trusted, that `HTTPS_PROXY` and `NO_PROXY` are followed, and that requests work end to end, streaming included;
   - **`scripts/test-py313.sh`** passes. It runs the TLS tests under Python 3.13, which is stricter about company CAs, and shows that `TLS_RELAX_X509_STRICT=true` fixes that.

**Running parts on their own:**
- `.venv/bin/pytest` (no coverage)
- `.venv/bin/pytest tests/test_routing.py` (one file)
- `scripts/tls-test.sh`
- `scripts/test-py313.sh`

---

## 8. Connecting your apps

Every app needs two things:
- **the proxy's address**, which is the base URL;
- **one of your proxy keys**, wherever the app wants its API key.

| App type                               | Base URL                   | Key goes in                            |
| -------------------------------------- | -------------------------- | -------------------------------------- |
| Anthropic (Claude Code, Anthropic SDK) | `http://127.0.0.1:8080`    | `x-api-key` or `Authorization: Bearer` |
| OpenAI (Codex CLI, OpenAI SDK)         | `http://127.0.0.1:8080/v1` | `Authorization: Bearer`                |

The `model` an app sends must be a `name` or alias from `models.yaml`. Otherwise, set `default_model` in `models.yaml` so unknown names go to a model you choose.

If your shell has `HTTP_PROXY`/`HTTPS_PROXY` set for your company proxy, add `127.0.0.1,localhost` to `NO_PROXY` in that shell too. Otherwise some apps send their requests for the local proxy to the company proxy.

### Claude Code

Set these in the shell you start `claude` from:

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8080
export ANTHROPIC_AUTH_TOKEN=fp-your-key            # sent as "Authorization: Bearer"
export ANTHROPIC_MODEL=claude-sonnet-4-5           # optional: a name from models.yaml
```

On Windows (PowerShell): `$env:ANTHROPIC_BASE_URL = "http://127.0.0.1:8080"`, and so on.

**Making it permanent:** put the same values in the `"env"` block of `~/.claude/settings.json`:

```json
{ "env": { "ANTHROPIC_BASE_URL": "http://127.0.0.1:8080", "ANTHROPIC_AUTH_TOKEN": "fp-your-key" } }
```

**`ANTHROPIC_API_KEY` works too**, but then Claude Code asks once whether to use that key.

**Model names.** Claude Code asks for its own model names, e.g. `claude-sonnet-4-5-20250929` and a small Haiku model for background tasks. Either:
- add those names as `aliases` in `models.yaml`, or
- set `default_model.anthropic` so they all go to one deployment.

### Codex CLI

Codex reads `~/.codex/config.toml` (`%USERPROFILE%\.codex\config.toml` on Windows). Add a provider for the proxy:

```toml
model = "gpt-4o"                  # a name from models.yaml
model_provider = "foundryproxy"

[model_providers.foundryproxy]
name = "FoundryProxy"
base_url = "http://127.0.0.1:8080/v1"
env_key = "FOUNDRYPROXY_API_KEY"  # the environment variable that holds your proxy key
wire_api = "responses"            # the proxy supports /v1/responses
```

Then run `export FOUNDRYPROXY_API_KEY=fp-your-key` (PowerShell: `$env:FOUNDRYPROXY_API_KEY = "fp-your-key"`) and start `codex`.

### Anthropic SDK

```python
import anthropic

client = anthropic.Anthropic(base_url="http://127.0.0.1:8080", api_key="fp-your-key")
msg = client.messages.create(model="claude-sonnet-4-5", max_tokens=200,
                             messages=[{"role": "user", "content": "Hello"}])
print(msg.content[0].text)
```

Or set `ANTHROPIC_BASE_URL` and `ANTHROPIC_API_KEY` in the environment and use `anthropic.Anthropic()`. The TypeScript SDK takes the same `baseURL` and `apiKey`. Streaming works.

### OpenAI SDK

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="fp-your-key")
r = client.chat.completions.create(model="gpt-4o", messages=[{"role": "user", "content": "Hello"}])
print(r.choices[0].message.content)
```

Or set `OPENAI_BASE_URL=http://127.0.0.1:8080/v1` and `OPENAI_API_KEY`.
- **Supported:** chat completions, the Responses API (`client.responses.create`) and embeddings. Streaming works.
- **Token usage in streams:** pass `stream_options={"include_usage": True}`.

---

## 9. Client API keys

Every client needs a proxy key, so other programs on your machine can't use your Foundry access by accident.

- **Making keys.** You make the keys up yourself. Each person or app should get its own key, so you can remove one without affecting the others:

  ```bash
  python3 -c "import secrets;print('fp-'+secrets.token_urlsafe(32))"      # Windows: py -c "..."
  ```

- **Where they go.** Either:
  - in `.env` as `PROXY_API_KEYS=fp-key1,fp-key2`, or
  - in a file, one key per line (`#` comments allowed), with `PROXY_API_KEYS_FILE=secrets/client-keys.txt` in `.env`.

  You can use both; the keys are combined.
- **No keys, no start.** The proxy refuses to start without at least one key, and says how to make one.

**Rotating keys (replacing one without downtime)** is easiest with a keys file:

1. Add the new key to the file and save it. The proxy re-reads the file within a few seconds, with no restart. On Linux and macOS, `SIGHUP` also triggers it.
2. Switch your apps to the new key.
3. Remove the old key from the file and save it.

Some details:
- **A file that ends up empty** is ignored and the old keys stay. You can't lock yourself out by mistake.
- **Keys in `.env`** need a restart (`scripts/compose.sh up -d`, or stop and start the launcher).

**Safety:**
- Your proxy key never goes to Foundry, because it is swapped for your Azure sign-in.
- Logs only show a short key ID such as `fp-a…3f9c2b1d`, never the key itself.
- A wrong or missing key gets a 401 in the app's own format, and nothing is sent to Foundry.

---

## 10. Signing in to Azure (AUTH_MODE)

The proxy never uses Foundry API keys. It signs in to Azure (Entra ID) and refreshes its token by itself. Pick how with `AUTH_MODE` in `.env`:

| You are on...                                       | `AUTH_MODE`                                                                |
| --------------------------------------------------- | -------------------------------------------------------------------------- |
| your own laptop or desktop, with a browser          | `azure_cli` *(default)*                                                    |
| a machine with no screen or browser                 | `azure_cli` with `az login --use-device-code`, or `device_code`            |
| a "robot" account (service principal) with a secret | `service_principal_secret`                                                 |
| a service principal with a certificate              | `service_principal_cert`                                                   |
| a VM or AKS inside Azure with a managed identity    | `managed_identity`                                                         |
| not sure, or the same `.env` on several machines    | `auto`: it tries service principal, then managed identity, then `az login` |

**General behaviour:**
- **Missing settings:** the proxy refuses to start and names what's missing.
- **Sign-in failures:** clients get a 503 that says what to do.
- **Secrets are never printed.**
- **Company networks:** sign-in goes through the same proxy server and certificates as everything else.

### Recipes, one per mode

**`azure_cli` (default).** Uses your own `az login` on this machine.

```bash
AUTH_MODE=azure_cli
```

- Run `az login` with your **work** account, the one with Foundry access.
- With several subscriptions or tenants, `az login --tenant <tenant-id>` picks the right one.
- In Docker, sign in on the machine, not in the container. The container shares your `~/.azure`.
- When tokens expire after a long time, run `az login` again.

**`device_code`.** For machines without a browser, where you don't want to install the Azure CLI.

```bash
AUTH_MODE=device_code
AZURE_TENANT_ID=<your tenant id>         # optional; az account show --query tenantId
```

When it needs to sign in, the log shows `SIGN-IN NEEDED: open https://microsoft.com/devicelogin and enter the code ABCD1234`. `/readyz` shows the same. Open the page on any device, type the code and sign in. You only do this once, because the sign-in is kept in `AUTH_CACHE_DIR`.

**`service_principal_secret`.** An app identity with a client secret, for servers and shared machines.

```bash
AUTH_MODE=service_principal_secret
AZURE_TENANT_ID=<tenant id>
AZURE_CLIENT_ID=<application (client) id>          # not the Object ID
AZURE_CLIENT_SECRET_FILE=secrets/sp-client-secret.txt   # or AZURE_CLIENT_SECRET=...
```

To create one yourself (if you're allowed to), run `az ad sp create-for-rbac --name foundryproxy`. Its output maps to the settings like this:

| Output field | Setting |
|---|---|
| `tenant` | `AZURE_TENANT_ID` |
| `appId` | `AZURE_CLIENT_ID` |
| `password` | the secret |

Then give it access (see [the role assignment](#giving-access-the-role-assignment)).

**`service_principal_cert`.** The same, with a certificate instead of a secret.

```bash
AUTH_MODE=service_principal_cert
AZURE_TENANT_ID=<tenant id>
AZURE_CLIENT_ID=<application (client) id>
AZURE_CLIENT_CERTIFICATE_PATH=secrets/foundry-sp.pem   # PEM or PFX, with its private key (RSA)
AZURE_CLIENT_CERTIFICATE_PASSWORD_FILE=secrets/sp-cert-password.txt   # only if the file has a password
```

`az ad sp create-for-rbac --name foundryproxy --create-cert` creates one. It prints where it saved the PEM file; copy that file into `secrets/`.

**`managed_identity`.** For a VM, container or AKS pod inside Azure.

```bash
AUTH_MODE=managed_identity
AZURE_CLIENT_ID=<client id>              # only for a user-assigned identity
```

**`auto`.** One `.env` for several machines. It uses the service principal if its settings are filled in, then a managed identity, then `az login`.

**Other settings:**
- **Special clouds** (US Government, China): `AZURE_AUTHORITY_HOST` changes the login server. With `azure_cli`, use `az cloud set` instead.
- **Secrets from files:** `AZURE_CLIENT_SECRET_FILE` and `AZURE_CLIENT_CERTIFICATE_PASSWORD_FILE` keep secrets out of `.env`. Put the files in `secrets/`, which git ignores.

### Giving access: the role assignment

Whoever signs in needs a role on the **Foundry resource** (or its resource group): you, a service principal or a managed identity.

- **Cognitive Services User** works for Claude and GPT models alike.
- **Cognitive Services OpenAI User** is enough for GPT models only.

Someone with the Owner or "User Access Administrator" role on the resource runs:

```bash
RESOURCE_ID=$(az cognitiveservices account show --name <foundry-resource> --resource-group <group> --query id -o tsv)
az role assignment create --role "Cognitive Services User" --scope "$RESOURCE_ID" \
  --assignee <your email, or the service principal's appId, or the managed identity's client id>
```

Or do it in the Azure portal: open the resource, then "Access control (IAM)" > Add > "Add role assignment". New role assignments can take a few minutes to start working. Until then, Foundry answers 401 or 403.

### Machines with no browser

You have two choices:

1. **`azure_cli` with `az login --use-device-code`.** It prints a link and a code. Open the link on your phone or another computer, type the code and sign in. This needs the Azure CLI on the machine.
2. **`AUTH_MODE=device_code`.** The proxy asks for the sign-in itself, with no Azure CLI needed.
   - The link and code appear in the log (`scripts/compose.sh logs -f`) and in `/readyz`. Requests get a 503 with the same link and code until you finish.
   - You only do this once: the sign-in is kept across restarts. In Docker it's kept in the `msal-cache` volume, otherwise in your cache folder. Treat that folder like a password.
   - `AUTH_DEVICE_CODE_TIMEOUT` sets how long a code stays valid (default 5 minutes).

For a server that runs unattended, a [service principal](#recipes-one-per-mode) or a managed identity is better. Nobody has to sign in.

---

## 11. Models: models.yaml

`models.yaml` says which model names your apps may use and where each one lives in Foundry. Copy `models.example.yaml` to `models.yaml`; its comments explain every field.

```yaml
endpoints:                       # optional: short names for your Foundry resources
  foundry-main:
    url: https://my-foundry.services.ai.azure.com

models:
  - name: claude-sonnet-4-5      # what apps send as "model"
    aliases: [sonnet]            # other names for the same model (optional)
    family: anthropic            # anthropic or openai: which API apps use
    style: anthropic-foundry     # how Foundry is called (see below)
    endpoint: foundry-main       # or url: https://..., or neither = FOUNDRY_DEFAULT_ENDPOINT
    deployment: claude-sonnet-4-5   # the deployment name in Foundry

default_model:                   # optional: where unknown names go
  anthropic: claude-sonnet-4-5
```

**`style`, by model:**

| Model | `family` | `style` | Foundry URL used |
|---|---|---|---|
| Claude | `anthropic` | `anthropic-foundry` | `{endpoint}/anthropic/v1/messages` |
| GPT and others, current API | `openai` | `azure-openai-v1` | `{endpoint}/openai/v1/...` |
| GPT, older API | `openai` | `azure-openai-legacy` (needs `api_version: "2024-10-21"`) | `{endpoint}/openai/deployments/{deployment}/...` |

If unsure for a GPT model, try `azure-openai-v1` first.

**How a request is routed:**
1. The app's `model` is looked up by name, then by alias.
2. If it isn't found, the family's `default_model` is used, if you set one.
3. Otherwise the app gets a 404 that lists the models it can use.

Sending a GPT model to the Anthropic endpoint, or the other way round, is a 400 that names the right endpoint.

**Other features:**
- **Values from `.env`:** `${VAR}` in the file is replaced with the setting `VAR` from `.env`. `${VAR:-fallback}` gives a default, and `$$` is a real `$`. That lets one `models.yaml` serve machines with different Foundry resources.
- **Endpoint URLs:** they may end in `/anthropic` or `/openai/v1`; both work.
- **Changes apply live:** the file is re-read when it changes, or on `SIGHUP`. A broken edit is rejected, the last good version stays in use, and the log says which line is wrong.

### Add a model

1. **Find the deployment.** In the [Foundry portal](https://ai.azure.com), open your project > "Models + endpoints". Note the deployment **name** and the **endpoint**.
2. **Add an entry** to `models.yaml`. Copy the Claude or GPT example and change:
   - `name`: what your apps will ask for;
   - `deployment`: the name from step 1;
   - `endpoint` or `url`: only if the model is on a different resource from `FOUNDRY_DEFAULT_ENDPOINT`.
3. **Save.** The proxy picks it up within seconds, with no restart.
4. **Check it.**
   - It's listed by `curl -H "Authorization: Bearer fp-your-key" http://127.0.0.1:8080/v1/models`.
   - It answers: run `scripts/smoke.sh --only anthropic --anthropic <name>` (or `--only openai --openai <name>`).

Common mistakes:
- `name` and `deployment` swapped;
- a Claude model with `family: openai`;
- a tab instead of spaces.

---

## 12. Settings reference: .env

[env.example](env.example) explains every setting with a default, an example and common mistakes. Copy it to `.env` and change only what you need.

- **Format:** `NAME=value`, no spaces around `=`.
- **Settings in your shell win** over `.env`.
- **Relative paths** are taken from the folder `.env` is in.

| Group | Settings | Notes |
|---|---|---|
| Where it listens | `PORT` (8080), `BIND_ADDRESS` (127.0.0.1) | keep `BIND_ADDRESS` on 127.0.0.1 unless you mean to share it. Advanced: `LISTEN_HOST`, `LISTEN_PORT` |
| Client keys | `PROXY_API_KEYS`, `PROXY_API_KEYS_FILE` | see [Client API keys](#9-client-api-keys) |
| Azure sign-in | `AUTH_MODE`, `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET(_FILE)`, `AZURE_CLIENT_CERTIFICATE_PATH`, `AZURE_CLIENT_CERTIFICATE_PASSWORD(_FILE)`, `AUTH_CACHE_DIR`, `AUTH_DEVICE_CODE_TIMEOUT`, `AZURE_AUTHORITY_HOST` | see [Signing in to Azure](#10-signing-in-to-azure-auth_mode) |
| Foundry | `FOUNDRY_DEFAULT_ENDPOINT`, `MODELS_FILE` (models.yaml), `CONFIG_DIR` | see [Models](#11-models-modelsyaml) |
| Certificates | `EXTRA_CA_DIR` (certs), `TLS_RELAX_X509_STRICT`, `TLS_INSECURE_SKIP_VERIFY` (testing only, dangerous) | see [Certificates](#certificates) |
| Proxy server | `HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY`, `PROXY_USERNAME`, `PROXY_PASSWORD(_FILE)`, `PROXY_APPLY_TO_BUILD` | see [Proxy server](#proxy-server) |
| Logs | `LOG_LEVEL` (info), `LOG_BODIES` (false) | see [Logs](#15-logs) |
| Timeouts | `UPSTREAM_CONNECT_TIMEOUT` (10 s), `UPSTREAM_READ_TIMEOUT` (600 s) | how long to wait for Foundry |
| Docker only | `APP_UID`, `APP_GID` | set by `scripts/compose.sh` for you |

**Ready-made combinations** are at the end of `env.example`. They cover a laptop, a headless machine, the service principals, and a company proxy with and without a login.

**Docker overrides.** In Docker, some settings are fixed so they match the mounted folders: `LISTEN_HOST`, `LISTEN_PORT`, `MODELS_FILE`, `AUTH_CACHE_DIR`, `EXTRA_CA_DIR` and `CONFIG_DIR`. That's why one `.env` works for Docker and native runs.

To check your settings without starting the server, run one of:
- `scripts/compose.sh run --rm foundryproxy foundryproxy --check`
- `python3 scripts/run_local.py --check`

---

## 13. Corporate networks

### Certificates

Many company networks open and re-seal HTTPS traffic with their own certificate authority (CA). Programs that don't trust that CA fail with errors like `CERTIFICATE_VERIFY_FAILED` or `self-signed certificate in certificate chain`.

The fetch script finds the CA and saves it into `certs/`:

```bash
scripts/fetch-corp-certs.sh --dry-run    # Linux/macOS: see what it finds
scripts/fetch-corp-certs.sh              # save into certs/
python3 scripts/run_local.py --fetch-certs   # the same on any system, without bash or openssl (Windows: scripts\run-local --fetch-certs)
```

**How it works:**
1. It connects to the hosts Azure and Python need, plus your `FOUNDRY_DEFAULT_ENDPOINT`. It goes through the proxy server from `.env`, or `--proxy`.
2. It looks at the certificates the network shows.
3. If they're the normal public ones, it says **"No interception detected"** and saves nothing. You don't need anything.
4. If they aren't, it saves the company CA certificates into `certs/`. It never saves the websites' own certificates.

**Options:**
- `--from-system --match "Your Company"` copies the CA from your computer's own trust store instead, if IT already installed it there.
- `--host HOST` checks an extra host.
- `--force` overwrites existing files.
- `--help` lists everything.

Exit codes are `0` for OK, `1` for a host it couldn't reach, and `2` for bad arguments.

**After saving:**
- **Docker:** `scripts/compose.sh restart`. No rebuild is needed.
- **Without Docker:** restart the launcher.

The proxy trusts `certs/` on top of the normal public CAs. Without Docker, it also trusts your computer's own store.

**Python 3.13 errors.** With 3.13 and some company CAs, you may see "Basic Constraints of CA cert not marked critical". This project uses 3.12, which doesn't have the problem. If you do see it, set `TLS_RELAX_X509_STRICT=true`.

### Proxy server

**Do you need one?** Run `curl -sS -m 10 https://login.microsoftonline.com`:
- If it prints HTML, you don't need a proxy. Leave this alone.
- If it times out or can't resolve the host, you probably do.

If you do, set it in `.env`. Empty means a direct connection.

```bash
HTTPS_PROXY=http://proxy.example.com:8080
HTTP_PROXY=http://proxy.example.com:8080
NO_PROXY=.example.com,10.0.0.0/8         # skip the proxy for these; localhost is always added
PROXY_USERNAME=jdoe                      # only if the proxy asks for a login
PROXY_PASSWORD_FILE=secrets/proxy-password.txt   # or PROXY_PASSWORD=...
```

- **Who uses it:** the proxy, the Azure sign-in, the Docker build, pip in the launcher, and the certificate fetcher.
- **Passwords:** special characters (`@ : / #`) are fine. They're encoded for you and always shown as `****` in logs.
- **`NO_PROXY`** accepts host names, `.domain` suffixes, IP ranges like `10.0.0.0/8`, and `host:port`.
- **Docker:** see [Docker behind a proxy server](#docker-behind-a-proxy-server) for the build and the Docker daemon.

**Finding your proxy from a PAC file.** Many companies configure browsers with a PAC ("automatic configuration") script instead of a fixed proxy. FoundryProxy can't read PAC files, so look up the proxy once:

1. Find the PAC URL:
   - Windows: `reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v AutoConfigURL`
   - macOS: `scutil --proxy` (look for `ProxyAutoConfigURLString`)
   - Linux/GNOME: `gsettings get org.gnome.system.proxy autoconfig-url`
   - Or check your browser's proxy settings.
2. Open that URL in a browser or with `curl`. It's a small JavaScript file.
3. Find the lines that apply to Azure, e.g. `*.azure.com` or `*.microsoftonline.com`, or the final `return`. They say something like `return "PROXY proxy.example.com:8080"`.
4. Set `HTTPS_PROXY=http://proxy.example.com:8080`.
   - `DIRECT` means no proxy is needed for those hosts.
   - Several entries separated by `;` are fallbacks; use the first.

**407 Proxy Authentication Required.** The proxy wants a login. Work through these:

1. **No login set.** Set `PROXY_USERNAME` and `PROXY_PASSWORD` (or `PROXY_PASSWORD_FILE`).
2. **Domain accounts.** Try the username as `DOMAIN\user` or `user@domain`.
3. **Still 407 with the right password.** The proxy probably wants NTLM or Kerberos (Windows sign-in), which FoundryProxy doesn't do. See the next point.
4. **To see what the proxy says:** run the [doctor](#start-here-foundryproxy-doctor). It shows the proxy's answer to `CONNECT` for each Foundry endpoint.

**NTLM / Kerberos proxies:** run a local relay such as [px](https://github.com/genotrance/px) or cntlm yourself, and point `HTTPS_PROXY` at it, e.g. `http://127.0.0.1:3128`. In Docker, use `http://host.docker.internal:3128`.

---

## 14. Endpoints and how the proxy behaves

| Endpoint | What it's for |
|---|---|
| `POST /v1/messages` | Anthropic Messages API (Claude Code, Anthropic SDK). Streaming works |
| `POST /v1/messages/count_tokens` | Anthropic token counting. Returns 501 if your Foundry deployment doesn't offer it |
| `POST /v1/chat/completions` | OpenAI Chat Completions. Streaming works |
| `POST /v1/responses` | OpenAI Responses API (Codex CLI, newer SDKs). Streaming works |
| `POST /v1/embeddings` | OpenAI embeddings |
| `GET /v1/models` | your models from `models.yaml`, in Anthropic or OpenAI format depending on who's asking |
| `GET /healthz` | "Is it running?" Always 200, and the only endpoint that needs no key |
| `GET /readyz` | "Can it sign in to Azure?" 200 when ready, 503 with what to do if not (including the device code) |

- **Streaming.** Answers are passed on as Foundry sends them, and nothing is held back. If the app hangs up, the request to Foundry stops too.
- **Errors from Foundry.** These reach your app unchanged, with headers such as `retry-after` on a 429.
- **No retries.** The proxy never repeats a request to Foundry. It may already have run (and been paid for), so your app decides.
- **Errors from the proxy itself.** These come back in the format your app expects:

  | Status | Meaning |
  |---|---|
  | 401 | missing or wrong key |
  | 404 | unknown model (with the list of models) |
  | 400 | wrong endpoint for the model |
  | 503 | sign-in problem (with what to do) |
  | 502 | Foundry or the proxy server unreachable (with which one) |
  | 504 | Foundry too slow (`UPSTREAM_READ_TIMEOUT`) |
  | 500 | a bug in the proxy (details only in its logs) |

---

## 15. Logs

**Where to see them:**
- Docker: `scripts/compose.sh logs -f`
- Without Docker: the terminal. Background runs write to `journalctl --user -u foundryproxy` on Linux, or `foundryproxy.log` on macOS and Windows.

**What's in them:**

- **One JSON line per request** (except `/healthz`), which is easy to search:

  ```json
  {"time":"2026-11-26T12:29:39.491Z","method":"POST","path":"/v1/messages","family":"anthropic","key":"fp-s…ed69d69b","endpoint":"messages","model":"sonnet","deployment":"claude-dep","stream":true,"status":200,"latency_ms":812.4,"usage":{"input_tokens":25,"output_tokens":15}}
  ```

  - `usage` is the token count Foundry reports.
  - Failed requests get an `error` field.
  - A stream the app hung up on gets `"completed":false`.
- **Other lines** (startup, warnings, sign-in) are plain text. `LOG_LEVEL` sets how much you see: `debug`, `info`, `warning` or `error`.

**Privacy:**
- **Prompts and answers aren't logged.** Set `LOG_BODIES=true` only while debugging; each body is then logged, up to 64 KB.
- **Secrets are blanked out as `****` everywhere.** That covers Azure tokens, keys, `Authorization` headers, proxy passwords and every secret from `.env`.

---

## 16. Troubleshooting

### Start here: foundryproxy-doctor

The doctor checks everything the proxy depends on. It prints one `OK` / `WARN` / `FAIL` line per check, with what to do for each failure:

```bash
scripts/compose.sh exec -u app foundryproxy foundryproxy-doctor   # Docker
python3 scripts/run_local.py --doctor                             # without Docker (Windows: scripts\run-local --doctor)
```

What it checks:

- **Environment:** the Python and OpenSSL versions, where trusted certificates come from, and which company CA files are installed.
- **Proxy server:** the settings in use, with passwords masked.
- **Endpoints:** for every Foundry endpoint in `models.yaml` and the Azure login server, it shows:
  - whether the connection goes through the proxy or direct;
  - what the proxy said to `CONNECT`;
  - whether the TLS handshake works.

  If TLS fails, it lists the certificates the network showed and what to do.
- **Sign-in:** the `AUTH_MODE` and the settings it needs. Then it gets a real token and shows who it's for. In `azure_cli` mode it also runs `az account show`. Skip this part with `--no-token`.

**Options:**
- `--endpoint URL` checks an extra address.
- `--timeout SECONDS` sets the wait per check.

It exits with `0` when everything passed and `1` when something failed.

### Common problems

| What you see | What it means | What to do |
|---|---|---|
| `CERTIFICATE_VERIFY_FAILED`, `self-signed certificate in certificate chain`, `unable to get local issuer certificate` | your network inspects HTTPS and the proxy doesn't trust its CA | run [the fetch script](#certificates), then restart. Never leave `TLS_INSECURE_SKIP_VERIFY=true` on |
| `Basic Constraints of CA cert not marked critical` | a Python 3.13 strictness check with some company CAs | use Python 3.12 (the default), or set `TLS_RELAX_X509_STRICT=true` |
| 503 "run `az login`" or `AADSTS...` errors | the Azure sign-in failed or expired | run `az login` on the machine (not in the container), with your work account. `az account show` shows who you are |
| 503 with a device code | `device_code` mode is waiting for you | open the link, type the code. See [Machines with no browser](#machines-with-no-browser) |
| `az` not found | the Azure CLI isn't installed, or isn't on the `PATH` of a background service | install it (see your platform's section). For background runs, add its folder to the `PATH` in the service file |
| 401 with `authentication_error` / `invalid_api_key` from the proxy | the app's proxy key is wrong or missing | use a key from `PROXY_API_KEYS`. The log shows the key ID it got |
| **401 from Foundry** | Foundry didn't accept the Azure token | wrong tenant (`az login --tenant ...`), an expired login, or a new role assignment that hasn't applied yet (wait a few minutes) |
| **403 from Foundry** | signed in, but no access | give the account the [Cognitive Services User role](#giving-access-the-role-assignment). Also check the resource's network rules: "public network access disabled" or firewall rules give 403 too |
| **404 from Foundry** | Foundry doesn't know the deployment or the path | check `deployment` (the name in Foundry, not your `name`). Check `style`: try `azure-openai-v1`, or `azure-openai-legacy` with `api_version`. Check the endpoint is the right resource |
| 404 "unknown model" from the proxy, with a list of models | the app asked for a name that isn't in `models.yaml` | add it as a `name` or alias, or set `default_model` |
| 400 "use /v1/..." | e.g. a GPT model sent to the Anthropic endpoint | use the endpoint the message names, or fix `family` |
| 407 Proxy Authentication Required | the company proxy wants a login | see [407 troubleshooting](#proxy-server) |
| 502 "could not reach ..." | Foundry or the proxy server can't be reached | check `HTTPS_PROXY` and `NO_PROXY`, then run the doctor |
| 504 | Foundry took longer than `UPSTREAM_READ_TIMEOUT` | raise it for very long answers |
| Your app hangs or gets an HTML error page | the app sent its request for `127.0.0.1` to your company proxy | add `127.0.0.1,localhost` to `NO_PROXY` in the app's shell |
| The proxy won't start and names a setting | a required setting is missing or wrong | fix that setting. `--check` shows the full list |
| `docker pull` fails | the Docker daemon has no proxy setting | see [Docker behind a proxy server](#docker-behind-a-proxy-server) |

**How to tell who sent an error:**
- Errors **from Foundry** are passed through unchanged. They often mention Azure, a deployment, or `AADSTS`.
- Errors **from the proxy** say what to change in `.env` or `models.yaml`.
- The request's log line shows the status and the `deployment` used.

---

## 17. Project layout

```
src/foundryproxy/   app code (config, tls, auth, routing, proxy, doctor, ...)
docker/             Dockerfile, compose file, entrypoint, build ignore file
scripts/            compose.sh            docker compose for this project, from any folder
                    fetch-corp-certs.sh   save company CA certificates into certs/
                    run_local.py          run without Docker (+ run-local.sh / .cmd / .ps1)
                    smoke.sh              4 real requests through your running proxy
                    test-all.sh           every automated test
                    tls-test.sh, test-py313.sh   the TLS tests used by test-all.sh
examples/background/  background-run examples without Docker (systemd, launchd, Task Scheduler)
tests/              pytest suite
certs/              your company CA certificates (git-ignored, filled by the fetch script)
secrets/            service principal certificates, password files (git-ignored)
env.example         template for .env (every setting, explained)
models.example.yaml template for models.yaml (the model map)
requirements*.txt   pinned dependencies (pyproject.toml is the source of truth)
.python-version     the Python version (3.12.x) for pyenv / pyenv-win
```

**Running with Docker:**
- `scripts/compose.sh <command>` from any folder, or
- `docker compose --project-directory . -f docker/docker-compose.yml <command>` from the project folder.

See [Everyday Docker commands](#everyday-docker-commands).

---

## 18. Developer setup

You need Python **3.12**. Python 3.13 isn't supported on purpose: it rejects many company TLS certificates.

```bash
python3 scripts/run_local.py --test      # any system: sets up .venv with the test tools and runs the tests
# or by hand:
python3.12 -m venv .venv
.venv/bin/pip install -e '.[dev]'
scripts/test-all.sh                      # see "The automated test suite"
```

To run the server from the venv directly:

```bash
az login
.venv/bin/foundryproxy --check           # validate .env, models.yaml, keys and sign-in, print what it would use, exit
.venv/bin/foundryproxy                   # start on http://127.0.0.1:8080
.venv/bin/foundryproxy --env-file other.env
```

- **Validation:** `--check` loads and validates everything, prints what it would use with passwords masked, and names the setting to fix if something is wrong.
- **Without the `az` command:** the default sign-in mode needs it. Add `AUTH_MODE=managed_identity` to try the rest of the check.
- **On Windows,** the venv's programs are in `.venv\Scripts\`.
