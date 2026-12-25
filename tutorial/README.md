# Narrated tutorial videos (Hindi)

`storyboards/*.yaml` → Amazon Polly Hindi TTS per step → Playwright records a
throwaway **local** demo server (temp SQLite, seeded with fake data, never prod),
pacing each step to its narration length → ffmpeg muxes audio + soft Hindi
subtitles into `out/<name>.mp4` (780×1688, phone layout rendered at 2×).

## Setup (once)
```bash
cd tutorial
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python playwright boto3 pyyaml
.venv/bin/python -m playwright install chromium
```
Needs `ffmpeg` and the app's own `../.venv` (gunicorn + Flask) to exist.

## Make a video
```bash
.venv/bin/python make_video.py storyboards/guard.yaml --profile default
open out/guard.mp4
```
Options: `--voice Kajal|Arjun|Kiara`, `--engine generative|neural`, `--headed`
(watch the browser). TTS clips are cached in `cache/tts/`, so re-runs after
editing only actions cost no Polly calls; edited narration lines re-synthesize.

## Editing a storyboard
Each step has `say:` (Hindi line) and `do:` (actions: `goto`, `type`, `click`,
`select`, `highlight`, `scroll`, `wait`). Actions run while the line plays;
the next step starts once both the actions and the narration are done.
`fixtures:` adds fixed demo houses/plates the narration refers to. Any random
seed plate sharing their last 4 digits is removed so searches are unambiguous.
Pin clicks in search results to a plate (`#suggest li[data-plate=...] button`),
because partial queries briefly list other plates.
