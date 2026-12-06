# video-subs-to-slides

A simple python program to take a video, subtitles, and convert them to a servable html directory of each subtitle clip + image. Supports:

- Multilingual subs with spoilering of non-primary (useful for language learning)
- Audio and visual (and option for animated images) for the subtitle


## Screenshots

| Screenshot | Description |
|---|---|
| <img src="img/screenshot1.png" width="480"> | Main interface |
| <img src="img/screenshot2.png" width="480"> | Example output |

## Requirements

- Python3.13 or higher
- `ffmpeg` and `ffprobe` on your `PATH`
    - `--animate-images` needs an ffmpeg build with the `libwebp_anim` encoder (most builds have it)
- PyQt6 (only used for the GUI). On Linux the Qt xcb plugin may need `libxcb-cursor0`.

## Install

With [uv](https://docs.astral.sh/uv/):

```sh
uv venv --python 3.13
uv pip install -r requirements.txt
uv run videosubs2slides.py
```

With a Python venv:

```sh
python3.13 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python videosubs2slides.py
```

With plain pip:

```sh
pip install -r requirements.txt
python videosubs2slides.py
```

## Usage

Run without `-i` to open the GUI. Any other flags you pass pre-fill its settings.

```sh
./videosubs2slides.py -i movie.mkv -o out --langs=ko,en --animate-images --spoiler-secondary
./videosubs2slides.py -i movie.mp4 movie.ko.srt movie.en.srt -o out
```

Only the generated `index.html`, `img/` and `audio/` in the output directory are replaced.

## Notes

- External subtitle files are matched to a video by filename prefix, and the language is read from the
  name (`movie.ko.srt`). Use the GUI to rearrange by filename/track.
- With `--langs=all` the primary language is the first one found, unless `--primary` overrides it.
- Image based subtitles (PGS, VobSub) are skipped.
- Clips are capped at 20 seconds.
