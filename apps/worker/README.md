# Retyped transcription worker

Runs on a Linux machine of our own (mt1) and transcribes episodes for Retyped
with Cohere Transcribe 2 Nano through transcribe.cpp. It only makes outbound
HTTPS requests; nothing listens.

It claims an episode from the API, downloads the audio, cuts it at quiet spots
into pieces of at most 20 seconds (the segment timestamps are those piece
boundaries), runs 4 single-threaded model processes and submits the segments.
There are no speaker labels unless you set up a diarizer (below).

## Install

Needs Python 3.10+, ffmpeg, systemd, x86_64 or aarch64 Linux.

```bash
sudo install -d /opt/retyped-worker /etc/retyped-worker
sudo install -m 644 retyped_worker.py fetch_deps.py /opt/retyped-worker/
sudo python3 -I /opt/retyped-worker/fetch_deps.py /opt/retyped-worker
sudo chmod -R a+rX /opt/retyped-worker
```

Put the token (the API server's `WORKER_API_TOKEN`) in
`/etc/retyped-worker/token`, mode 600, owned by root. Type or paste it in an
editor so it stays out of the shell history and scrollback:

```bash
sudo install -m 600 /dev/null /etc/retyped-worker/token
sudoedit /etc/retyped-worker/token
```

Then:

```bash
sudo install -m 644 retyped-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now retyped-worker
journalctl -u retyped-worker -f
```

Check the model without touching the API:

```bash
python3 -I /opt/retyped-worker/retyped_worker.py --self-test some-audio.mp3
```

## Speaker labels (optional)

With a diarizer configured, and `SPEAKER_DIARIZATION_ENABLED` on in the API,
newly queued episodes are first split by speaker. The audio is then cut at the
speaker turns (turns under 1.5 s stay with the one around them, a turn may move
up to 1 s to fall in a pause, long turns are cut at quiet spots as before) and each segment says who spoke. The diarizer is
[NeMo-Speech.cpp](https://github.com/NVIDIA-NeMo/NeMo-Speech.cpp) 0.4.0 with
the 8-bit Nemotron 3 diarization model, run as

```bash
nemo-speech diarize audio.wav --model model.q8.gguf --preset v3-offline --format json
```

Don't use `--offline`: it refuses audio over about 6 minutes. The preset is for
V3 (Nemotron 3) models. To check the installed binary and model on 7 minutes of
generated audio, run the tests with the two variables below set
(`python -m unittest tests.test_diarization` in `apps/worker`, needs ffmpeg).

Unpack the release for your machine and put the model next to it, readable by
all (for example under `/opt/retyped-worker`), then
`sudo systemctl edit retyped-worker`:

```ini
[Service]
Environment=RETYPED_WORKER_DIARIZER=/opt/retyped-worker/nemo-speech/bin/nemo-speech
Environment=RETYPED_WORKER_DIARIZER_MODEL=/opt/retyped-worker/diarizer.q8.gguf
```

Check it with `--self-test` (run with the same two variables): each line shows
the speaker number.

If the diarizer is missing, fails, runs out of memory or time, the episode is
transcribed without labels. On a Raspberry Pi 5 a 97-minute episode took 21
minutes and 1.7 GB; memory grows with length, so episodes over 3 hours are not
diarized. Under load it has run at only about twice real time, so the diarizer
may take three quarters of the audio's length, and at least 20 minutes (135
minutes for 3 hour audio). The worker keeps renewing its lease meanwhile. It
stops the diarizer if Retyped takes the lease back, or if no renewal has got
through for 27 minutes of the 30 minute lease (the episode is then transcribed
without labels). Backlog episodes and Groq fallbacks are never diarized.

## Name resolution

The service may not connect to loopback or private addresses, except
127.0.0.53 and 127.0.0.54 (systemd-resolved). Check what this machine uses:

```bash
resolvectl status
grep nameserver /etc/resolv.conf
```

If `resolv.conf` names another loopback or private address (a router, dnsmasq,
Tailscale's 100.100.100.100), add it to `IPAddressAllow=` with
`sudo systemctl edit retyped-worker`. Without that nothing resolves, Retyped
included, and the log says `Retyped unreachable`. The same applies if the API
URL is on a private network.

## When things fail

- A failure that may be this machine's (the model or ffmpeg broke, the disk is
  full) releases the job without using an attempt. After a self-test failure, or
  3 such failures in a row, the worker stops claiming, waits 5 minutes (doubling
  up to an hour) and runs a self-test before going on.
- A download that fails on the network uses an attempt if Retyped takes the
  failure report. If Retyped can't be reached either, the job is released, and
  the worker claims nothing until that gets through. Failures from 3 audio hosts
  in a row also pause claiming as above. A fault that cuts off audio hosts but
  not Retyped therefore uses up attempts, at most about one an hour once the
  pauses have grown.
- A finished transcript is written to the state directory before it is sent, and
  resent until Retyped accepts or refuses it, across restarts. One that gets a
  5xx doesn't hold back the others. At most 20 are kept, 2 MB each, for 7 days.

## Settings (environment)

| Variable | Default |
|---|---|
| `RETYPED_API_URL` | `https://retyped.xyz/api/proxy` |
| `RETYPED_WORKER_TOKEN_FILE` | the systemd credential, else `/etc/retyped-worker/token` |
| `RETYPED_WORKER_HOME` | the script's directory (`lib/`, `model.gguf`) |
| `RETYPED_WORKER_CACHE` | `/var/cache/retyped-worker` |
| `RETYPED_WORKER_STATE` | the systemd state directory, else `/var/lib/retyped-worker` |
| `RETYPED_WORKER_PROCESSES` | `4` |
| `RETYPED_WORKER_NAME` | the hostname |
| `RETYPED_WORKER_DIARIZER` | unset: no speaker labels |
| `RETYPED_WORKER_DIARIZER_MODEL` | unset: no speaker labels |
| `RETYPED_WORKER_DIARIZE_TIMEOUT` | unset: 0.75 s per second of audio, at least 1200 s. A number is a fixed limit |
| `RETYPED_WORKER_DIARIZE_MAX_SECONDS` | `10800` (longest audio to diarize) |

## Server side

The API needs `WORKER_API_TOKEN` (at least 32 characters) in its environment.
The rest is in the admin's Constance settings:

| Setting | Default | |
|---|---|---|
| `TRANSCRIPTION_MODE` | `batch` | `worker` sends queued episodes here |
| `WORKER_GROQ_FALLBACK_HOURS` | 6 | then a new episode goes to Groq |
| `WORKER_USER_REQUEST_FALLBACK_HOURS` | 1 | same, for a user's request |
| `WORKER_FALLBACK_LEASE_GRACE_HOURS` | 2 | how far past that a transcription still running may go |
| `WORKER_MAX_ATTEMPTS` | 3 | |
| `WORKER_BACKLOG_ENABLED` | off | older episodes, newest first, never Groq |
| `WORKER_BACKLOG_LLM_STEPS` | off | run the LLM steps after a backlog transcript |
| `WORKER_BACKLOG_PAUSED_PODCASTS` | off | include paused podcasts |
| `SPEAKER_DIARIZATION_ENABLED` | off | label speakers on newly queued episodes |

The fallback runs with the Groq batch task, every 15 minutes.

## Tests

```bash
python3 -m unittest discover -s apps/worker/tests
```

The API's test run includes them (`test_worker_client.py`).
