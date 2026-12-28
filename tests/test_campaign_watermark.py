"""Render custom campaign watermark above overlapping overlays without production media."""
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, ".")
from studio import creators, render, templates


def paint(path, size, rgb):
    Image.new("RGB", size, rgb).save(path)


def main():
    e = creators._campaign({"name": "Test", "logo_pos": "custom", "logo_x": "65", "logo_y": "35"})
    assert (e["logo_pos"], e["logo_x"], e["logo_y"]) == ("custom", 65, 35)
    legacy = creators._campaign({"name": "Old"})
    assert legacy["logo_pos"] == "tl" and legacy["logo_enabled"] is True
    assert creators._campaign({"name": "Off", "logo_enabled": False})["logo_enabled"] is False
    assert creators.logo_percent(-20) == 0 and creators.logo_percent(140) == 100

    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        work = root / "work"
        work.mkdir()
        src = root / "source.mp4"
        logo = root / "logo.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:size=1080x1920:rate=24:duration=1",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "1",
                        "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)], check=True)
        paint(logo, (160, 80), (255, 0, 0))
        # Exercise the real campaign set-up persistence, while isolating files and cached account state.
        key = "1234abcd"
        saved = creators._campaign({"key": key, "name": "Test", "logo": logo.name,
                                    "logo_pos": "custom", "logo_x": 65, "overlay_text": "Manual note"})
        other = creators._campaign({"key": "abcd1234", "name": "Other", "logo": logo.name})
        with creators.ctx.as_user("watermark-test"), patch.object(creators, "_lib_dir", return_value=root), patch.object(creators, "_lib_mem", {}), patch.object(creators.ctx, "bump"):
            creators._lib_write([saved, other])
            off, _ = creators.lib_edit(key, {"logo_enabled": False})
            assert off["logo"] == logo.name and logo.is_file()
            creators._lib_mem.clear()
            assert creators.clip_extras(None, key) == {"note": "Manual note"}
            assert creators.clip_extras(None, other["key"])["logo"]["path"] == str(logo)
            try:
                creators.lib_edit(key, {"logo_enabled": "false"})
            except ValueError:
                pass
            else:
                raise AssertionError("invalid boolean accepted")
            off_extras = creators.clip_extras(None, key)
            creators.lib_edit(key, {"logo_enabled": True})
            creators._lib_mem.clear()
            assert creators.clip_extras(None, key)["logo"]["x"] == 65
        look = templates.legacy("bounce", "crop")
        ass = "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n[Events]\n"

        def emoji(ch, file, size):
            paint(file, (340, 160), (0, 255, 0))
            return True

        with patch.object(render, "emoji_png", emoji), patch.object(render, "_qsv_ok", False):
            render._render_in(work, src, root, "test", 0, 0.6, "crop", 1920, ass, look, None, "", None,
                              {"emoji": [{"ch": "x", "size": 40, "x": 480, "y": 580}]},
                              {"logo": {"path": str(logo), "pos": "custom", "size": "m", "x": 65, "y": 35}}, {})
        work_off = root / "work-off"
        work_off.mkdir()
        with patch.object(render, "_qsv_ok", False):
            render._render_in(work_off, src, root, "off", 0, 0.6, "crop", 1920, ass, look, None, "", None, {"emoji": []},
                              off_extras, {})
        off_frame = root / "off.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", "0.4", "-i", str(root / "off.mp4"),
                        "-frames:v", "1", "-threads", "1", str(off_frame)], check=True)
        assert max(Image.open(off_frame).convert("RGB").getpixel((610, 675))) < 80
        out = root / "frame.png"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", "0.4", "-i", str(root / "test.mp4"),
                        "-frames:v", "1", "-threads", "1", str(out)], check=True)
        im = Image.open(out).convert("RGB")
        for xy, channel in [((610, 675), 0), ((495, 600), 1)]:
            rgb = im.getpixel(xy)
            assert rgb[channel] > 175 and rgb[1-channel] < 80, (xy, rgb)
        assert render._logo({"path": str(logo), "pos": "center"},1)[2] == "(W-w)/2:(H-h)/2"
    print("PASS watermark toggle persistence, clean Off render, and On overlay position")


if __name__ == "__main__":
    main()
