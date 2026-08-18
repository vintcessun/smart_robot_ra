"""网页静态自检 —— 拦住那种"浏览器里整页失效、服务端一点感觉都没有"的错。

这份是拿真事故换来的。把「数字识别」那一页换成「YOLO 部署」时，页面 markup 删了、
驱动它的 JS 忘了删。那段 JS 里有

    $('#dtLock').onchange = dtBeat;      // 顶层语句

元素没了，`$()` 返回 null，赋值当场抛 `TypeError`，**它后面所有顶层语句就都不再执行**
—— 包括文件最后那句 `loadCfg()`。于是配置没加载、摄像头没挂载、徽章停在「…」。

现场表现是「8082 看不到摄像头，8081 明明有」。而两边走的是**同一个 FrameStore、
同一条 `/stream.mjpg`** —— 所以那个现象和摄像头一点关系都没有，纯粹是网页脚本半路
死了。服务端一切正常，20 个后端用例全绿，浏览器也不会把错报回来。

所以只能在这里拦：**JS 里引用的每个元素 id，HTML 里必须真有。**

顺带查另外两件同类的事（都不需要浏览器）：
* `ENTER`/`LEAVE` 钩子挂的页面名，必须有对应的 `<section id="p-xxx">`；
* 侧边栏 `data-p` 的每一页，也必须有对应的 section（反过来漏了就是点了没反应）。
"""

import re
import shutil
import sys
from pathlib import Path

import testkit

testkit.force_utf8()

WEB = Path(__file__).resolve().parent / "robot_server" / "studio" / "web"
#: 运行时才创建的元素（先 `$()` 拿不到、再 `createElement` 造出来），不按"HTML 里要有"查。
#: 加进来之前先确认它**真的**有 createElement 那一步，别拿这个名单去掩盖打空的引用。
_DYNAMIC: set[str] = {"botToast"}


def _strip_comments(text: str) -> str:
    """去掉 JS 注释再扫。

    否则注释里举的反例（比如这份文件开头那段 `$('#dtLock')`）会被当成真引用报出来 ——
    一条只会叫、不会咬人的警报，最后的下场是被人加进白名单，然后白名单把真的也盖住。
    只去块注释和整行的 `//`：行内 `//` 会误伤 `http://`。
    """
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("//"))


def _pages() -> list[Path]:
    pages = sorted(WEB.glob("*.html"))
    assert pages, f"{WEB} 下一个页面都没有"
    return pages


def test_element_refs() -> int:
    """JS 里 `$('#id')` / `getElementById('id')` 引用的元素，HTML 里都得真有。"""
    problems = []
    checked = 0
    for page in _pages():
        raw = page.read_text(encoding="utf-8")
        ids = set(re.findall(r'id="([^"]+)"', raw))
        text = _strip_comments(raw)
        used = set(re.findall(r"\$\('#([A-Za-z0-9_-]+)'\)", text))
        used |= set(re.findall(r"getElementById\('([A-Za-z0-9_-]+)'\)", text))
        checked += len(used)
        missing = sorted(used - ids - _DYNAMIC)
        if missing:
            problems.append(f"  {page.name}: 引用了不存在的元素 {missing}")
    assert not problems, (
        "网页里有引用打空的元素 —— 顶层绑定打空会让整页脚本从那一行起全部停摆：\n"
        + "\n".join(problems))
    print(f"✓ 元素引用：{len(_pages())} 个页面、{checked} 处 $('#id') 全都真实存在")
    return checked


#: 用 Node 真跑一遍页面脚本时给它的环境替身。**只有真跑才靠得住** —— 之前试过用
#: 正则查"调用了没定义的函数"，结果把 CSS 的 `var()` / `calc()` / `translateX()` 全算
#: 成了函数调用，还漏掉参数和解构里定义的名字。那种要靠白名单养着的检查，最后一定是
#: 白名单越加越大，然后把真的错也一起盖住。
_STUB = r"""
/* 整段包在 IIFE 里：页面自己会在顶层声明 `el` / `noop` 这类名字，
   替身如果也在顶层声明就会撞车（SyntaxError: already been declared），
   那报出来的是替身的毛病，不是页面的。 */
(() => {
  const noop = () => {};
  const el = new Proxy({}, {
    get(t, k) {
      if (k === 'style' || k === 'dataset' || k === 'classList') return el;
      if (k === 'children' || k === 'options') return [];
      if (k === 'value' || k === 'textContent' || k === 'innerHTML') return '';
      if (k === 'contentWindow' || k === 'contentDocument') return el;
      if (typeof k === 'symbol') return undefined;
      return typeof k === 'string' && /^(add|remove|append|set|scroll|focus|toggle|dispatch|click|insert|query|get|create|reconfigure|blur|close|send|play|pause|write|contains|item|replace|preventDefault)/.test(k)
        ? noop : el;
    },
    set() { return true; },
  });
  globalThis.document = {
    getElementById: () => el, querySelector: () => el, querySelectorAll: () => [],
    createElement: () => el, addEventListener: noop, documentElement: el, body: el,
  };
  globalThis.window = globalThis;
  globalThis.location = { protocol: 'http:', host: '127.0.0.1:8082', href: '/', reload: noop };
  try { Object.defineProperty(globalThis, 'navigator',
    { value: { userAgent: 'node' }, configurable: true }); } catch (e) {}
  globalThis.performance = { now: () => 0, getEntriesByType: () => [{ type: 'navigate' }] };
  globalThis.addEventListener = noop;
  globalThis.Image = function () { return el; };
  globalThis.WebSocket = function () { return { close: noop, send: noop }; };
  globalThis.Blockly = new Proxy(function () { return el; }, {
    get() { return globalThis.Blockly; }, apply() { return el; },
  });
  globalThis.alert = noop; globalThis.confirm = () => true;
  globalThis.devicePixelRatio = 1;
  /* fetch 永远 pending：这份检查只关心"脚本能不能跑到底"，不关心接口回什么。
     返回一个不 resolve 的 Promise，异步分支就不会跑起来污染结果。 */
  globalThis.fetch = () => new Promise(() => {});
})();
"""


def test_scripts_actually_run() -> int:
    """把每个页面的 `<script>` 拿到 Node 里**真跑一遍**，boot 阶段不许抛。

    这条是这份文件里最有分量的一条。前面那次事故的完整形态是：
    页面删了、JS 留着 → 顶层语句抛 TypeError → **它后面的所有顶层语句都不再执行**，
    包括最后那句 `loadCfg()`。表现是整页"半死"：配置不加载、摄像头不挂载。
    后来把积木页搬去 Blockly 时，又踩了同一个坑的另一半 —— `buildPalette()` 的定义
    删了、调用还在。两次都是"服务端全绿、浏览器整页失效"。

    在 Node 里跑真脚本能同时抓住这两种：元素打空、函数打空、拼错的名字、语法错。
    DOM 用一个 Proxy 替身（什么属性都给得出、什么方法都能调），`fetch` 永远 pending
    ——**只验同步的 boot 路径**，不验业务逻辑，那是别的用例的事。
    """
    import subprocess
    import tempfile

    node = shutil.which("node")
    if not node:
        print("⚠ 跳过「脚本真跑一遍」：这台机器没有 node")
        return 0
    ran = 0
    for page in _pages():
        text = page.read_text(encoding="utf-8")
        scripts = re.findall(r"<script>(.*?)</script>", text, re.S)
        if not scripts:
            continue
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False,
                                         encoding="utf-8") as f:
            # 末尾强制退出：页面会 setInterval/rAF，Node 有待定定时器就不会自己退。
            # 这份检查只验**同步的 boot 路径**跑不跑得完，跑完就够了。
            f.write(_STUB + chr(10) + chr(10).join(scripts)
                    + chr(10) + "process.exit(0);" + chr(10))
            tmp = f.name
        try:
            proc = subprocess.run([node, tmp], capture_output=True, timeout=60)
        finally:
            Path(tmp).unlink(missing_ok=True)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            head = [ln for ln in err if "Error" in ln or "^" in ln][:4] or err[:4]
            raise AssertionError(
                f"{page.name} 的脚本在 boot 阶段就抛了 —— 浏览器里这一页会从那行起"
                f"整个停摆：" + chr(10) + "  " + (chr(10) + "  ").join(head))
        ran += 1
    print(f"✓ 脚本真跑：{ran} 个页面的 boot 路径在 Node 里跑到底，没抛")
    return ran


def test_pages_and_hooks() -> None:
    """导航项、页面 section、ENTER/LEAVE 钩子三者要对得上。"""
    index = (WEB / "index.html").read_text(encoding="utf-8")
    sections = set(re.findall(r'<section class="page[^"]*" id="p-([A-Za-z0-9_-]+)"', index))
    nav = set(re.findall(r'<button data-p="([A-Za-z0-9_-]+)"', index))
    hooks = set(re.findall(r"(?:ENTER|LEAVE)\.([A-Za-z0-9_]+)\s*=", index))
    hooks |= set(re.findall(r"(?:ENTER|LEAVE)\['([A-Za-z0-9_]+)'\]\s*=", index))

    assert nav <= sections, f"侧边栏有这些页，但没有对应的 section：{sorted(nav - sections)}"
    assert sections <= nav | {"home"}, \
        f"有 section 却进不去（侧边栏没有入口）：{sorted(sections - nav)}"
    stale = sorted(h for h in hooks if h not in sections and not h.startswith("_"))
    assert not stale, (
        f"ENTER/LEAVE 挂在不存在的页上：{stale} —— 那一页删了钩子没删，"
        f"进出别的页时会去操作不存在的元素")
    print(f"✓ 页面与钩子：{len(nav)} 个导航项、{len(sections)} 个 section、"
          f"{len(hooks)} 个 ENTER/LEAVE 全部对得上")


def test_model_page_table() -> None:
    """`studio/control.py` 里给模型看的页面表，id 必须和网页对得上。

    对不上不会报错 —— 模型调 `show_page` 会被拒，然后它以为"带孩子看了"，
    孩子面前那块屏一动没动。
    """
    from robot_server.studio import control

    index = (WEB / "index.html").read_text(encoding="utf-8")
    sections = set(re.findall(r'<section class="page[^"]*" id="p-([A-Za-z0-9_-]+)"', index))
    missing = sorted(set(control.PAGES) - sections)
    assert not missing, f"control.PAGES 里这些页在网页上不存在：{missing}"
    print(f"✓ 模型能切的页：{len(control.PAGES)} 个都真实存在")


def main() -> int:
    test_element_refs()
    test_scripts_actually_run()
    test_pages_and_hooks()
    test_model_page_table()
    print("\n网页静态自检：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
