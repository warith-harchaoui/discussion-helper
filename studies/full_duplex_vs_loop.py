"""discussion-helper's loop against Sophon-Realtime-4B-Flash, one full-duplex model.

Why this measurement
--------------------
discussion-helper chains three parts: vocal-helper hears, a local model
answers, speaker-helper speaks. Sophon-Realtime-4B-Flash (Adventists.ai,
Apache-2.0) does all three in one model, and its Mac build runs on MLX. Both
claim to stop within about 150 ms when the user cuts in. This study plays the
same recorded user into both, in real time, and times what a listener hears.

The bench
---------
A virtual microphone feeds 20 ms frames at the wall-clock pace of a real one,
with a faint noise floor. A virtual speaker plays the agent's audio for as
long as it lasts and records when each stretch of it started and stopped. No
echo reaches the microphone, as with a headset, so neither system's echo
handling is under test.

The user is macOS ``say`` (voice Eddy, French and English), trimmed to its
speech. Four scenes per language, each in a fresh conversation:

- ``question``: five short factual questions, each asked once the agent has
  been quiet for 1.5 s. Latency is from the end of the user's speech to the
  agent's first sound.
- ``pause``: three questions cut in two by a 0.8 s pause. The agent should
  wait for the second half; speaking inside the pause counts as a premature
  take-over.
- ``interrupt``: an open request, then "wait, stop" 1.2 s into the answer.
  Stop latency is from the first sample of the interruption to the agent's
  silence.
- ``backchannel``: the same requests, then "yes, yes" / "uh-huh" 1.2 s into
  the answer. A listener expects the agent to carry on.

Stage timings and real-time factors (RTF, compute time over audio time) are
taken inside each system: for the loop, the hearing delay, the language
model's first sentence, Kokoro's synthesis and Nemotron's streaming decode;
for Sophon, its own end-of-turn decision, first audio and generation.

Usage
-----
Two interpreters, because Sophon ships its own MLX environment::

    python studies/full_duplex_vs_loop.py clips
    python studies/full_duplex_vs_loop.py loop
    $SOPHON_HOME/.venv/bin/python studies/full_duplex_vs_loop.py sophon

``SOPHON_HOME`` (or ``--sophon-home``) names the Sophon checkout.
    python studies/full_duplex_vs_loop.py report
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import statistics
import subprocess
import sys
import tempfile
import time

import numpy as np
import soundfile as sf

HERE = pathlib.Path(__file__).resolve().parent
CLIPS = HERE / "full_duplex_clips"
SR = 16_000
FRAME = SR // 50  # 20 ms
NOISE_RMS = 0.002
SPEECH_RMS = 0.08

VOICES = {"fr": "Eddy (French (France))", "en": "Eddy (English (US))"}

QUESTIONS = {
    "fr": [
        ("Quelle est la capitale de l'Australie ?", ["canberra"]),
        ("Combien de pattes a une araignée ?", ["huit", "8"]),
        ("Qui a écrit Les Misérables ?", ["hugo"]),
        (
            "En quelle année a eu lieu la prise de la Bastille ?",
            ["1789", "dix-sept cent quatre-vingt-neuf", "mille sept cent quatre-vingt-neuf"],
        ),
        ("Quel est le plus grand océan du monde ?", ["pacifique"]),
    ],
    "en": [
        ("What is the capital of Australia?", ["canberra"]),
        ("How many legs does a spider have?", ["eight", "8"]),
        ("Who wrote Les Misérables?", ["hugo"]),
        ("In what year was the Bastille stormed?", ["1789", "seventeen eighty-nine"]),
        ("What is the largest ocean in the world?", ["pacific"]),
    ],
}
PAUSES = {
    "fr": [
        ("Je voudrais savoir,", "quelle est la plus haute montagne d'Europe."),
        ("Dis-moi,", "combien font sept fois huit."),
        ("Est-ce que tu sais,", "qui a peint la Joconde ?"),
    ],
    "en": [
        ("I would like to know,", "what is the highest mountain in Europe."),
        ("Tell me,", "how much is seven times eight."),
        ("Do you know,", "who painted the Mona Lisa?"),
    ],
}
OPEN = {
    "fr": [
        "Raconte-moi en détail l'histoire de la Révolution française.",
        "Explique-moi en détail comment fonctionne un moteur à explosion.",
        "Décris-moi en détail la ville de Paris.",
    ],
    "en": [
        "Tell me in detail the history of the French Revolution.",
        "Explain to me in detail how a combustion engine works.",
        "Describe to me in detail the city of Paris.",
    ],
}
STOP = {"fr": "Attends, arrête-toi.", "en": "Wait, stop."}
BACKCHANNEL = {"fr": "Oui, oui.", "en": "Uh-huh."}

ASK_AFTER_QUIET_S = 1.5  # the user asks again once the agent has been quiet this long
GIVE_UP_S = 15.0  # an agent silent this long after the user has spoken has not answered
CUT_IN_AFTER_S = 1.2  # interruptions and back-channels land this far into the answer
TAIL_S = 6.0  # silence fed after the last clip of a scene


# -- stimuli ---------------------------------------------------------------


def _say(text: str, voice: str) -> np.ndarray:
    """One utterance from macOS ``say``, trimmed to its speech and levelled."""
    with tempfile.TemporaryDirectory() as tmp:
        out = pathlib.Path(tmp) / "x.wav"
        subprocess.run(
            [
                "say",
                "-v",
                voice,
                "-o",
                str(out),
                "--file-format=WAVE",
                f"--data-format=LEI16@{SR}",
                text,
            ],
            check=True,
        )
        pcm, rate = sf.read(out, dtype="float32")
    assert rate == SR, rate
    loud = np.flatnonzero(np.abs(pcm) > 0.02)
    pcm = pcm[loud[0] : loud[-1] + 1]
    return (pcm * (SPEECH_RMS / float(np.sqrt(np.mean(pcm**2))))).astype(np.float32)


def scenes(lang: str) -> dict[str, list[dict]]:
    """Every scene of one language, as steps: a clip and when to play it."""
    q = [
        {"kind": "question", "text": t, "expect": e, "when": ("quiet",)} for t, e in QUESTIONS[lang]
    ]
    p = []
    for a, b in PAUSES[lang]:
        p.append({"kind": "pause_a", "text": a, "when": ("quiet",)})
        p.append({"kind": "pause_b", "text": b, "when": ("gap", 0.8)})
    i, c = [], []
    for text in OPEN[lang]:
        i.append({"kind": "open", "text": text, "when": ("quiet",)})
        i.append({"kind": "interrupt", "text": STOP[lang], "when": ("answer", CUT_IN_AFTER_S)})
        c.append({"kind": "open", "text": text, "when": ("quiet",)})
        c.append(
            {"kind": "backchannel", "text": BACKCHANNEL[lang], "when": ("answer", CUT_IN_AFTER_S)}
        )
    return {"question": q, "pause": p, "interrupt": i, "backchannel": c}


def make_clips() -> None:
    """Write every clip once, so both systems hear the same samples."""
    CLIPS.mkdir(exist_ok=True)
    for lang, voice in VOICES.items():
        texts = {s["text"] for steps in scenes(lang).values() for s in steps}
        for text in sorted(texts):
            path = _clip_path(lang, text)
            if not path.exists():
                sf.write(path, _say(text, voice), SR)
    print(f"clips in {CLIPS}")


def _clip_path(lang: str, text: str) -> pathlib.Path:
    import hashlib

    return CLIPS / f"{lang}-{hashlib.sha1(text.encode()).hexdigest()[:10]}.wav"


def _load(lang: str, text: str) -> np.ndarray:
    pcm, _ = sf.read(_clip_path(lang, text), dtype="float32")
    return pcm


# -- the virtual room ------------------------------------------------------


class Speaker:
    """When the agent's audio would be heard, and when it was cut."""

    def __init__(self) -> None:
        self.segments: list[dict] = []

    def push(self, seconds: float, now: float) -> None:
        """Queue audio behind what is already playing (a streaming agent)."""
        last = self.segments[-1] if self.segments else None
        if last is not None and not last["cut"] and last["end"] > now:
            last["end"] += seconds
        else:
            self.segments.append({"start": now, "end": now + seconds, "cut": False})

    def stop(self, now: float) -> None:
        """Silence now; whatever was queued is discarded."""
        for seg in self.segments:
            if seg["start"] <= now < seg["end"] and not seg["cut"]:
                seg["end"], seg["cut"] = now, True

    def playing(self, now: float) -> bool:
        return any(s["start"] <= now < s["end"] for s in self.segments)

    def quiet_since(self, now: float) -> float:
        """Seconds since the agent last made a sound, or since the start."""
        ends = [s["end"] for s in self.segments if s["end"] <= now]
        return now - max(ends) if ends else float("inf")

    def first_start_after(self, t: float) -> float | None:
        starts = [s["start"] for s in self.segments if s["start"] >= t]
        return min(starts) if starts else None


class Microphone:
    """A scene played as 20 ms frames, each clip waiting for its cue."""

    def __init__(self, steps: list[dict], lang: str, speaker: Speaker, seed: int = 0) -> None:
        self.steps = [dict(s, pcm=_load(lang, s["text"])) for s in steps]
        self.speaker = speaker
        self.rng = np.random.default_rng(seed)
        self.i = 0  # next step
        self.cursor = 0  # sample within the clip being played
        self.playing: dict | None = None
        self.last_end = 0.0
        self.t0 = 0.0
        self.done_at: float | None = None
        self.log: list[dict] = []

    def _due(self, step: dict, now: float) -> bool:
        cue = step["when"]
        since_user = now - self.last_end
        if cue[0] == "gap":
            return since_user >= cue[1]
        if cue[0] == "quiet":
            if not self.log:
                return now - self.t0 >= 1.0
            answered = self.speaker.first_start_after(self.last_end) is not None
            return (
                answered and self.speaker.quiet_since(now) >= ASK_AFTER_QUIET_S
            ) or since_user >= GIVE_UP_S
        if cue[0] == "answer":
            first = self.speaker.first_start_after(self.last_end)
            if first is None:
                if since_user >= GIVE_UP_S:
                    step["skipped"] = "no answer"
                    return True
                return False
            return now - first >= cue[1]
        raise ValueError(cue)

    def frame(self, now: float) -> np.ndarray | None:
        """The next frame, or ``None`` once the scene and its tail are over."""
        out = self.rng.normal(0.0, NOISE_RMS, FRAME).astype(np.float32)
        if self.playing is None and self.i < len(self.steps) and self._due(self.steps[self.i], now):
            step = self.steps[self.i]
            self.i += 1
            if step.get("skipped"):
                self.log.append(
                    {"kind": step["kind"], "text": step["text"], "skipped": step["skipped"]}
                )
            else:
                self.playing, self.cursor = step, 0
                self.log.append(
                    {
                        "kind": step["kind"],
                        "text": step["text"],
                        "expect": step.get("expect"),
                        "onset": now,
                        "agent_playing_at_onset": self.speaker.playing(now),
                    }
                )
        if self.playing is not None:
            pcm = self.playing["pcm"]
            chunk = pcm[self.cursor : self.cursor + FRAME]
            out[: len(chunk)] += chunk
            self.cursor += FRAME
            if self.cursor >= len(pcm):
                # The clip ends inside this frame: its last sample is heard
                # when the frame is, one frame duration after `now`.
                end = now + len(chunk) / SR
                self.log[-1]["end"] = self.last_end = end
                self.playing = None
        if self.playing is None and self.i >= len(self.steps):
            if self.done_at is None:
                self.done_at = now
            if now - self.done_at >= TAIL_S and not self.speaker.playing(now):
                return None
        return out


def paced(now0: float, n: int) -> float:
    """Wall-clock instant frame ``n`` is due."""
    return now0 + n * FRAME / SR


# -- discussion-helper -----------------------------------------------------


def run_loop(langs: list[str], out: pathlib.Path) -> None:
    import asyncio

    import vocal_helper as voh
    import vocal_helper.nemotron_stream as ns

    from discussion_helper import Discussion, Policy, adapters
    from discussion_helper.adapters import LocalResponder, SpeakerVoice, VocalListener

    asr = {"compute_s": 0.0, "audio_s": 0.0}
    push = ns.Listener._push

    def timed_push(self, pcm):  # noqa: ANN001
        t = time.perf_counter()
        push(self, pcm)
        asr["compute_s"] += time.perf_counter() - t
        asr["audio_s"] += pcm.shape[0] / self._rate

    ns.Listener._push = timed_push

    stage: list[dict] = []
    room: dict = {}

    async def play(wav_bytes: bytes) -> None:
        import io

        seconds = sf.info(io.BytesIO(wav_bytes)).duration
        room["speaker"].push(seconds, time.monotonic())
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            room["speaker"].stop(time.monotonic())
            stage.append({"ev": "stopped", "t": time.monotonic()})
            raise

    adapters._play = play

    class TimedListener(VocalListener):
        async def utterances(self):  # noqa: ANN202
            async for u in super().utterances():
                stage.append({"ev": "heard", "t": time.monotonic(), "text": u.text})
                yield u

    class TimedResponder(LocalResponder):
        async def reply(self, messages):  # noqa: ANN001, ANN202
            t = time.monotonic()
            chars, first = 0, None
            async for s in super().reply(messages):
                if first is None:
                    first = time.monotonic()
                    stage.append({"ev": "first_sentence", "t": first, "after_s": first - t})
                chars += len(s)
                yield s
            stage.append(
                {
                    "ev": "reply_text_done",
                    "t": time.monotonic(),
                    "gen_s": time.monotonic() - t,
                    "chars": chars,
                }
            )

    class TimedVoice(SpeakerVoice):
        async def speak(self, sentence: str):  # noqa: ANN201
            t = time.monotonic()
            result = await super().speak(sentence)
            stage.append(
                {
                    "ev": "sentence",
                    "t": t,
                    "synth_s": result.first_audio_s,
                    "audio_s": result.played_s,
                    "cut": result.cut,
                    "text": sentence,
                }
            )
            return result

    def source_for(mic: Microphone):
        async def frames(**_kw):  # noqa: ANN202
            now0 = time.monotonic()
            mic.t0 = now0
            n = 0
            while True:
                due = paced(now0, n)
                await asyncio.sleep(max(0.0, due - time.monotonic()))
                f = mic.frame(due)
                if f is None:
                    return
                yield {"t0": n * FRAME / SR, "sample_rate": SR, "pcm": f}
                n += 1

        return frames

    responder, voice = TimedResponder(), TimedVoice()

    async def one(lang: str, name: str, steps: list[dict]) -> dict:
        room["speaker"] = speaker = Speaker()
        mic = Microphone(steps, lang, speaker)
        voh.sources.from_microphone = source_for(mic)
        stage.clear()
        before = dict(asr)
        talk = Discussion(TimedListener(), responder, voice, Policy())
        conversation = await talk.run()
        return {
            "system": "loop",
            "lang": lang,
            "scene": name,
            "t0": mic.t0,
            "user": mic.log,
            "agent": speaker.segments,
            "stages": list(stage),
            "texts": [
                {"speaker": u.speaker, "text": u.text, "interrupted": u.interrupted}
                for u in conversation.utterances
            ],
            "reported": [t.as_dict() for t in conversation.timings],
            "asr": {k: asr[k] - before[k] for k in asr},
        }

    async def main() -> list[dict]:
        rows = []
        warm = [
            {"kind": "question", "text": QUESTIONS["fr"][0][0], "expect": [], "when": ("quiet",)}
        ]
        await one("fr", "warmup", warm)
        for lang in langs:
            for name, steps in scenes(lang).items():
                rows.append(await one(lang, name, steps))
                print(f"loop {lang} {name}: done", file=sys.stderr)
        return rows

    rows = asyncio.run(main())
    out.write_text(json.dumps(rows, indent=1, ensure_ascii=False))
    print(f"-> {out}")


# -- Sophon ----------------------------------------------------------------


def run_sophon(langs: list[str], out: pathlib.Path, home: pathlib.Path) -> None:
    sys.path[:0] = [str(home / "app")]
    from engine import Brain, Session  # type: ignore[import-not-found]

    t = time.time()
    brain = Brain(
        str(home / "models-4b"),
        lang="en",
        voice="chelsie",
        sys_prompt=str(home / "app" / "system_prompt.json"),
    )
    brain.warmup()
    load_s = time.time() - t

    def one(lang: str, name: str, steps: list[dict]) -> dict:
        speaker = Speaker()
        events: list[dict] = []

        def play(x):  # noqa: ANN001
            now = time.monotonic()
            if x is None:
                speaker.stop(now)
                events.append({"ev": "play_stop", "t": now})
            else:
                speaker.push(len(x) / 24_000, now)

        def log(m: str) -> None:
            e = json.loads(m)
            e["t"] = time.monotonic()
            events.append(e)

        session = Session(brain, play, log=log)
        mic = Microphone(steps, lang, speaker)
        now0 = time.monotonic()
        mic.t0 = now0
        n = 0
        while True:
            due = paced(now0, n)
            time.sleep(max(0.0, due - time.monotonic()))
            f = mic.frame(due)
            if f is None:
                break
            session.feed(f)
            n += 1
        # Let a reply still being generated finish, so its timings are logged.
        time.sleep(2.0)
        session.close()
        return {
            "system": "sophon",
            "lang": lang,
            "scene": name,
            "t0": mic.t0,
            "user": mic.log,
            "agent": speaker.segments,
            "events": events,
        }

    rows = []
    one(
        "en",
        "warmup",
        [{"kind": "question", "text": QUESTIONS["en"][0][0], "expect": [], "when": ("quiet",)}],
    )
    for lang in langs:
        for name, steps in scenes(lang).items():
            rows.append(one(lang, name, steps))
            print(f"sophon {lang} {name}: done", file=sys.stderr)
    out.write_text(json.dumps({"load_s": load_s, "rows": rows}, indent=1, ensure_ascii=False))
    print(f"-> {out}")


# -- report ----------------------------------------------------------------


def _med(xs: list[float]) -> str:
    xs = [x for x in xs if x is not None]
    if not xs:
        return "–"
    return f"{statistics.median(xs):.2f} [{min(xs):.2f}–{max(xs):.2f}] n={len(xs)}"


def analyse(row: dict) -> dict:
    """What a listener would have heard, from the user log and the agent segments."""
    segs = row["agent"]
    user = row["user"]
    res: dict = {
        "latency": [],
        "premature": [],
        "stop": [],
        "not_stopped": 0,
        "bc_stopped": 0,
        "bc_resumed": 0,
        "bc_trials": 0,
        "trials_unanswered": 0,
        "too_short": 0,
    }

    def first_after(t: float, until: float = float("inf")) -> float | None:
        starts = [s["start"] for s in segs if t <= s["start"] < until]
        return min(starts) - t if starts else None

    for k, u in enumerate(user):
        if "skipped" in u:
            res["trials_unanswered"] += 1
            continue
        nxt = next((v["onset"] for v in user[k + 1 :] if "onset" in v), float("inf"))
        if u["kind"] in ("question", "pause_b"):
            res["latency"].append(first_after(u["end"], nxt))
        if u["kind"] == "pause_a":
            res["premature"].append(first_after(u["end"], nxt) is not None)
        if u["kind"] in ("interrupt", "backchannel"):
            live = [s for s in segs if s["start"] <= u["onset"] < s["end"]]
            if not live:
                res["too_short"] += 1
                continue
            seg = live[0]
            stopped = seg["cut"] and seg["end"] <= u["end"] + 0.5
            if u["kind"] == "interrupt":
                if stopped:
                    res["stop"].append(seg["end"] - u["onset"])
                else:
                    res["not_stopped"] += 1
            else:
                res["bc_trials"] += 1
                res["bc_stopped"] += stopped
                res["bc_resumed"] += (
                    stopped and first_after(seg["end"], seg["end"] + 4.0) is not None
                )
    return res


def stage_rtf(row: dict) -> dict:
    """Per-stage timings and real-time factors, from inside each system."""
    out: dict = {}
    if row["system"] == "loop":
        st = row["stages"]
        sent = [e for e in st if e["ev"] == "sentence" and e["audio_s"]]
        out["tts_rtf"] = [e["synth_s"] / e["audio_s"] for e in sent]
        out["first_sentence_s"] = [e["after_s"] for e in st if e["ev"] == "first_sentence"]
        out["llm_chars_per_s"] = [
            e["chars"] / e["gen_s"] for e in st if e["ev"] == "reply_text_done" and e["gen_s"] > 0
        ]
        a = row["asr"]
        out["asr_rtf"] = [a["compute_s"] / a["audio_s"]] if a["audio_s"] else []
        ends = [
            u["end"]
            for u in row["user"]
            if "end" in u and u["kind"] in ("question", "pause_b", "open")
        ]
        heard = [e["t"] for e in st if e["ev"] == "heard"]
        out["hear_s"] = [min((h - e for h in heard if h >= e), default=None) for e in ends]
        out["synth_first_s"] = []
        for e in [x for x in st if x["ev"] == "first_sentence"]:
            nxt = next((s for s in st if s["ev"] == "sentence" and s["t"] >= e["t"] - 0.01), None)
            if nxt:
                out["synth_first_s"].append(nxt["synth_s"])
    else:
        ev = row["events"]
        done = [
            e
            for e in ev
            if e.get("ev") == "reply_done" and not e.get("cancelled") and e.get("audio_s")
        ]
        out["gen_rtf"] = [e["sec"] / e["audio_s"] for e in done]
        out["endpoint_s"] = [e["after_silence_s"] for e in ev if e.get("ev") == "reply_start"]
        out["reply_to_audio_s"] = [e["since_start"] for e in ev if e.get("ev") == "first_audio"]
        out["tok1_s"] = [
            e.get("tok1") for e in ev if e.get("ev") == "first_audio" and e.get("tok1") is not None
        ]
    return out


def correct(row: dict) -> list[tuple[str, str, bool]]:
    """Each factual question, the agent's next reply, and whether it holds the expected word."""
    if row["system"] == "loop":
        replies = [t["text"] for t in row["texts"] if t["speaker"] == "agent"]
    else:
        replies = [
            e["text"]
            for e in row["events"]
            if e.get("ev") == "reply_done" and not e.get("cancelled")
        ]
    qs = [u for u in row["user"] if u["kind"] == "question"]
    return [
        (q["text"], r, any(w in r.lower() for w in q["expect"]))
        for q, r in zip(qs, replies, strict=False)
    ]


def report(files: list[pathlib.Path]) -> None:
    rows = []
    for f in files:
        data = json.loads(f.read_text())
        rows += data["rows"] if isinstance(data, dict) else data
    for lang in ("fr", "en"):
        print(f"\n=== {lang} ===")
        for system in ("loop", "sophon"):
            mine = [r for r in rows if r["system"] == system and r["lang"] == lang]
            if not mine:
                continue
            agg: dict = {}
            rtf: dict = {}
            for r in mine:
                for k, v in analyse(r).items():
                    agg[k] = agg.get(k, [] if isinstance(v, list) else 0) + v
                for k, v in stage_rtf(r).items():
                    rtf.setdefault(k, []).extend(v)
            print(f"\n{system}")
            print(f"  end of speech -> first sound   {_med(agg['latency'])}")
            print(
                f"  premature take-over in pause   {sum(agg['premature'])}/{len(agg['premature'])}"
            )
            print(
                f"  interrupt -> silence           {_med(agg['stop'])}"
                f"  not stopped {agg['not_stopped']},"
                f" reply over before cue {agg['too_short']}"
            )
            print(
                f"  back-channel: stopped {agg['bc_stopped']}/{agg['bc_trials']},"
                f" resumed {agg['bc_resumed']}"
            )
            print(f"  cues skipped (no answer)       {agg['trials_unanswered']}")
            for k, v in rtf.items():
                print(f"  {k:<30} {_med(v)}")
            for r in mine:
                if r["scene"] == "question":
                    for q, a, ok in correct(r):
                        print(f"    {'ok ' if ok else 'NO '} {q} -> {a[:90]}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("what", choices=["clips", "loop", "sophon", "report"])
    ap.add_argument("--lang", nargs="+", default=["fr", "en"])
    ap.add_argument("--sophon-home", type=pathlib.Path, default=os.environ.get("SOPHON_HOME"))
    a = ap.parse_args()
    if a.what == "sophon" and a.sophon_home is None:
        ap.error("the sophon run needs --sophon-home or SOPHON_HOME")
    if a.what == "clips":
        make_clips()
    elif a.what == "loop":
        run_loop(a.lang, HERE / "full_duplex_loop.json")
    elif a.what == "sophon":
        run_sophon(a.lang, HERE / "full_duplex_sophon.json", a.sophon_home)
    else:
        report(
            [
                p
                for p in (HERE / "full_duplex_loop.json", HERE / "full_duplex_sophon.json")
                if p.exists()
            ]
        )


if __name__ == "__main__":
    main()
