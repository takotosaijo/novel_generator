"""当前章节查找替换的前端核心测试。"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
CORE_PATH = ROOT / "web" / "find_replace.js"


@pytest.mark.skipif(shutil.which("node") is None, reason="需要 Node.js")
def test_find_replace_core_handles_literal_case_and_replacement():
    script = f"""
const assert = require("assert");
const core = require({json.dumps(str(CORE_PATH))});
const text = "她说：Alpha。再来一次 alpha。最后 alpha。\\n下一行Alpha。";

assert.equal(core.findMatches(text, "alpha", false).length, 4);
assert.equal(core.findMatches(text, "Alpha", true).length, 2);
assert.equal(core.findMatches("a+b a+b", "a+b", true).length, 2);

const chinese = core.findMatches("宿舍门开着，宿舍里没人。", "宿舍", true);
assert.deepEqual(chinese.map((item) => item.start), [0, 6]);

const replaced = core.replaceMatches(
  "甲宿舍乙宿舍丙",
  core.findMatches("甲宿舍乙宿舍丙", "宿舍", true),
  "寝室"
);
assert.equal(replaced, "甲寝室乙寝室丙");

const context = core.matchContext(text, 3, 8, 2);
assert.equal(context.line, 1);
assert.equal(context.value, "Alpha");
assert.equal(core.lineNumberAt(text, text.indexOf("下一行")), 2);
"""
    subprocess.run(
        ["node", "-e", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )


def test_find_replace_ui_is_fixed_inside_right_toolbar():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    right_toolbar = html.split('<aside class="panel writer-controls">', 1)[1].split(
        "</aside>", 1
    )[0]
    assert 'id="find-replace-panel"' in right_toolbar
    assert 'id="btn-find-toggle"' not in html
    assert 'id="btn-find-close"' not in html
    assert 'id="line-number-gutter"' in html
    assert 'id="line-numbers"' in html
    assert 'id="line-measure"' in html
    assert 'id="find-query"' in html
    assert 'id="replace-text"' in html
    assert 'id="btn-find-prev"' in html
    assert 'id="btn-find-next"' in html
    assert 'id="btn-replace-current"' in html
    assert 'id="btn-replace-all"' in html
    assert 'id="find-results"' in html
