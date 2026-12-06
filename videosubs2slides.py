#!/usr/bin/env python3
import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".ts", ".m2ts", ".flv", ".wmv", ".mpg", ".mpeg", ".ogv"}
SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt"}
BITMAP_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
MAX_CLIP = 20.0
MERGE_GAP = 0.5
DUP_GAP = 3.0
RUN_GAP = 1.0
MIN_CUE = 0.4
MIN_CPS = 2.0
ANIM_FPS = 12
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

LANG_MAP = {
    "kor": "ko",
    "kr": "ko",
    "jpn": "ja",
    "jp": "ja",
    "eng": "en",
    "zho": "zh",
    "chi": "zh",
    "cmn": "zh",
    "cn": "zh",
    "spa": "es",
    "fra": "fr",
    "fre": "fr",
    "deu": "de",
    "ger": "de",
    "ita": "it",
    "por": "pt",
    "rus": "ru",
    "ara": "ar",
    "hin": "hi",
    "tha": "th",
    "vie": "vi",
    "ind": "id",
    "tur": "tr",
    "pol": "pl",
    "nld": "nl",
    "dut": "nl",
    "swe": "sv",
}
KNOWN_LANGS = set(LANG_MAP) | set(LANG_MAP.values())

TIME_RE = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d+)\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d+)")
TAG_RE = re.compile(r"<[^>]*>|\{[^}]*\}")
ANNOTATION_RE = re.compile(r"^\s*[\[(（［【].*[\])）］】]\s*$")  # noqa: RUF001

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{TITLE}}</title>
<style>
:root { color-scheme: light; }
* { box-sizing: border-box; border-radius: 0; }
body {
  margin: 0; background: #f5f5f5; color: #1a1a1a;
  font: 16px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans", "Noto Sans CJK JP", "Malgun Gothic", sans-serif;
}
main { max-width: 912px; margin: 0 auto; padding: 32px 16px 64px; }
h1 { font-size: 1.25rem; font-weight: 600; margin: 0 0 24px; }
h2 { font-size: 1rem; font-weight: 600; margin: 32px 0 16px; color: #555; }
.cards { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; align-items: start; }
.card { background: #fff; border: 1px solid #e0e0e0; }
.clip { display: block; width: 100%; height: auto; background: #000; cursor: pointer; }
audio { display: block; width: 100%; height: 40px; border-top: 1px solid #e0e0e0; }
table { width: calc(100% - 32px); margin: 12px 16px 14px; border: 0; border-collapse: collapse; }
td { border: 0; padding: 2px 0; vertical-align: top; }
td.lang {
  width: 1%; padding: 5px 14px 0 0; white-space: nowrap;
  font-size: 0.7rem; font-weight: 600; letter-spacing: 0.06em; text-transform: uppercase; color: #777;
}
td.spoiler { background: #111; color: #111; cursor: pointer; user-select: none; }
td.spoiler.revealed { background: transparent; color: inherit; user-select: text; }
@media (max-width: 927px) {
  main { max-width: 464px; }
  .cards { grid-template-columns: minmax(0, 1fr); }
}
</style>
</head>
<body>
<main>
<h1>{{TITLE}}</h1>
{{BODY}}
</main>
<script>
(function () {
  var audios = Array.prototype.slice.call(document.querySelectorAll("audio"));

  function setAnim(img, on) {
    if (!img || !img.dataset.anim) return;
    clearTimeout(img.timer);
    if (on) {
      img.src = img.dataset.anim + "?t=" + Date.now();
      img.timer = setTimeout(function () { setAnim(img, false); }, parseFloat(img.dataset.dur) * 1000 + 300);
    } else {
      img.src = img.dataset.still;
    }
  }

  document.querySelectorAll(".card").forEach(function (card) {
    var img = card.querySelector(".clip");
    var audio = card.querySelector("audio");
    if (img) {
      img.addEventListener("click", function () {
        if (audio) {
          if (audio.paused) audio.play(); else audio.pause();
        } else if (img.dataset.anim) {
          setAnim(img, img.src.indexOf(img.dataset.anim) < 0);
        }
      });
    }
    if (audio) {
      audio.addEventListener("play", function () {
        audios.forEach(function (other) { if (other !== audio) other.pause(); });
        setAnim(img, true);
      });
      ["pause", "ended"].forEach(function (name) {
        audio.addEventListener(name, function () { setAnim(img, false); });
      });
    }
  });

  document.querySelectorAll(".spoiler").forEach(function (cell) {
    cell.addEventListener("click", function () { cell.classList.toggle("revealed"); });
  });
})();
</script>
</body>
</html>
"""


@dataclass(kw_only=True)
class Options:
    sound: bool = True
    animate: bool = False
    image_res: int = 480
    order: list[str] | None = None
    primary: str | None = None
    spoiler_secondary: bool = False
    margin: float = 0.5
    merge_short: float = 1.5


@dataclass
class Cue:
    start: float
    end: float
    text: str


@dataclass(eq=False)
class Track:
    name: str
    lang: str
    cues: list[Cue]


@dataclass
class Card:
    texts: list[tuple[str, str]]
    dur: float
    image: str | None = None
    anim: str | None = None
    audio: str | None = None


def run(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
    """
    Run a command to completion, capturing its output.
    :param cmd: the command and its arguments
    """
    return subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)


def normalize_langcode(code: str) -> str:
    """
    Reduce a language tag or alias to a short lowercase code.
    :param code: ie "kor", "ko-KR", "JP"
    """
    code = code.strip().lower().replace("_", "-").split("-")[0]
    return LANG_MAP.get(code, code)[:3] or "und"


def parse_langs_csv(value: str) -> list[str] | None:
    """
    Parse a comma separated list of subtitle names or language codes.

    :param value: csv of track names or language codes, or "all"
    :return: the entries in order, or None for all tracks
    """
    names = [x.strip() for x in value.split(",") if x.strip()]
    return None if not names or any(x.casefold() == "all" for x in names) else names


def would_output_overwrite(output: Path) -> bool:
    """
    :param output: output directory
    :return: whether generating would replace previously generated files
    """
    return any((output / name).exists() for name in ("index.html", "img", "audio"))


def to_only_lower_asciinumeric(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def name_key(name: str) -> str:
    """
    :param name: track name
    :return: a form of the name that ignores case and punctuation, used to match tracks across videos
    """
    return to_only_lower_asciinumeric(name) or name.casefold()


def find_tracks(tracks: list[Track], query: str) -> list[Track]:
    """
    :param tracks: the tracks of a video
    :param query: a track name, or failing that a language code
    :return: the matching tracks
    """
    key = name_key(query)
    if by_name := [t for t in tracks if name_key(t.name) == key]:
        return by_name
    lang = normalize_langcode(query)
    return [t for t in tracks if t.lang == lang]


def select_tracks(name: str, tracks: list[Track], order: list[str] | None, primary: str | None, log: Callable[[str], None]) -> list[Track]:
    """
    Decide which subtitle tracks of a video are used, primary first.

    :param name: video name, for messages
    :param tracks: all tracks of the video in their discovered order
    :param order: track names or language codes to use, in order, or None for all tracks
    :param primary: track name or language code that is made the primary track, overriding the order
    :param log: message sink
    :return: the ordered tracks, the first one is primary, empty if the video cannot be used
    """
    if order is None:
        chosen = list(tracks)
    else:
        chosen = []
        for query in order:
            if not (found := find_tracks(tracks, query)):
                log(f"{name}: no subtitles for {query}")
            for track in found:
                if track not in chosen:
                    chosen.append(track)
    if primary:
        if found := find_tracks(tracks, primary):
            chosen = [found[0], *(t for t in chosen if t is not found[0])]
        else:
            log(f"{name}: primary subtitle {primary} not found, using the default")
    if not chosen:
        log(f"{name}: no usable subtitles, skipping")
    return chosen


def unique_tracks(found: list[tuple[Path, list[Track]]]) -> list[Track]:
    """
    :param found: the result of collect
    :return: one representative track per distinct track name, in order of first appearance
    """
    seen: dict[str, Track] = {}
    for _, tracks in found:
        for track in tracks:
            seen.setdefault(name_key(track.name), track)
    return list(seen.values())


def clean_cues(cues: list[Cue]) -> list[Cue]:
    """
    Merge repeated cues and drop cues that do not correspond to speech.

    Identical cues that overlap, or follow each other directly, become one cue. Cues that are very short, are only
    a sound annotation, or are sparse, long-lasting text sitting on top of other subtitles (signs, titles)
    are removed.

    :param cues: cues sorted by start time
    :return: the remaining cues
    """
    merged: list[Cue] = []
    latest: dict[str, Cue] = {}
    for cue in cues:
        key = to_only_lower_asciinumeric(cue.text)
        if (prev := latest.get(key)) and cue.start <= prev.end + (DUP_GAP if merged[-1] is prev else MERGE_GAP):
            prev.end = max(prev.end, cue.end)
        else:
            merged.append(cue)
            latest[key] = cue

    speech = [c for c in merged if c.end - c.start >= MIN_CUE and not all(ANNOTATION_RE.match(line) for line in c.text.split("\n"))]
    result: list[Cue] = []
    active: list[Cue] = []
    for i, cue in enumerate(speech):
        active = [o for o in active if o.end > cue.start]
        j = i + 1
        while j < len(speech) and speech[j].start < cue.end:
            j += 1
        covered, edge = 0.0, cue.start
        for other in active + speech[i + 1 : j]:
            if (hi := min(other.end, cue.end)) > (lo := max(other.start, edge)):
                covered += hi - lo
                edge = hi
        active.append(cue)
        dur = cue.end - cue.start
        if covered >= MIN_CUE and len("".join(cue.text.split())) / dur < MIN_CPS:
            continue
        result.append(cue)
    return result


def merge_runs(cues: list[Cue], limit: float) -> list[Cue]:
    """
    Combine runs of consecutive short cues into single cues.

    :param cues: cues sorted by start time
    :param limit: cues shorter than this many seconds are merged, 0 disables merging
    :return: the resulting cues, the input is not modified
    """
    if limit <= 0:
        return cues
    out: list[Cue] = []
    open_run = False
    for cue in cues:
        short = cue.end - cue.start < limit
        if open_run and short and cue.start - out[-1].end <= RUN_GAP and cue.end - out[-1].start <= MAX_CLIP:
            last = out[-1]
            out[-1] = Cue(last.start, max(last.end, cue.end), f"{last.text}\n{cue.text}")
        else:
            out.append(cue)
            open_run = short
    return out


def parse_srt(data: str) -> list[Cue]:
    """
    :param data: SRT formatted text
    :return: non-empty cues sorted by start time
    """
    cues = []
    for block in re.split(r"\n\s*\n", data.replace("\r\n", "\n").strip()):
        lines = block.split("\n")
        if (i := next((n for n, line in enumerate(lines) if "-->" in line), None)) is None:
            continue
        if not (m := TIME_RE.search(lines[i])):
            continue
        h1, m1, s1, f1, h2, m2, s2, f2 = m.groups()
        start = int(h1) * 3600 + int(m1) * 60 + int(s1) + float(f"0.{f1}")
        end = int(h2) * 3600 + int(m2) * 60 + int(s2) + float(f"0.{f2}")
        kept: dict[str, str] = {}
        for line in TAG_RE.sub("", "\n".join(lines[i + 1 :])).splitlines():
            if key := to_only_lower_asciinumeric(line):
                kept.setdefault(key, line.strip())
        if kept:
            cues.append(Cue(start, max(end, start), "\n".join(kept.values())))
    return clean_cues(sorted(cues, key=lambda c: c.start))


def extract_cues(src: Path, *map_args: str) -> list[Cue]:
    """
    Convert a subtitle file or stream to cues using ffmpeg.

    :param src: subtitle file, or a video containing the stream
    :param map_args: extra ffmpeg arguments selecting a stream
    """
    return parse_srt(run(["ffmpeg", "-v", "error", "-i", str(src), *map_args, "-f", "srt", "-"]).stdout.decode("utf-8", "replace"))


def collect(inputs: list[Path], log: Callable[[str], None]) -> list[tuple[Path, list[Track]]]:
    """
    Gather the subtitle tracks of each video, embedded first and then external.

    Embedded tracks are named after their title tag, falling back to their language. External files are named after
    the part of the filename following the video name. Tracks of a video sharing a name keep only the one with the
    most cues.

    :param inputs: videos and subtitle files
    :param log: message sink
    :return: per video, its tracks in discovered order
    """
    inputs = list(dict.fromkeys(inputs))
    videos = [p for p in inputs if p.suffix.lower() in VIDEO_EXTS]
    subs = [p for p in inputs if p.suffix.lower() in SUB_EXTS]
    for p in inputs:
        if p not in videos and p not in subs:
            log(f"Skipping unsupported file: {p.name}")
    if not videos:
        raise ValueError("No video files were given")

    tracks: dict[Path, dict[str, Track]] = {video: {} for video in videos}

    def keep(video: Path, track: Track) -> None:
        key = name_key(track.name)
        if len(track.cues) > len(tracks[video][key].cues if key in tracks[video] else ()):
            tracks[video][key] = track

    for video in videos:
        probe = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-select_streams", "s", str(video)])
        for n, stream in enumerate(json.loads(probe.stdout or b"{}").get("streams", [])):
            if stream.get("codec_name") in BITMAP_SUBS or stream.get("disposition", {}).get("forced"):
                continue
            tags = {k.lower(): v for k, v in stream.get("tags", {}).items()}
            lang = normalize_langcode(tags.get("language", "und"))
            name = str(tags.get("title") or "").strip() or (lang if lang != "und" else f"track {n + 1}")
            keep(video, Track(name, lang, extract_cues(video, "-map", f"0:s:{n}")))

    for sub in subs:
        owners = [v for v in videos if v.parent == sub.parent and sub.name.startswith(v.stem)]
        if not (owner := max(owners, key=lambda v: len(v.stem), default=None) or (videos[0] if len(videos) == 1 else None)):
            log(f"Could not match {sub.name} to a video, skipping")
            continue
        lang = next((n for part in reversed(sub.name.split(".")[1:-1][-2:]) if (n := normalize_langcode(part)) in KNOWN_LANGS), "und")
        rest = sub.stem[len(owner.stem) :] if sub.stem.startswith(owner.stem) else sub.stem
        name = rest.strip(" ._-") or (lang if lang != "und" else "external")
        keep(owner, Track(name, lang, extract_cues(sub)))

    return [(video, list(found.values())) for video, found in tracks.items()]


def render(title: str, sections: list[tuple[str, list[Card]]], opts: Options) -> str:
    """
    :param title: page title
    :param sections: per video name and cards, the first text of each card is the primary subtitle
    :param opts: generation options
    :return: the index.html contents
    """
    parts = []
    for name, cards in sections:
        if len(sections) > 1:
            parts.append(f"<h2>{html.escape(name)}</h2>")
        parts.append('<div class="cards">')
        for card in cards:
            parts.append('<article class="card">')
            if card.image:
                anim = f' data-anim="{card.anim}" data-dur="{card.dur:.2f}"' if card.anim else ""
                parts.append(f'<img class="clip" src="{card.image}" data-still="{card.image}"{anim} loading="lazy" alt="">')
            if card.audio:
                parts.append(f'<audio controls preload="none" src="{card.audio}"></audio>')
            parts.append("<table>")
            for i, (label, text) in enumerate(card.texts):
                cls = "text spoiler" if i and opts.spoiler_secondary else "text"
                body = html.escape(text).replace("\n", "<br>")
                parts.append(f'<tr><td class="lang">{html.escape(label)}</td><td class="{cls}">{body}</td></tr>')
            parts.append("</table>")
            parts.append("</article>")
        parts.append("</div>")
    values = {"TITLE": html.escape(title), "BODY": "\n".join(parts)}
    return re.sub(r"\{\{(TITLE|BODY)\}\}", lambda m: values[m[1]], PAGE)


def generate(inputs: list[Path], output: Path, opts: Options, *, progress: Callable[[int, int, str], None] | None = None, log: Callable[[str], None] = print) -> Path:
    """
    Extract media and write the HTML page.

    :param inputs: videos and subtitle files
    :param output: output directory, previously generated files in it are replaced
    :param opts: generation options
    :param progress: called with (done, total, current file) as media is extracted
    :param log: message sink
    :return: path of the generated index.html
    """
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        raise RuntimeError("ffmpeg and ffprobe were not found on PATH")
    if opts.animate and b"libwebp_anim" not in run(["ffmpeg", "-hide_banner", "-encoders"]).stdout:
        raise RuntimeError("This ffmpeg build has no libwebp_anim encoder, which is needed to animate images")

    log("Reading subtitles...")
    sections: list[tuple[str, list[Card]]] = []
    jobs: list[tuple[Card, str, list[str], str]] = []
    scale = f"scale=-2:'min(ih,{opts.image_res})'"
    for vi, (video, tracks) in enumerate(collect(inputs, log), 1):
        if not (chosen := select_tracks(video.name, tracks, opts.order, opts.primary, log)):
            continue
        log(f"{video.name}: primary '{chosen[0].name}'" + (f", then {', '.join(repr(t.name) for t in chosen[1:])}" if len(chosen) > 1 else ""))

        cards = []
        for n, cue in enumerate(merge_runs(chosen[0].cues, opts.merge_short), 1):
            texts = [(chosen[0].name, cue.text)]
            for track in chosen[1:]:
                hits: dict[str, str] = {}
                for other in track.cues:
                    if other.start < cue.end + opts.margin and other.end > cue.start - opts.margin:
                        hits.setdefault(to_only_lower_asciinumeric(other.text), other.text)
                if hits:
                    texts.append((track.name, "\n".join(hits.values())))
            card = Card(texts, dur := min(max(cue.end - cue.start, 0.3), MAX_CLIP))
            cards.append(card)

            base = f"{vi:02d}_{n:05d}"
            seek = ["-ss", f"{cue.start:.3f}", "-t", f"{dur:.3f}", "-i", str(video)]
            still = ["-ss", f"{cue.start + dur / 2:.3f}", "-i", str(video), "-frames:v", "1", "-an", "-sn", "-vf", scale, "-q:v", "3"]
            jobs.append((card, "image", ["ffmpeg", "-v", "error", "-y", *still, str(output / f"img/{base}.jpg")], f"img/{base}.jpg"))
            if opts.animate:
                anim = ["-an", "-sn", "-vf", f"fps={ANIM_FPS},{scale}", "-c:v", "libwebp_anim", "-quality", "50", "-loop", "0"]
                jobs.append((card, "anim", ["ffmpeg", "-v", "error", "-y", *seek, *anim, str(output / f"img/{base}.webp")], f"img/{base}.webp"))
            if opts.sound:
                audio = ["-vn", "-sn", "-map", "0:a:0?", "-c:a", "libmp3lame", "-q:a", "5"]
                jobs.append((card, "audio", ["ffmpeg", "-v", "error", "-y", *seek, *audio, str(output / f"audio/{base}.mp3")], f"audio/{base}.mp3"))
        sections.append((video.stem, cards))

    if not jobs:
        raise RuntimeError("No subtitles were found to build cards from")

    for name in ("index.html", "img", "audio"):
        if (path := output / name).is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    (output / "img").mkdir(parents=True, exist_ok=True)
    (output / "audio").mkdir(parents=True, exist_ok=True)

    log(f"Extracting {len(jobs)} files...")
    done = 0
    with ThreadPoolExecutor(os.cpu_count() or 4) as pool:
        futures = {pool.submit(lambda c=cmd, p=output / rel: run(c).returncode == 0 and p.is_file() and p.stat().st_size > 0): (card, attr, rel) for card, attr, cmd, rel in jobs}
        for future in as_completed(futures):
            card, attr, rel = futures[future]
            if future.result():
                setattr(card, attr, rel)
            else:
                log(f"Failed to extract {rel}")
            done += 1
            if progress:
                progress(done, len(jobs), rel)

    index = output / "index.html"
    index.write_text(render(", ".join(name for name, _ in sections), sections, opts), encoding="utf-8")
    log(f"Wrote {index}")
    return index


def run_gui(args: argparse.Namespace) -> int:
    """
    Open the graphical interface.
    :param args: parsed command line, used to pre-fill the settings
    """
    from PyQt6.QtCore import Qt, QThread, pyqtSignal
    from PyQt6.QtWidgets import (
        QAbstractItemView,
        QApplication,
        QCheckBox,
        QDoubleSpinBox,
        QFileDialog,
        QFormLayout,
        QGroupBox,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QListWidget,
        QListWidgetItem,
        QMessageBox,
        QProgressBar,
        QPushButton,
        QSpinBox,
        QVBoxLayout,
        QWidget,
    )

    style = """
    * { border-radius: 0px; }
    QGroupBox { border: 1px solid palette(mid); margin-top: 12px; padding: 12px 8px 8px 8px; font-weight: bold; }
    QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 4px; }
    QGroupBox QLabel, QGroupBox QCheckBox { font-weight: normal; }
    QPushButton { border: 1px solid palette(mid); background: palette(button); color: palette(button-text); padding: 4px 12px; }
    QPushButton:hover { background: palette(midlight); }
    QPushButton:disabled { color: palette(placeholder-text); }
    QPushButton#generate { background: palette(highlight); color: palette(highlighted-text); border: 1px solid palette(highlight); padding: 10px; font-weight: bold; }
    QPushButton#generate:disabled { background: palette(mid); border-color: palette(mid); }
    QLineEdit, QListWidget, QSpinBox, QDoubleSpinBox { border: 1px solid palette(mid); background: palette(base); color: palette(text); padding: 2px; }
    QProgressBar { border: 1px solid palette(mid); text-align: center; }
    QProgressBar::chunk { background: palette(highlight); }
    """

    class Worker(QThread):
        progress = pyqtSignal(int, int, str)
        message = pyqtSignal(str)
        done = pyqtSignal(str)
        failed = pyqtSignal(str)

        def __init__(self, inputs: list[Path], output: Path, opts: Options) -> None:
            super().__init__()
            self.m_args = (inputs, output, opts)

        def run(self) -> None:
            try:
                index = generate(*self.m_args, progress=self.progress.emit, log=self.message.emit)
            except (RuntimeError, ValueError, OSError) as e:
                self.failed.emit(str(e))
                return
            self.done.emit(str(index))

    class Scanner(QThread):
        scanned = pyqtSignal(int, object)

        def __init__(self, token: int, inputs: list[Path]) -> None:
            super().__init__()
            self.m_token = token
            self.m_inputs = inputs

        def run(self) -> None:
            try:
                found = collect(self.m_inputs, lambda msg: None)
            except (ValueError, OSError):
                found = []
            self.scanned.emit(self.m_token, found)

    class Window(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("Subtitle Cards")
            self.resize(640, 860)
            self.m_worker: Worker | None = None
            self.m_scans: list[Scanner] = []
            self.m_token = 0
            self.m_found: list[tuple[Path, list[Track]]] | None = []
            self.m_initial = True
            root = QVBoxLayout(self)

            files_box = QGroupBox("Input files (videos and subtitles)")
            files_layout = QVBoxLayout(files_box)
            self.files = QListWidget()
            self.files.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
            files_layout.addWidget(self.files)
            row = QHBoxLayout()
            for text, slot in (("Add files...", self.add_files), ("Remove selected", self.remove_selected), ("Clear", self.clear_files)):
                button = QPushButton(text)
                button.clicked.connect(slot)
                row.addWidget(button)
            row.addStretch()
            files_layout.addLayout(row)
            self.count_label = QLabel()
            files_layout.addWidget(self.count_label)
            root.addWidget(files_box, 1)

            out_box = QGroupBox("Output")
            out_layout = QHBoxLayout(out_box)
            self.out = QLineEdit(str(args.output or ""))
            self.out.setPlaceholderText("Output directory")
            browse = QPushButton("Browse...")
            browse.clicked.connect(self.browse)
            out_layout.addWidget(self.out)
            out_layout.addWidget(browse)
            root.addWidget(out_box)

            tracks_box = QGroupBox("Subtitle tracks (checked tracks are used, the first checked one is primary)")
            tracks_layout = QHBoxLayout(tracks_box)
            self.subs = QListWidget()
            self.subs.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            self.subs.itemChanged.connect(self.on_subs_changed)
            tracks_layout.addWidget(self.subs, 1)
            arrows = QVBoxLayout()
            for text, tip, delta in (("▲", "Move up", -1), ("▼", "Move down", 1)):
                button = QPushButton(text)
                button.setToolTip(tip)
                button.clicked.connect(lambda _=False, d=delta: self.move_sub(d))
                arrows.addWidget(button)
            arrows.addStretch()
            tracks_layout.addLayout(arrows)
            root.addWidget(tracks_box, 1)

            subs_box = QGroupBox("Subtitles")
            subs_form = QFormLayout(subs_box)
            self.margin = QDoubleSpinBox()
            self.margin.setRange(0, 10)
            self.margin.setSingleStep(0.1)
            self.margin.setSuffix(" s")
            self.margin.setValue(args.margin)
            self.merge_short = QDoubleSpinBox()
            self.merge_short.setRange(0, 10)
            self.merge_short.setSingleStep(0.1)
            self.merge_short.setSuffix(" s")
            self.merge_short.setValue(args.merge_short)
            self.merge_short.setToolTip("Runs of consecutive subtitles shorter than this are merged into one card. 0 disables.")
            self.merge_short.valueChanged.connect(self.update_count)
            self.spoiler = QCheckBox("Black out secondary languages until clicked")
            self.spoiler.setChecked(args.spoiler_secondary)
            subs_form.addRow("Timing margin:", self.margin)
            subs_form.addRow("Merge shorter than:", self.merge_short)
            subs_form.addRow(self.spoiler)
            root.addWidget(subs_box)

            media_box = QGroupBox("Media")
            media_form = QFormLayout(media_box)
            self.res = QSpinBox()
            self.res.setRange(64, 4320)
            self.res.setSuffix(" px")
            self.res.setValue(args.image_res)
            self.sound = QCheckBox("Extract audio")
            self.sound.setChecked(not args.no_sound)
            self.animate = QCheckBox("Animate images")
            self.animate.setChecked(args.animate_images)
            media_form.addRow("Image height:", self.res)
            media_form.addRow(self.sound)
            media_form.addRow(self.animate)
            root.addWidget(media_box)

            self.status = QLabel("")
            self.bar = QProgressBar()
            self.bar.setValue(0)
            self.generate_button = QPushButton("GENERATE")
            self.generate_button.setObjectName("generate")
            self.generate_button.clicked.connect(self.start)
            root.addWidget(self.status)
            root.addWidget(self.bar)
            root.addWidget(self.generate_button)
            self.update_count()

        def add_files(self) -> None:
            exts = " ".join(f"*{e}" for e in sorted(VIDEO_EXTS | SUB_EXTS))
            paths, _ = QFileDialog.getOpenFileNames(self, "Add files", "", f"Videos and subtitles ({exts});;All files (*)")
            existing = {self.files.item(i).text() for i in range(self.files.count())}
            self.files.addItems([p for p in paths if p not in existing])
            self.rescan()

        def remove_selected(self) -> None:
            for item in self.files.selectedItems():
                self.files.takeItem(self.files.row(item))
            self.rescan()

        def clear_files(self) -> None:
            self.files.clear()
            self.rescan()

        def rescan(self) -> None:
            self.m_token += 1
            self.m_scans = [s for s in self.m_scans if s.isRunning()]
            if not (count := self.files.count()):
                self.m_found = []
                self.populate_subs()
                self.update_count()
                return
            self.m_found = None
            self.update_count()
            scan = Scanner(self.m_token, [Path(self.files.item(i).text()).resolve() for i in range(count)])
            scan.scanned.connect(self.on_scanned)
            self.m_scans.append(scan)
            scan.start()

        def on_scanned(self, token: int, found: object) -> None:
            if token == self.m_token:
                self.m_found = found
                self.populate_subs()
                self.update_count()

        def subs_state(self) -> list[tuple[str, bool]]:
            """
            :return: the track list as (name, checked) in its current order
            """
            items = [self.subs.item(i) for i in range(self.subs.count())]
            return [(item.data(Qt.ItemDataRole.UserRole), item.checkState() == Qt.CheckState.Checked) for item in items]

        def selected_order(self) -> list[str]:
            return [name for name, checked in self.subs_state() if checked]

        def populate_subs(self) -> None:
            """
            Refresh the track list from the scanned files, keeping the order and checks of tracks that are still there.
            The first time tracks appear, the list is arranged according to --langs and --primary.
            """
            reps = unique_tracks(self.m_found or [])
            if self.m_initial and reps:
                self.m_initial = False
                chosen = select_tracks("", reps, parse_langs_csv(args.langs), args.primary, lambda msg: None)
                entries = [(t, True) for t in chosen] + [(t, False) for t in reps if t not in chosen]
            else:
                by_key = {name_key(t.name): t for t in reps}
                entries = [(by_key[name_key(n)], c) for n, c in self.subs_state() if name_key(n) in by_key]
                known = {name_key(t.name) for t, _ in entries}
                entries += [(t, True) for t in reps if name_key(t.name) not in known]

            self.subs.blockSignals(True)
            self.subs.clear()
            for track, checked in entries:
                item = QListWidgetItem(track.name)
                item.setData(Qt.ItemDataRole.UserRole, track.name)
                item.setToolTip(f"Language: {track.lang}")
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                self.subs.addItem(item)
            self.subs.blockSignals(False)
            self.refresh_subs()

        def refresh_subs(self) -> None:
            """
            Mark the first checked track as primary.
            """
            self.subs.blockSignals(True)
            primary_found = False
            for i in range(self.subs.count()):
                item = self.subs.item(i)
                name = item.data(Qt.ItemDataRole.UserRole)
                checked = item.checkState() == Qt.CheckState.Checked
                item.setText(f"{name}   (primary)" if checked and not primary_found else name)
                primary_found = primary_found or checked
            self.subs.blockSignals(False)

        def on_subs_changed(self, _item: QListWidgetItem) -> None:
            self.refresh_subs()
            self.update_count()

        def move_sub(self, delta: int) -> None:
            row = self.subs.currentRow()
            new = row + delta
            if row < 0 or not 0 <= new < self.subs.count():
                return
            self.subs.blockSignals(True)
            item = self.subs.takeItem(row)
            self.subs.insertItem(new, item)
            self.subs.setCurrentRow(new)
            self.subs.blockSignals(False)
            self.refresh_subs()
            self.update_count()

        def update_count(self) -> None:
            if self.m_found is None:
                self.count_label.setText("Counting subtitle cards...")
                return
            order = self.selected_order()
            total = 0
            for video, tracks in self.m_found:
                if chosen := select_tracks(video.name, tracks, order, None, lambda msg: None):
                    total += len(merge_runs(chosen[0].cues, self.merge_short.value()))
            self.count_label.setText(f"Subtitle cards to extract: {total}" if self.files.count() else "Add files to see how many cards will be extracted")

        def closeEvent(self, event) -> None:
            for scan in self.m_scans:
                scan.wait()
            super().closeEvent(event)

        def browse(self) -> None:
            if directory := QFileDialog.getExistingDirectory(self, "Output directory", self.out.text()):
                self.out.setText(directory)

        def start(self) -> None:
            if not (count := self.files.count()):
                QMessageBox.warning(self, "No input", "Add at least one video file.")
                return
            if not (text := self.out.text().strip()):
                QMessageBox.warning(self, "No output", "Choose an output directory.")
                return
            if self.m_found is None:
                QMessageBox.information(self, "Scanning", "Still reading subtitles, try again in a moment.")
                return
            if not (order := self.selected_order()):
                QMessageBox.warning(self, "No subtitles", "Check at least one subtitle track.")
                return
            output = Path(text)
            if would_output_overwrite(output) and QMessageBox.question(self, "Overwrite?", f"{output} already contains generated files. Overwrite them?") != QMessageBox.StandardButton.Yes:
                return
            opts = Options(
                sound=self.sound.isChecked(),
                animate=self.animate.isChecked(),
                image_res=self.res.value(),
                order=order,
                spoiler_secondary=self.spoiler.isChecked(),
                margin=self.margin.value(),
                merge_short=self.merge_short.value(),
            )
            self.generate_button.setEnabled(False)
            self.bar.setValue(0)
            self.status.setText("Starting...")
            self.m_worker = Worker([Path(self.files.item(i).text()).resolve() for i in range(count)], output, opts)
            self.m_worker.message.connect(self.status.setText)
            self.m_worker.progress.connect(self.on_progress)
            self.m_worker.done.connect(self.on_done)
            self.m_worker.failed.connect(self.on_failed)
            self.m_worker.start()

        def on_progress(self, done: int, total: int, name: str) -> None:
            self.bar.setMaximum(total)
            self.bar.setValue(done)
            self.status.setText(f"{done}/{total}  {name}")

        def on_done(self, index: str) -> None:
            self.generate_button.setEnabled(True)
            self.status.setText(f"Done: {index}")
            QMessageBox.information(self, "Done", f"Wrote {index}")

        def on_failed(self, message: str) -> None:
            self.generate_button.setEnabled(True)
            self.status.setText("Failed")
            QMessageBox.critical(self, "Error", message)

    app = QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    app.setStyleSheet(style)
    window = Window()
    window.show()
    return app.exec()


def main() -> int:
    ap = argparse.ArgumentParser(description="Convert video + sub to servable webpage of each sub clip.")
    ap.add_argument("-i", "--input", nargs="+", type=Path, metavar="FILE", help="video + [sub files], omit for interactive GUI")
    ap.add_argument("-o", "--output", type=Path, help="output directory")
    ap.add_argument("-f", "--force", action="store_true", help="force overwrite existing files in output")
    ap.add_argument("--no-sound", action="store_true", help="do not extract audio")
    ap.add_argument("--animate-images", action="store_true", help="save clips as animated images")
    ap.add_argument("--image-res", type=int, default=480, help="image height in pixels (default: 480)")
    ap.add_argument("--langs", default="all", help='csv of subtitle track names or language codes, in order, the first is primary (default: all, in the order found)')
    ap.add_argument("--primary", metavar="NAME", help="track name or language code to use as the primary subtitle (override)")
    ap.add_argument("--spoiler-secondary", action="store_true", help="spoiler non-primary subtitles")
    ap.add_argument("--margin", type=float, default=0.5, help="seconds of timing slack when matching other languages (default: 0.5)")
    ap.add_argument("--merge-short", type=float, default=1.5, help="merge runs of consecutive subtitles shorter than this many seconds, 0 disables (default: 1.5)")
    args = ap.parse_args()

    if not args.input:
        return run_gui(args)
    if not args.output:
        ap.error("-o/--output is required with -i/--input")

    opts = Options(
        sound=not args.no_sound,
        animate=args.animate_images,
        image_res=args.image_res,
        order=parse_langs_csv(args.langs),
        primary=args.primary,
        spoiler_secondary=args.spoiler_secondary,
        margin=args.margin,
        merge_short=args.merge_short,
    )
    if would_output_overwrite(args.output) and not args.force and input(f"{args.output} already contains generated files. Overwrite? [Y/n] ").strip().lower() not in ("", "y", "yes"):
        print("Aborted.")
        return 1
    try:
        generate([p.resolve() for p in args.input], args.output, opts, progress=lambda done, total, name: print(f"\r[{done}/{total}] {name}\x1b[K", end="", flush=True), log=print)
    except (RuntimeError, ValueError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
