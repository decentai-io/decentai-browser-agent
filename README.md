# DecentAI Browser

The browser agent for DecentAI, in a source of its own: a real web browser, driven by the session's model, on any
site. What it does and how it keeps you in charge: [agents/browser/README.md](agents/browser/README.md). It is
written to the engine's agent standard, `decentai-v1`
([`STANDARD.md`](https://github.com/decentai-io/decentai-official-agents/blob/main/STANDARD.md)): a manifest, and a
run that reads and writes JSON lines on its standard input and output and passes files through a file proxy. Its
`standard` library and `publish/build.py` began as those of
[DecentAI Agents](https://github.com/decentai-io/decentai-official-agents) and are kept here apart: the library also
tells a model's answer that was cut short or refused, and the build packs the Chromium the agent carries and holds
each package to a sandbox's limits.

## Install it

1. In DecentAI, a member whose roles allow it adds this source's address as a source of agents, with no credential:
   `https://raw.githubusercontent.com/decentai-io/decentai-browser-agent/main/catalog/catalog.json`. It offers the
   newest version: its manifest, its readme (`agents/browser/README.md`), and its packages at that version's GitHub
   release.
2. A member reviews the agent: its functions, levels, secrets, data, and where it connects (any host: it is a
   browser).
3. Install. The api node downloads its packages, checks each against its digest and size and the manifest inside it,
   and checks the manifest whole. The installed agent is shared with no space: its owner shares it with the spaces
   whose sessions may use it. Nothing runs until a session first calls it.
4. A newer version reaches an installed agent only when its owner reads the source again and updates it; a call
   already open finishes in the version it began in.

**Coming from the engine before (December 2026).** The version went from 2 to 3: the new engine speaks other lines,
and its manifest is `decentai-v1`. Version 2 doesn't install on it. The agent's guidance is in its functions'
descriptions. The browser is shown in the session, on the run's screen, a picture at a time, and a member's pointer,
keys and text reach the page; there is no inspector and no tabs to pick. A sign-in is asked for as a question that
makes a `logins` secret, and a file is given to a page by its id.

## Build and release

```bash
publish/build.sh
gh release create v<version> catalog/browser/<version>/*.zip --title "Browser <version>"
```

It exports the working tree cleanly (what git tracks or would track) and builds in Docker, on the image of the
sandbox's base `python-3.14` (`python:3.14-slim`, Debian trixie), pinned by digest. Chromium, its libraries and fonts
are made first for each CPU architecture, in that image (`publish/chromium.sh`, arm64 under emulation), then the
package: a zip with `manifest.json` and `app/` at its top. `app/` holds `start.py` (what the sandbox starts:
`python3 -I /app/start.py`), a copy of the manifest for the library, `standard/`, the agent's code under
`agents/browser/`, its pinned wheels unpacked under `site/`, and that Chromium under `chromium/`. There is one zip
for each architecture (`x86_64.zip`, `arm64.zip`) under `catalog/browser/<version>/`, each held to what every
sandbox takes: 1 GiB, 2 GiB unpacked, 100,000 entries. The build also writes `catalog/catalog.json`: the manifest,
each package's address at the release, digest and size, and `agents/browser/README.md` (at most 64 KiB) as the
readme a member reads before installing.

Each is over 100 MB, past git's limit on GitHub, so the zips stay out of git and are uploaded as the version's
release; commit `catalog/catalog.json` once the release is up. A version once published never changes: raise
`agent_version` for any change, to the code, the manifest or `requirements.txt`. In Git Bash on Windows, set
`MSYS_NO_PATHCONV=1` first.

## Run the tests

The browser runs as its own run, started at its first call in a home of its own, as a sandbox starts it, and spoken
to in the engine's lines ([`tests/harness.py`](tests/harness.py)), against a loopback shop and a real Chromium: the
session's model and its members played by the test, its files passed through a file proxy of the test's own, and
its connections through a network proxy of the test's own. The manifest is also checked with the api node's own
check where a checkout of the engine sits beside this one (as `decentai`); the engine is closed source, so
elsewhere those checks are skipped and the rest run. From the directory that holds this checkout (and the engine's):

```bash
docker run -d --name browser-test -v "$PWD:/w" python:3.14-slim sleep infinity
docker exec browser-test sh -c '
  pip install -r /w/decentai-browser-agent/tests/requirements.txt -r /w/decentai-browser-agent/agents/browser/requirements.txt
  python -m playwright install --with-deps chromium
  cd /w/decentai-browser-agent && python -m pytest tests -q --timeout=300'
```

`bench/` measures the agent against real sites (`bench/tasks.json`): each task in a session of its own, in a space
that holds the Browser agent, on an engine you name. What waits for a member is answered as a member who allows
everything would, with the key's member, who must be able to approve in that space; a question that asks for a
secret or a file is left waiting. It needs `websockets`; each task's row is added to `bench/results/<label>.jsonl`,
which git ignores.

```bash
DECENTAI_URL=https://decentai.example DECENTAI_KEY=<an API key> DECENTAI_ORGANIZATION=<id> \
DECENTAI_SPACE=<id> python bench/bench.py <label> [task ...]
```

Questions: support@decentai.io.
