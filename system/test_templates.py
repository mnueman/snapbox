#!/usr/bin/env python3
"""Tries the strip templates and the phone page's template upload against the booth's own code.

    python3 system/test_templates.py

Starts the app with the hardware faked and a throwaway home folder (see test_designs.py), serves the
phone page on this machine only, and does what a designer would: downloads the templates, draws on
them, uploads good and bad exports, then builds a strip from what was saved. Exit code 1 on a failure.
"""
import base64
import http.server
import io
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_designs
from PIL import Image, ImageDraw

failed = 0


def ok(what, passed, detail=""):
    global failed
    failed += not passed
    print(f"{'ok  ' if passed else 'FAIL'}  {what}{'' if passed else '  ->  ' + str(detail)}")


def main():
    home = Path(tempfile.mkdtemp(prefix="snapbox-templates-"))
    test_designs.MY_DESIGNS = home / "nothing"   # never this booth's real ones
    app = test_designs.load_app(home)
    assert str(app["UPLOAD_DIR"]).startswith(str(home)), app["UPLOAD_DIR"]
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), app["_WebHandler"])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"

    def get(path):
        try:
            with urllib.request.urlopen(base + path) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def send(img, template="strip-3", check=False, fmt="PNG", raw=None, file="art-01.png", **more):
        if raw is None:
            buf = io.BytesIO()
            img.save(buf, fmt)
            raw = buf.getvalue()
        body = {"file": file, "png": base64.b64encode(raw).decode(), "template": template, "check": check, **more}
        req = urllib.request.Request(base + "/api/design", json.dumps(body).encode(), {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            return json.loads(e.read())

    info = json.loads((app["TEMPLATE_DIR"] / "templates.json").read_text())["templates"]

    # Downloads
    names = zipfile.ZipFile(io.BytesIO(get("/templates.zip")[2])).namelist()
    ok("the zip has 2 templates x 3 formats and the steps", len(names) == 7, names)
    for name in names:
        code, headers, body = get("/templates/" + name.split("/")[1])
        ok(f"downloads {name.split('/')[1]}", code == 200 and body and "attachment" in headers["Content-Disposition"], code)
    for bad in ("/templates/templates.json", "/templates/../index.html", "/templates/%2e%2e/index.html"):
        ok(f"doesn't serve {bad}", get(bad)[0] == 404, get(bad)[0])

    def art(size=(1200, 3600), colour=(40, 90, 160, 255)):
        img = Image.new("RGBA", size, colour)
        ImageDraw.Draw(img).ellipse((size[0] // 3, size[1] // 60, size[0] // 2, size[1] // 20), fill=(255, 210, 60, 255))
        return img

    def saved(out):
        return Image.open(home / out["id"]) if (home / out["id"]).is_file() else None

    # Good exports
    for key, entry in info.items():
        n = len(entry["slots"])
        look = send(art(), key, check=True)
        ok(f"{key}: a flat export is accepted ({n} boxes, preview)", look["ok"] and look["photos"] == n and look["preview"], look)
        out = send(art(), key, name=f"Flat {n}")
        img = saved(out)
        alpha = img.getchannel("A")
        clear = sum(alpha.histogram()[:16])
        ok(f"{key}: exactly the photo boxes are cut out", clear == sum(w * h for _, _, w, h in entry["slots"])
           and all(alpha.crop((x, y, x + w, y + h)).getextrema() == (0, 0) for x, y, w, h in entry["slots"]), clear)
        side = json.loads((home / out["id"]).with_suffix(".json").read_text())
        ok(f"{key}: saved with the template's boxes, under MY DESIGNS", side["slots"] == entry["slots"]
           and side["group"] == "MY DESIGNS", side)
        ok(f"{key}: the same one twice is turned away", not send(art(), key)["ok"])
    out = send(art((2400, 7200), (20, 120, 60, 255)), name="Big")
    ok("a 2x export is shrunk to 1200 x 3600", out["ok"] and saved(out).size == (1200, 3600), out)
    ok("an export 1 px off is accepted", send(art((1201, 3600)), check=True)["ok"])
    ok("a JPG is accepted", send(art().convert("RGB"), fmt="JPEG", check=True)["ok"])
    ok("a CMYK JPG is accepted", send(art().convert("RGB").convert("CMYK"), fmt="JPEG", check=True)["ok"])
    clear = Image.new("RGBA", (1200, 3600), (0, 0, 0, 0))
    ImageDraw.Draw(clear).rectangle((200, 100, 1000, 400), fill=(200, 30, 60, 255))
    out = send(clear, name="Clear")
    ok("a clear background becomes white", out["ok"] and saved(out).getpixel((20, 3500)) == (255, 255, 255, 255), out)
    x, y, w, h = info["strip-3"]["slots"][0]
    lap = art()
    for a, b, c, d in info["strip-3"]["slots"]:
        lap.paste((0, 0, 0, 0), (a, b, a + c, b + d))
    ImageDraw.Draw(lap).ellipse((x - 60, y - 60, x + 160, y + 160), fill=(255, 0, 0, 255))
    out = send(lap, name="Overlap")
    ok("art over the edge of a see-through box is kept", out["ok"] and saved(out).getpixel((x + 50, y + 50)) == (255, 0, 0, 255), out)
    ok("a solid pink background isn't taken for the guide", send(art(colour=(255, 0, 170, 255)), check=True)["ok"])
    ok("the template's own file name isn't used as the name",
       send(art(), check=True, file="snapbox-3-photo-strip-01.png")["name"].lower() != "snapbox 3 photo strip 01")

    # Bad ones: turned away, each with the reason that helps
    def refused(what, out, words):
        ok(f"turned away: {what}", not out["ok"] and words in out["message"], out)
    for key, entry in info.items():
        guide = Image.open(app["TEMPLATE_DIR"] / f"{entry['file']}.png")
        refused(f"{key} with the guide left on", send(Image.alpha_composite(art(), guide), key), "guide")
        refused(f"{key} with the guide left on, exported at 2x",
                send(Image.alpha_composite(art(), guide).resize((2400, 7200)), key), "guide")
        refused(f"{key} blank template", send(guide, key), "guide")
    holes = art()
    for a, b, c, d in info["strip-4"]["slots"]:
        holes.paste((0, 0, 0, 0), (a, b, a + c, b + d))
    refused("boxes of the other template", send(holes, "strip-3"), "other template")
    ok("the same picture on the right button", send(holes, "strip-4", check=True)["ok"])
    refused("nothing in the picture", send(Image.new("RGBA", (1200, 3600), (0, 0, 0, 0))), "empty")
    refused("wrong shape", send(art((1800, 1200))), "shape")
    refused("too small", send(art((600, 1800))), "too small")
    refused("too big", send(art((5000, 15000))), "too big")
    refused("an SVG", send(None, raw=b"<svg xmlns='http://www.w3.org/2000/svg'/>"), "PNG")
    refused("an .ai file", send(None, raw=b"%PDF-1.6 illustrator"), "PNG")
    refused("a cut-off PNG", send(None, raw=(app["TEMPLATE_DIR"] / "snapbox-3-photo-strip.png").read_bytes()[:20000]), "open")
    refused("an unknown template", send(art(), "strip-9"), "template")
    refused("a template that isn't text", send(art(), ["x"]), "template")

    # The old way still works
    ok("Add my design (no template) still finds the boxes itself", send(holes, None, check=True)["ok"])
    ok("Add my design still turns a flat picture away", not send(art(), None)["ok"])

    # The booth uses them: a strip built and fitted for print by its own code
    import numpy as np
    app["refresh_designs"]()
    mine = [i for i, f in enumerate(app["frames"]) if app["_is_upload"](f)]
    ok("the booth lists all 5 uploads", len(mine) == 5, len(mine))
    for i in mine:
        problems = test_designs.check(app, i, np, Image)[0]
        if app["frames"][i].stem == "overlap":
            problems = []   # the red dot covers part of a photo on purpose
        ok(f"builds and prints: {app['frames'][i].name}", not problems, problems)
    listed = json.loads(get("/api/designs")[2])["designs"]
    ok("the phone page lists them", sum(d["mine"] for d in listed) == 5)
    print(f"\n{failed} failed" if failed else "\nAll passed")
    server.shutdown()
    sys.stdout.flush()
    os._exit(bool(failed))   # the app's own threads would keep it open


if __name__ == "__main__":
    main()
