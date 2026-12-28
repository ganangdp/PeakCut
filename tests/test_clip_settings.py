"""Regression: clicking Clip Settings toggles the live DOM, not only the saved render state."""
import re
import subprocess
import sys
from pathlib import Path

src = Path("web/index.html").read_text()
match = re.search(r'^    if \(a === "cbopts"\) \{\n.*?^    \}', src, re.M | re.S)
assert match, "Clip Settings must use the click handler that owns the clicked button"
assert 'aria-controls="clip-settings-panel"' in src and 'id="clip-settings-panel"' in src
js = match[0]
code = """
const assert = require("node:assert/strict");
const panel = {hidden:true}, S = {};
const button = {setAttribute(k,v){this[k]=v;}};
const $ = () => panel;
const click = (a,b) => {
""" + js + """
};
for (const visible of [true,false,true,false,true]) {
  click("cbopts",button);
  assert.equal(!panel.hidden, visible);
  assert.equal(S.cbOpen,visible);
  assert.equal(button["aria-expanded"],String(visible));
}
console.log("PASS: repeated toggles keep DOM, app state and aria-expanded in sync");
"""
subprocess.run(["node", "-e", code], check=True)
