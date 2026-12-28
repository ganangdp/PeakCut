"""Campaign style selection uses existing presets for new video and live jobs."""
import tempfile
from pathlib import Path
from unittest.mock import patch

from studio import config, creators, ctx, jobs, server, templates


def main():
    with tempfile.TemporaryDirectory() as d, ctx.as_user("campaign-style-test"), \
            patch.object(config, "user_dir", return_value=Path(d)), \
            patch.object(creators, "_lib_mem", {}), patch.object(templates, "_mem", {}), \
            patch.object(jobs, "_jobs", {}), patch.object(jobs, "_by_user", {}), \
            patch.object(creators, "all_creators", return_value=[]), patch.object(ctx, "bump"):
        a, b = "1234abcd", "abcd1234"
        creators._lib_write([creators._campaign({"key": a, "name": "A", "logo_enabled": False}),
                             creators._campaign({"key": b, "name": "B"})])
        custom = templates.add({"name": "Campaign tall", "look": {"layout": "crop"}})
        r = server.my_campaign_edit(a, {"template": custom["id"]})
        assert r["campaign"]["template"] == custom["id"]
        creators._lib_mem.clear()
        assert creators.campaign(None, a)["template"] == custom["id"]
        assert creators.campaign(None, a)["logo_enabled"] is False
        assert creators.campaign(None, b)["template"] == ""
        c = {**creators.DEFAULTS, "id": "cafebabe", "template": "b-clean", "campaign_use": a}
        src = {"type": "file", "name": "Synthetic fixture"}
        video = jobs.create(src, {"campaign": a}, enqueue=False)
        assert video["options"]["template"] == custom["id"]
        assert video["options"]["look"]["layout"] == "crop"
        assert jobs.create(src, {"campaign": a, "template": "b-hype"}, enqueue=False)["options"]["template"] == "b-hype"
        assert jobs.create(src, {"campaign": a, "template": "missing"}, enqueue=False)["options"]["template"] == custom["id"]
        assert jobs.create(src, {"campaign": b}, enqueue=False)["options"]["template"] == templates.DEFAULT_ID
        assert creators.settings_for(c, a)["template"] == custom["id"]
        assert creators.settings_for(c, b)["template"] == "b-clean"
        with patch.object(creators, "get", return_value=c):
            live = jobs.create(src, {}, enqueue=False, creator=c["id"], kind="live")
            assert live["options"]["template"] == custom["id"]
            assert creators.settings_for(c, live["campaign"])["look"] == live["options"]["look"]
        try:
            server.my_campaign_edit(a, {"template": "missing"})
        except server.HTTPException as e:
            assert e.status_code == 400
        else:
            raise AssertionError("Unknown style was accepted")
        templates.drop(custom["id"])
        assert creators.settings_for(c, a)["template"] == "b-clean"
        assert server.my_campaign_edit(a, {"template": ""})["campaign"]["template"] == ""
        assert video["options"]["template"] == custom["id"]  # existing jobs keep their snapshot
    print("PASS campaign styles: API persistence, isolation, live/video selection, override, fallback")


if __name__ == "__main__":
    main()
