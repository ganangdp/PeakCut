"""Focused regression tests for the generic picker and the 'Campaign for new clips' state.

The picker must never render literal "undefined" for a missing icon, and a creator's linked campaign key must stay
selected/visible through ready, not-ready (needs setup), and missing-from-list cases instead of falling back to some
other campaign. The JS functions are read straight out of web/index.html and run with Node when it is available; the
icon/link invariants are also checked statically so the suite stays useful in a Python-only environment."""
import json, re, shutil, subprocess, sys
from pathlib import Path

HTML = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(encoding="utf-8")
fails = []


def check(n, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"   got {got!r}"))
    if not ok:
        fails.append(n)


# ---- static checks: every picker/campaign icon exists in the icon map, and the map lookup has no raw undefined
icon_block = HTML[HTML.index("const I = {"):HTML.index("\nconst ic =")]
icon_keys = set(re.findall(r'^\s*"([A-Za-z0-9_]+)"\s*:', icon_block, re.M))
icons_used = set(re.findall(r'icon:\s*"([A-Za-z0-9_]+)"', HTML))
missing = sorted(icons_used - icon_keys)
check("every literal picker icon exists in the icon map", missing, [])
check("the icon helper never prints undefined for a missing icon", '${I[n] || ""}' in HTML)
check("campaign pickers use a real icon", "coins" not in icons_used)
helper = HTML[HTML.index("function campPickerItems("):HTML.index("// Clips page: which campaign new clips are for")]
check("campaign picker helper keeps the linked key when its campaign is missing or not ready",
      all(s in helper for s in ("c?.campaign_use", "known.ready === false", "Unavailable campaign", "No campaign")))
check("campaign bar passes the creator's linked key, not a fallback item's key",
      'picker("camp_use", "Campaign for new clips", items, c.campaign_use || "")' in HTML)


def js_block(start, end):
    a = HTML.index(start)
    b = HTML.index(end, a)
    return HTML[a:b]


esc = js_block("const esc = ", "\n")
I_def = js_block("const I = {", "\n};\n") + "\n};"
ic_def = js_block("const ic = ", "\n")
is_movie = js_block("const isMovie = ", "\n")
logo_url = js_block("const campLogoUrl = ", "\n")
picker_fn = js_block("function picker(id, aria, items, val) {", "\nfunction stepper(")
items_fn = js_block("function campPickerItems(", "// Clips page: which campaign new clips are for")

node = shutil.which("node")
if not node:
    print("SKIP JS behaviour checks (node is not installed); static checks still ran")
else:
    script = "\n".join([
        "const S = {logoV: 0, mc: {list: []}};",
        esc, I_def, ic_def, is_movie, logo_url, picker_fn, items_fn,
        """
function render(c, list) {
  S.mc.list = list;
  const items = campPickerItems(c, list);
  const html = picker("camp_use", "Campaign for new clips", items, c.campaign_use || "");
  const hidden = (html.match(/<input type="hidden" id="camp_use" value="([^"]*)"/) || [])[1];
  const pv = (html.match(/<span class="pv">([\\s\\S]*?)<\\/span>/) || [])[1] || "";
  return {hidden, pv, items: items.map(x => ({v: x.v, label: x.label})), undefined: /undefined/.test(html)};
}
const key = "6e068588";
const readyCamp = {key, name: "Azizraul campaign", ready: true, logo: "", color: 0};
const otherCamp = {key: "aaaaaaaa", name: "Other campaign", ready: true, logo: "", color: 1};
const out = {
  ready: render({campaign_use: key, campaign_name: "Azizraul campaign"}, [readyCamp, otherCamp]),
  notReady: render({campaign_use: key, campaign_name: "Azizraul campaign"}, [{...readyCamp, ready: false}, otherCamp]),
  missingWithName: render({campaign_use: key, campaign_name: "Azizraul campaign"}, [otherCamp]),
  missingNoName: render({campaign_use: key}, []),
  noneListed: render({campaign_use: "", campaign_name: ""}, []),
  noLinked: render({campaign_use: "", campaign_name: ""}, [readyCamp, otherCamp]),
  unknownIcon: picker("x", "Test", [{v: "a", label: "Thing", icon: "not_a_real_icon"}], "a"),
  emptyFactory: campPickerItems({campaign_use: "", campaign_name: ""}, []),
};
console.log(JSON.stringify(out));
""",
    ])
    p = subprocess.run([node, "-e", script], capture_output=True, text=True)
    check("Node can evaluate the picker helper", p.returncode == 0, True)
    if p.returncode != 0:
        print("   stderr: " + p.stderr[-400:])
    out = json.loads(p.stdout) if p.returncode == 0 else {}
    r = out.get("ready", {})
    check("ready linked campaign 6e068588 is selected by name",
          (r.get("hidden"), r.get("pv"), r.get("undefined")), ("6e068588", "Azizraul campaign", False))
    nr = out.get("notReady", {})
    check("not-ready linked campaign stays visible as needing setup and is not replaced",
          (nr.get("hidden"), nr.get("pv"), nr.get("undefined")),
          ("6e068588", "Azizraul campaign (needs setup)", False))
    mn = out.get("missingWithName", {})
    check("missing campaign keeps the linked key and creator's saved campaign name",
          (mn.get("hidden"), mn.get("pv"), mn.get("undefined")), ("6e068588", "Azizraul campaign", False))
    m0 = out.get("missingNoName", {})
    check("missing campaign with no saved name falls back to a plain unavailable label",
          (m0.get("hidden"), m0.get("pv"), m0.get("undefined")), ("6e068588", "Unavailable campaign", False))
    nl = out.get("noLinked", {})
    check("no linked campaign selects No campaign, not the first campaign",
          (nl.get("hidden"), nl.get("pv"), nl.get("undefined")), ("", "No campaign", False))
    check("empty campaign list still offers only No campaign",
          [x["v"] for x in out.get("emptyFactory", [])], [""])
    check("generic picker hides unknown icons instead of printing undefined",
          "undefined" not in out.get("unknownIcon", ""))
    check("all picker renders contain no literal undefined",
          [k for k, v in out.items() if isinstance(v, dict) and v.get("undefined")], [])

print("ALL PASSED" if not fails else f"{len(fails)} FAILED")
sys.exit(1 if fails else 0)
