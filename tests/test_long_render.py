import numpy as np
from PIL import Image

from ytagent.media import widescreen as ws
from ytagent.media.render import ffmpeg
from ytagent.media.voice import _write_wav


def test_render_two_parts_with_exact_length(tmp_path):
    """Real FFmpeg: a photo, a portrait photo and a 4:3 clip in one part; joined picture and sound match."""
    from ytagent.media.reactions import render_host_frames

    Image.effect_noise((800, 450), 60).convert("RGB").save(tmp_path / "wide.jpg")
    Image.effect_noise((300, 500), 60).convert("RGB").save(tmp_path / "tall.jpg")
    ffmpeg(["-f", "lavfi", "-i", "testsrc=s=320x240:d=1:r=25", str(tmp_path / "old.mp4")])
    parts = []
    for n, segs in enumerate([[("wide.jpg", 20, True), ("tall.jpg", 20, True)], [("old.mp4", 45, False)]]):
        work = tmp_path / f"p{n}"
        work.mkdir()
        frames = sum(f for _, f, _ in segs)
        host = render_host_frames(frames / 30, np.zeros(frames), work / "host", 30)
        out = tmp_path / f"part_{n}.mp4"
        ws.render_part([ws.WideSegment(tmp_path / p, f, still) for p, f, still in segs],
                       ws.part_ass("Chapter" if n else "", [(0.2, 1.0, "1920")], None), host, work, out)
        parts.append(out)
    seconds = 85 / 30
    t = np.arange(round(seconds * 24000)) / 24000
    _write_wav(tmp_path / "voice.wav", 0.3 * np.sin(2 * np.pi * 220 * t).astype(np.float32), 24000)
    final = ws.join(parts, tmp_path / "voice.wav", tmp_path)
    assert ws.qa_long(final, seconds, 2, 4) == []
    assert Image.open(ws.thumbnail(tmp_path / "old.mp4", False, "Living bridges", tmp_path / "t.jpg")).size == (1280, 720)
